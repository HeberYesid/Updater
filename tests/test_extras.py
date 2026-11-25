"""Escaneo aislado: sin red, gestores ni configuraciones del equipo."""

import base64
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import extras
import release_policy


_OLD = "2020-01-02T03:04:05Z"
_OLD_ISO = "2020-01-02T03:04:05+00:00"
_SKILL_API = "https://api.github.com/repos/anthropics/skills"
_PORTABLE_RELEASE = (
    "https://api.github.com/repos/Organizacion/Herramienta/releases/latest"
)
_NPM_PACKAGE = "@playwright/mcp"
_NPM_URL = "https://registry.npmjs.org/@playwright%2Fmcp"


def npm_metadata(version):
    return {
        "name": _NPM_PACKAGE,
        "dist-tags": {"latest": version},
        "versions": {version: {"name": _NPM_PACKAGE, "version": version}},
        "time": {"created": _OLD, "modified": _OLD, version: _OLD},
    }


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2020, 1, 5, tzinfo=timezone.utc).astimezone(tz)


class ExtrasTest(unittest.TestCase):
    def test_skill_lock_global_xdg_ignora_formato_sin_confirmar(self):
        state = self.root / "state"
        os.environ["XDG_STATE_HOME"] = str(state)
        self.write(
            state / "skills" / ".skill-lock.json", {"version": 2, "skills": {"pdf": {}}}
        )
        self.write(self.home / ".agents" / "skills" / "pdf" / "SKILL.md", "local")
        rows, warnings = extras.scan([], self.data)
        self.assertEqual(rows, [])
        self.assertTrue(
            any("versión de .skill-lock.json no compatible" in w for w in warnings)
        )
        self.assertTrue(any("1 carpeta sin origen" in w for w in warnings))
        self.open.assert_not_called()

    def test_portable_existente_no_anuncia_version_anterior(self):
        self.portable(local_version="2.0.1.0")
        [row], _ = extras.scan([], self.data)
        self.assertFalse(row["actionable"])
        self.assertIs(row["update_available"], False)

    def test_comparacion_de_versiones_no_anuncia_downgrades_ni_equivalentes(self):
        for current, latest, expected in (
            ("v1.2", "1.2.0", False),
            ("2.0", "1.9.9", False),
            ("v1.2", "1.2.1", True),
            ("", "1.2", None),
            ("1.2.0-beta", "1.2.0", None),
        ):
            with self.subTest(current=current, latest=latest):
                self.assertIs(extras._newer(current, latest), expected)

    def test_skill_lock_global_compara_arbol_de_carpeta_y_agrupa_sin_origen(self):
        original, changed = "a" * 40, "b" * 40
        known = {
            "source": "anthropics/skills",
            "sourceType": "github",
            "sourceUrl": "https://NO_MOSTRAR@github.com/anthropics/skills",
            "skillPath": "skills/pdf/SKILL.md",
        }
        self.write(
            self.home / ".agents" / ".skill-lock.json",
            {
                "version": 3,
                "skills": {
                    "cambio": {**known, "skillFolderHash": original},
                    "igual": {**known, "skillFolderHash": changed},
                    "borrada": {
                        **known,
                        "skillPath": "skills/otra/SKILL.md",
                        "skillFolderHash": original,
                    },
                    "formato": {**known, "skillFolderHash": "1" * 64},
                    "fijada": {
                        **known,
                        "ref": "NO_MOSTRAR",
                        "skillFolderHash": original,
                    },
                    "privada": {
                        **known,
                        "source": "privado/NO_MOSTRAR",
                        "skillFolderHash": original,
                    },
                    "no-instalada": {**known, "skillFolderHash": original},
                },
            },
        )
        for name in (
            "cambio",
            "igual",
            "borrada",
            "formato",
            "fijada",
            "privada",
            "propia1",
            "propia2",
        ):
            self.write(self.home / ".agents" / "skills" / name / "SKILL.md", "local")
        url = (
            "https://api.github.com/repos/anthropics/skills/git/trees/HEAD?recursive=1"
        )
        self.mock_urls(
            {
                url: {
                    "sha": "9" * 40,
                    "truncated": False,
                    "tree": [
                        {"type": "tree", "path": "skills/pdf", "sha": changed},
                        {
                            "type": "blob",
                            "path": "skills/pdf/SKILL.md",
                            "sha": "6" * 40,
                        },
                    ],
                },
                f"{_SKILL_API}/releases/latest": None,
            }
        )
        rows, warnings = extras.scan([], self.data)
        versions = {r["name"]: r["update_available"] for r in rows}
        self.assertEqual(
            versions,
            {
                "cambio": True,
                "igual": False,
                "borrada": None,
                "formato": None,
                "fijada": None,
                "privada": None,
            },
        )
        self.assertTrue(all(not row["actionable"] for row in rows))
        self.assertTrue(all(row["published_at"] is None for row in rows))
        self.assertNotIn("NO_MOSTRAR", repr((rows, warnings)))
        self.assertEqual(len(warnings), 1)
        self.assertIn("2 carpetas", warnings[0])
        self.assertEqual(
            [call.args[0] for call in self.open.call_args_list],
            [url, f"{_SKILL_API}/releases/latest"],
        )
        self.execute.assert_not_called()

    def test_skill_lock_proyecto_v2_hash_enmarcado_y_normalizado(self):
        folder = "skills/pdf"
        files = {
            "SKILL.md": b"a\r\nb",
            "aux.bin": b"\0\r\n",
            "metadata.json": b"ignorar",
        }
        expected = hashlib.sha256(
            b"SKILL.md\x003\x00a\nbaux.bin\x003\x00\0\r\n"
        ).hexdigest()
        self.write(self.cwd / ".agents" / "skills" / "pdf" / "SKILL.md", "local")
        self.write(
            self.cwd / "skills-lock.json",
            {
                "version": 2,
                "skills": {
                    "pdf": {
                        "source": "anthropics/skills",
                        "sourceType": "github",
                        "ref": "main",
                        "skillPath": folder + "/SKILL.md",
                        "computedHash": expected,
                    }
                },
            },
        )
        tree_url = (
            "https://api.github.com/repos/anthropics/skills/git/trees/main?recursive=1"
        )
        tree = [{"path": folder, "type": "tree", "sha": "b" * 40}]
        commit, root = "2" * 40, "3" * 40
        released_tree_url = f"{_SKILL_API}/git/trees/{root}?recursive=1"
        urls = {
            tree_url: {"truncated": False, "tree": tree},
            **self.skill_release(commit),
            f"{_SKILL_API}/git/commits/{commit}": {
                "sha": commit,
                "tree": {"sha": root},
            },
            released_tree_url: {
                "sha": root,
                "truncated": False,
                "tree": [{"path": folder, "type": "tree", "sha": "b" * 40}],
            },
        }
        for name, payload in files.items():
            sha = hashlib.sha1(f"blob {len(payload)}\0".encode() + payload).hexdigest()
            tree.append(
                {
                    "path": f"{folder}/{name}",
                    "type": "blob",
                    "sha": sha,
                    "size": len(payload),
                    "mode": "100644",
                }
            )
            if name != "metadata.json":
                urls[
                    f"https://api.github.com/repos/anthropics/skills/git/blobs/{sha}"
                ] = {
                    "encoding": "base64",
                    "content": base64.b64encode(payload).decode(),
                }
        self.mock_urls(urls)
        [row], warnings = extras.scan([], self.data)
        self.assertEqual(warnings, [])
        self.assertEqual(row["latest"], expected)
        self.assertIs(row["update_available"], False)
        self.assertEqual(row["published_at"], _OLD_ISO)
        self.assertEqual(self.open.call_count, 7)
        urls[released_tree_url]["tree"][0]["sha"] = "c" * 40
        [row], _ = extras.scan([], self.data)
        self.assertIsNone(row["published_at"])
        tree[1]["mode"] = "120000"
        [row], _ = extras.scan([], self.data)
        self.assertIsNone(row["update_available"])

    def setUp(self):
        self.enterContext(patch.object(extras.skills_cli, "check"))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "home"
        self.cwd = self.root / "project"
        self.data = self.root / "data"
        for path in (self.home, self.cwd, self.data):
            path.mkdir()
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(Path, "cwd", return_value=self.cwd))
        self.open = self.enterContext(
            patch.object(extras, "_open", side_effect=AssertionError("Red no simulada"))
        )
        self.execute = self.enterContext(
            patch.object(
                extras.subprocess,
                "run",
                side_effect=AssertionError("Proceso real no permitido"),
            )
        )
        self.enterContext(patch.object(release_policy, "datetime", FixedClock))
        self.policy = self.enterContext(
            patch.object(extras, "require_mature", wraps=release_policy.require_mature)
        )

    def write(self, path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            payload if isinstance(payload, str) else json.dumps(payload),
            encoding="utf-8",
        )

    def mock_urls(self, urls):
        def response(url):
            payload = urls[url]
            return io.BytesIO(
                payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            )

        self.open.side_effect = response

    @staticmethod
    def skill_release(commit, *, annotated=False):
        tag, tag_sha = "v2.0.0", "5" * 40
        target = {"sha": commit, "type": "commit"}
        urls = {
            f"{_SKILL_API}/releases/latest": {
                "tag_name": tag,
                "published_at": _OLD,
                "draft": False,
                "prerelease": False,
                "immutable": True,
            },
            f"{_SKILL_API}/git/ref/tags/{tag}": {
                "ref": f"refs/tags/{tag}",
                "object": {"sha": tag_sha, "type": "tag"} if annotated else target,
            },
        }
        if annotated:
            urls[f"{_SKILL_API}/git/tags/{tag_sha}"] = {
                "tag": tag,
                "sha": tag_sha,
                "object": target,
            }
        return urls

    def test_mcp_local_varios_clientes_y_deduplicacion(self):
        self.write(
            self.home / ".claude.json",
            {
                "mcpServers": {
                    "contexto": {
                        "command": "cmd",
                        "args": [
                            "/c",
                            "npx",
                            "-y",
                            "@upstash/context7-mcp",
                            "token=NO_MOSTRAR",
                        ],
                        "env": {"KEY": "NO_MOSTRAR"},
                    },
                    "remoto": {
                        "type": "http",
                        "url": "https://host.invalid/?token=NO_MOSTRAR",
                    },
                    "script": {
                        "command": "python",
                        "args": ["privado.py", "NO_MOSTRAR"],
                    },
                }
            },
        )
        self.write(
            self.home / ".codex" / "config.toml",
            """
[mcp_servers.contexto]
command = "npx"
args = ["-y", "@upstash/context7-mcp"]
[mcp_servers.contexto.env]
KEY = "NO_MOSTRAR"
""",
        )
        self.write(
            self.cwd / "opencode.jsonc",
            """
        {"mcp": {"servers": { /* comentarios */
           "navegador": {"type": "local", "disabled": true,
             "command": ["bunx", "@playwright/mcp@1.2.0", "https://host.invalid/NO_MOSTRAR",],},
        },},}
        """,
        )
        target = {"source": "npm global", "package": "@upstash/context7-mcp"}
        same_name_other_source = {
            "source": "WinGet",
            "package": "@upstash/context7-mcp",
        }
        managed = [target, same_name_other_source]
        self.mock_urls({_NPM_URL: npm_metadata("1.3.0")})
        rows, warnings = extras.scan(managed, self.data)
        self.assertEqual(warnings, [])
        self.assertEqual(
            target["used_by"], ["Claude Code: contexto", "Codex: contexto"]
        )
        self.assertNotIn("used_by", same_name_other_source)
        self.assertEqual(
            [row["name"] for row in rows],
            ["Claude Code: script", "OpenCode: navegador"],
        )
        self.assertEqual((rows[1]["current"], rows[1]["latest"]), ("1.2.0", "1.3.0"))
        self.assertIs(rows[0]["update_available"], None)
        self.assertIs(rows[1]["update_available"], True)
        self.assertIsNone(rows[0]["published_at"])
        self.assertEqual(rows[1]["published_at"], _OLD_ISO)
        self.assertTrue(
            all(row["id"].startswith("ext:") and not row["actionable"] for row in rows)
        )
        self.assertNotIn("NO_MOSTRAR", repr((rows, managed, warnings)))
        self.open.assert_called_once_with(_NPM_URL)
        self.execute.assert_not_called()

    def test_mcp_pin_no_numerico_y_configuracion_invalida(self):
        self.write(self.home / ".claude.json", "{ NO_MOSTRAR ")
        self.write(
            self.cwd / "opencode.json",
            {
                "mcp": {
                    "mcp-local": {
                        "type": "local",
                        "command": ["npx", "@playwright/mcp@~1.0.0"],
                    }
                }
            },
        )
        self.mock_urls({_NPM_URL: npm_metadata("1.2.0")})
        item = {"source": "npm", "package": "@playwright/mcp"}
        rows, warnings = extras.scan([item], self.data)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("used_by", item)
        self.assertNotIn("NO_MOSTRAR", repr(warnings))
        self.assertIn("Claude Code", warnings[0])
        with self.assertRaises(ValueError):
            extras.update({**rows[0], "actionable": True}, self.data)
        self.policy.assert_not_called()

    def test_npm_no_atribuye_fecha_de_otra_version_o_de_modificacion(self):
        doc = npm_metadata("1.3.0")
        del doc["time"]["1.3.0"]
        doc["time"]["1.3"] = _OLD
        self.mock_urls({_NPM_URL: doc})
        self.assertEqual(
            extras._mcp_release("npm", _NPM_PACKAGE, extras._Metadata()),
            ("1.3.0", None),
        )
        doc["time"]["1.3.0"] = _OLD
        doc["versions"]["1.3.0"]["version"] = "1.3"
        self.assertEqual(
            extras._mcp_release("npm", _NPM_PACKAGE, extras._Metadata()),
            ("1.3.0", None),
        )

    def test_mcp_pypi_usa_la_primera_carga_de_la_version_exacta(self):
        package = "mcp-server-git"
        url = f"https://pypi.org/pypi/{package}/json"
        self.write(
            self.home / ".claude.json",
            {
                "mcpServers": {
                    "git": {
                        "command": "uvx",
                        "args": ["MCP_Server_Git==9.1.2", "NO_MOSTRAR"],
                    },
                    "privado": {"command": "uvx", "args": ["private-mcp"]},
                }
            },
        )
        files = [
            {"yanked": False, "upload_time_iso_8601": "2020-01-02T03:05:05Z"},
            {"yanked": False, "upload_time_iso_8601": "2020-01-02T04:04:05+01:00"},
        ]
        doc = {
            "info": {"name": package, "version": "9.1.3", "yanked": False},
            "urls": files,
        }
        self.mock_urls({url: doc})
        (row, private), _ = extras.scan([], self.data)
        self.assertEqual(
            (row["current"], row["latest"], row["published_at"]),
            ("9.1.2", "9.1.3", _OLD_ISO),
        )
        self.assertIsNone(private["published_at"])
        self.open.assert_called_once_with(url)
        del files[1]["upload_time_iso_8601"]
        files[1]["upload_time"] = "2020-01-02T04:04:05"
        self.assertEqual(
            extras._mcp_release("pypi", package, extras._Metadata()), ("9.1.3", None)
        )

    def skill(
        self,
        origin="https://github.com/anthropics/skills.git",
        dirty=False,
        config_extra="",
        index_prefix="H 100644",
        target=None,
        release=None,
    ):
        path = self.home / ".agents" / "skills" / "skill"
        self.write(path / ".git" / "config", "config simulada")
        self.write(path / "SKILL.md", "No ejecutar")
        current, latest = "1" * 40, "2" * 40
        metadata = {
            "sha": latest,
            "commit": {
                "message": "Corrige el ejemplo.",
                "author": {"date": _OLD},
                "committer": {"date": _OLD},
            },
        }
        self.mock_urls(
            {
                f"{_SKILL_API}/commits/main": metadata,
                **(self.skill_release(latest) if release is None else release),
            }
        )
        commands = []

        def git(repo, command, *args):
            self.assertEqual(repo, path)
            commands.append((command, *args))
            return {
                "config": f"remote.origin.url\n{origin}\0" + config_extra,
                "rev-parse": (target or latest)
                if args[-1] == "FETCH_HEAD"
                else current,
                "symbolic-ref": "refs/heads/main",
                "ls-files": f"{index_prefix} {current} 0\tSKILL.md\0",
                "status": "?? personal.txt\n" if dirty else "",
                "fetch": "",
                "merge-base": "",
                "merge": "",
                "ls-tree": f"100644 blob {latest}\tSKILL.md\0",
            }[command]

        self.enterContext(patch.object(extras, "_git", side_effect=git))
        return commands

    def test_skill_actualiza_solo_por_fast_forward(self):
        commands = self.skill()
        [row], warnings = extras.scan([], self.data)
        self.assertEqual(warnings, [])
        self.assertTrue(row["actionable"])
        self.assertIs(row["update_available"], True)
        self.assertIn("Corrige el ejemplo.", row["notes"])
        self.assertEqual(row["published_at"], _OLD_ISO)
        self.assertNotIn("fetch", [call[0] for call in commands])
        extras.update(row, self.data)
        self.assertIn(
            ("merge-base", "--is-ancestor", row["current"], row["latest"]), commands
        )
        self.assertEqual(
            commands[-1],
            (
                "merge",
                "--ff-only",
                "--no-autostash",
                "--no-overwrite-ignore",
                row["latest"],
            ),
        )
        self.assertNotIn(row["current"], repr(self.open.call_args_list))
        self.policy.assert_called_once_with(row)

    def test_skill_sin_publicacion_exacta_no_hace_fetch(self):
        for label, release in (
            ("sin release", {f"{_SKILL_API}/releases/latest": None}),
            ("otro commit", self.skill_release("3" * 40)),
            (
                "etiqueta movible",
                {
                    f"{_SKILL_API}/releases/latest": {
                        "tag_name": "v2.0.0",
                        "draft": False,
                        "prerelease": False,
                        "published_at": _OLD,
                        "target_commitish": "2" * 40,
                    }
                },
            ),
        ):
            with self.subTest(label=label):
                commands = self.skill(release=release)
                [row], _ = extras.scan([], self.data)
                self.assertIsNone(row["published_at"])
                with self.assertRaisesRegex(ValueError, "publicación verificable"):
                    extras.update({**row, "published_at": _OLD_ISO}, self.data)
                self.assertIsNone(self.policy.call_args.args[0]["published_at"])
                self.assertNotIn("fetch", [call[0] for call in commands])
                self.assertNotIn("merge", [call[0] for call in commands])

    def test_skill_etiqueta_anotada_resuelve_commit_exacto(self):
        self.skill(release=self.skill_release("2" * 40, annotated=True))
        [row], _ = extras.scan([], self.data)
        self.assertEqual(row["published_at"], _OLD_ISO)

    def test_skill_con_cambios_no_hace_fetch(self):
        commands = self.skill(dirty=True)
        [row], _ = extras.scan([], self.data)
        self.assertFalse(row["actionable"])
        self.assertIn("cambios locales", row["notes"])
        with self.assertRaises(ValueError):
            extras.update({**row, "actionable": True}, self.data)
        self.assertNotIn("fetch", [call[0] for call in commands])

    def test_skill_origen_desconocido_no_se_consulta(self):
        commands = self.skill(
            origin="https://usuario:SECRETO@github.com/anthropics/skills.git"
        )
        [row], warnings = extras.scan([], self.data)
        self.assertNotIn("SECRETO", repr((row, warnings)))
        self.assertFalse(row["actionable"])
        self.assertEqual([call[0] for call in commands], ["config"])
        self.open.assert_not_called()

    def test_skill_no_utiliza_configuracion_con_filtros(self):
        commands = self.skill(config_extra="filter.ejemplo.smudge\nNO_EJECUTAR\0")
        [row], _ = extras.scan([], self.data)
        self.assertFalse(row["actionable"])
        self.assertEqual([call[0] for call in commands], ["config"])
        self.open.assert_not_called()

    def test_skill_rechaza_un_commit_movido(self):
        commands = self.skill(target="3" * 40)
        [row], _ = extras.scan([], self.data)
        with self.assertRaises(ValueError):
            extras.update(row, self.data)
        self.assertNotIn("merge", [call[0] for call in commands])

    def portable(
        self,
        *,
        downloaded=b"ejecutable nuevo",
        sha=None,
        version="1.0.0",
        local_version=None,
        release_overrides=None,
    ):
        path = self.root / "Herramienta.exe"
        path.write_bytes(b"ejecutable actual")
        record = {
            "id": "herramienta",
            "name": "Herramienta",
            "path": str(path),
            "repo": "Organizacion/Herramienta",
            "asset": "Herramienta-x64.exe",
            "version": version,
        }
        self.write(self.data / "portables.json", [record])
        url = "https://github.com/Organizacion/Herramienta/releases/download/v2.0.0/Herramienta-x64.exe"
        release = {
            "tag_name": "v2.0.0",
            "draft": False,
            "prerelease": False,
            "published_at": _OLD,
            "body": "Corrige la exportación.",
            "assets": [
                {
                    "name": record["asset"],
                    "browser_download_url": url,
                    "size": len(downloaded),
                    "digest": "sha256:"
                    + (sha or hashlib.sha256(downloaded).hexdigest()),
                }
            ],
            **(release_overrides or {}),
        }
        self.mock_urls(
            {
                _PORTABLE_RELEASE: release,
                url: downloaded,
            }
        )
        self.enterContext(
            patch.object(
                extras,
                "_pe_version",
                side_effect=lambda p: (
                    version if local_version is None else local_version
                )
                if p == path
                else "2.0.0.0",
            )
        )
        self.enterContext(patch.object(extras, "_pe_machine", return_value=0x8664))
        return path, record, downloaded

    def test_portable_muestra_notas_y_reemplaza_sin_ejecutar(self):
        path, record, downloaded = self.portable()
        [row], warnings = extras.scan([], self.data)
        self.assertEqual(warnings, [])
        self.assertEqual(row["id"], "ext:portable:herramienta")
        self.assertIn("Corrige la exportación.", row["notes"])
        self.assertTrue(row["actionable"])
        self.assertEqual(row["published_at"], _OLD_ISO)
        self.assertNotIn(str(path), repr(row))
        extras.update(row, self.data)
        self.assertEqual(path.read_bytes(), downloaded)
        self.assertEqual(
            json.loads((self.data / "portables.json").read_text()), [record]
        )
        self.execute.assert_not_called()

    def test_portable_ignora_la_fecha_del_informe_y_verifica_antes_de_reemplazar(self):
        path, _, _ = self.portable()
        [cached], _ = extras.scan([], self.data)
        for fresh_timestamp, message in (
            ("2020-01-04T00:00:00Z", "24 h"),  # Exactamente 24 h.
            ("2020-01-04T23:00:00Z", "24 h"),
            (None, "publicación verificable"),
            ("2020-01-02T03:04:05", "publicación verificable"),
            ("2020-01-05T00:00:01Z", "futuro"),
        ):
            with self.subTest(fresh_timestamp=fresh_timestamp):
                self.portable(
                    release_overrides={
                        "published_at": fresh_timestamp,
                        "created_at": _OLD,
                    }
                )
                self.open.reset_mock()
                with patch.object(extras, "_replace_exe") as replace:
                    with self.assertRaisesRegex(ValueError, message):
                        extras.update(cached, self.data)
                replace.assert_not_called()
                self.open.assert_called_once_with(_PORTABLE_RELEASE)
                self.assertNotEqual(
                    self.policy.call_args.args[0]["published_at"],
                    cached["published_at"],
                )
                self.assertEqual(path.read_bytes(), b"ejecutable actual")
                self.assertEqual(list(path.parent.glob(".parte-*")), [])

    def test_portable_no_acepta_releases_inestables_o_ambiguas(self):
        for fields in (
            {"tag_name": "v2.0.0-rc1"},
            {"draft": True},
            {"prerelease": True},
            {"draft": None},
        ):
            with self.subTest(fields=fields):
                self.portable(release_overrides=fields)
                [row], _ = extras.scan([], self.data)
                self.assertFalse(row["actionable"])
                self.assertEqual(row["latest"], "")
                self.assertIsNone(row["published_at"])

    def test_portable_checksum_incorrecto_conserva_el_original(self):
        path, _, _ = self.portable(sha="0" * 64)
        [row], _ = extras.scan([], self.data)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            extras.update(row, self.data)
        self.assertEqual(path.read_bytes(), b"ejecutable actual")
        self.assertEqual(list(path.parent.glob(".parte-*")), [])

    def test_portable_version_manual_es_informativa(self):
        self.portable(local_version="")
        [row], _ = extras.scan([], self.data)
        self.assertEqual(row["current"], "1.0.0")
        self.assertFalse(row["actionable"])
        self.assertIsNone(row["update_available"])
        self.assertIn("manual", row["notes"])

    def test_portable_destino_cambiado_y_duplicados(self):
        path, record, _ = self.portable()
        [row], _ = extras.scan([], self.data)
        self.write(
            self.data / "portables.json", [record, {**record, "id": "duplicado"}]
        )
        rows, warnings = extras.scan([], self.data)
        self.assertEqual(rows, [])
        self.assertEqual(len(warnings), 2)
        with self.assertRaises(ValueError):
            extras.update(row, self.data)
        self.assertEqual(path.read_bytes(), b"ejecutable actual")
