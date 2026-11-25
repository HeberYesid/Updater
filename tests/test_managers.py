import base64
from datetime import datetime, timezone
import io
import json
import subprocess
import unittest
from unittest.mock import patch

import managers as m


MATURE = "2020-01-02T03:00:00+00:00"


def table(rows, header=("Nombre", "Id", "Versión", "Disponible", "Origen")):
    all_rows = [header, *rows]
    widths = [max(map(len, col)) for col in zip(*all_rows)]
    lines = [
        " ".join(value.ljust(width) for width, value in zip(widths, row)).rstrip()
        for row in all_rows
    ]
    return (
        "\n".join([lines[0], "-" * (sum(widths) + len(widths) - 1), *lines[1:]]) + "\n"
    )


def reply(text="", err="", code=0):
    return (text if isinstance(text, str) else json.dumps(text)), err, code


def scoop_row(name, current, latest, info=""):
    return {
        "Name": name,
        "Installed Version": current,
        "Latest Version": latest,
        "Info": info,
    }


class ManagerTests(unittest.TestCase):
    def setUp(self):
        network_guard = patch.object(
            m.http.client,
            "HTTPSConnection",
            autospec=True,
            side_effect=AssertionError("red real no permitida"),
        )
        self.network = network_guard.start()
        self.addCleanup(network_guard.stop)
        # Un mock de seguridad independiente impide que cualquier test inicie una CLI real.
        subprocess_guard = patch.object(
            m.subprocess, "run", side_effect=AssertionError("proceso real no permitido")
        )
        self.process = subprocess_guard.start()
        self.addCleanup(subprocess_guard.stop)

    def test_optional_note_failure_keeps_detected_update(self):
        row = m._item("npm", "example", "1.0.0", "1.0.1")
        with (
            patch.object(
                m, "_collect", side_effect=lambda k: ([row] if k == "npm" else [], [])
            ),
            patch.object(m, "_local_package_index", return_value=""),
            patch.object(m, "_enrich", side_effect=TypeError),
        ):
            items, warnings = m.scan()
        self.assertEqual([i["id"] for i in items], [row["id"]])
        self.assertTrue(items[0]["actionable"])
        self.assertTrue(any("notas" in warning for warning in warnings))

    def simulated(self, responses, tools=None):
        self.enterContext(
            patch.object(
                m,
                "_exe",
                side_effect=lambda key: key if tools is None or key in tools else None,
            )
        )

        def run(manager, *args, **kwargs):
            result = responses.get((manager, *args))
            if result is None:
                self.fail(f"Comando no previsto: {manager} {args}")
            if isinstance(result, Exception):
                raise result
            if callable(result):
                return result(**kwargs)
            return result

        return self.enterContext(patch.object(m, "_run", side_effect=run))

    def public_response(self, data):
        self.network.side_effect = None
        connection = self.network.return_value
        response = connection.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read1.side_effect = [json.dumps(data).encode(), b""]
        return connection

    @staticmethod
    def npm_packument(package, published_at):
        return {
            "name": package,
            "versions": {"2.0.0": {"name": package, "version": "2.0.0"}},
            "time": {"created": MATURE, "modified": MATURE, "2.0.0": published_at},
        }

    def test_scan_eight_managers_and_official_notes(self):
        wing = table(
            [
                ("Aplicación útil", "Editor.Aplicacion", "1.2.0", "3.0.0", "winget"),
                ("Copilot", "GitHub.Copilot", "1.0.0", "2.0.0", "winget"),
                ("Truncado", "Publisher.App…", "1.0.0", "2.0.0", "winget"),
            ]
        )
        responses = {
            ("winget", "upgrade", "--disable-interactivity"): reply(wing),
            (
                "winget",
                "show",
                "--id",
                "Editor.Aplicacion",
                "--exact",
                "--version",
                "3.0.0",
                "--source",
                "winget",
                "--disable-interactivity",
            ): reply(
                "Notas de la versión:\n  - Corrige un bloqueo.\n  Authorization: secreto\nDirección URL de notas de la versión: https://github.com/editor/app/releases/tag/v3\n"
            ),
            ("scoop", "status"): reply([scoop_row("scoop-tool", "1.0", "2.0")]),
            ("scoop", "config"): reply(datetime.now().astimezone().isoformat()),
            ("scoop", "list"): reply(
                [
                    {
                        "Name": "scoop-tool",
                        "Version": "1.0",
                        "Source": "main",
                        "Info": "Global install",
                    }
                ]
            ),
            ("choco", "outdated", "--limit-output", "--no-progress"): reply(
                "choco-tool|1.0|2.0|false\nheld|1.0|2.0|true\ngolang|1.0|2.0|false",
                code=2,
            ),
            ("npm", "outdated", "--global", "--json"): reply(
                {
                    "@example/npm-tool": {
                        "current": "1.0.0",
                        "latest": "2.0.0",
                        "location": r"C:\Users\secreto",
                    },
                    "@github/copilot": {"current": "1.0.0", "latest": "2.0.0"},
                },
                code=1,
            ),
            ("pnpm", "outdated", "--global", "--json"): reply(
                {"pnpm-tool": {"current": "1.0.0", "latest": "2.0.0"}}, code=1
            ),
            ("pnpm", "--version"): reply("10.9.0\n"),
            ("npm", "root", "--global"): reply(),
            ("pnpm", "list", "--global", "--depth=0", "--json"): reply([]),
            ("bun", "pm", "ls", "--global"): reply(),
            ("uv", "tool", "dir"): reply(),
            ("bun", "outdated", "--global"): reply(
                "│ Package │ Current │ Update │ Latest │\n│ bun-tool │ 1.0.0 │ 1.1.0 │ 2.0.0 │\n│ prerelease │ 3.0.0-alpha.1 │ 3.0.0-alpha.1 │ 2.0.0 │\n"
            ),
            (
                "uv",
                "tool",
                "list",
                "--outdated",
                "--show-version-specifiers",
                "--no-python-downloads",
            ): reply(
                "uv-tool v0.2 [latest: 0.3]\n- uv-tool\npinned v1.0 [required: ==1.0] [latest: 2.0]\n"
            ),
            ("gh", "extension", "list"): reply(
                "gh tool\texample/gh-tool\tv1.0.0\ngh copilot\tgithub/gh-copilot\tv1\n"
            ),
            ("gh", "extension", "upgrade", "gh-tool", "--dry-run"): reply(
                "[tool]: would have upgraded from v1.0.0 to v2.0.0\n"
            ),
        }
        cli = self.simulated(responses)
        items, warnings = m.scan()
        self.assertEqual(warnings, [])
        self.assertEqual(len(items), 10)
        self.assertEqual({r["source"] for r in items}, set(m._LABEL.values()))
        self.assertTrue(
            all(
                r.keys()
                >= {
                    "id",
                    "name",
                    "package",
                    "current",
                    "latest",
                    "source",
                    "notes",
                    "url",
                    "published_at",
                    "actionable",
                }
                for r in items
            )
        )
        data = {r["package"]: r for r in items}
        self.assertEqual(data["Editor.Aplicacion"]["notes"], "Corrige un bloqueo.")
        self.assertEqual(
            data["Editor.Aplicacion"]["url"],
            "https://github.com/editor/app/releases/tag/v3",
        )
        self.assertEqual(data["scoop-tool"]["scope"], "global")
        self.assertFalse(data["scoop-tool"]["actionable"])
        self.assertFalse(data["example/gh-tool"]["actionable"])
        self.assertTrue(all(row["published_at"] is None for row in items))
        self.assertFalse(data["held"]["actionable"])
        self.assertFalse(data["pinned"]["actionable"])
        self.assertNotIn("secreto", json.dumps(items))
        self.assertTrue(
            all(not call.kwargs.get("mutate") for call in cli.call_args_list)
        )

    def test_manager_failure_does_not_hide_another_and_has_no_raw_output(self):
        cli = self.simulated(
            {
                ("npm", "outdated", "--global", "--json"): reply(
                    {"error": {"code": "AUTH", "detail": "token=secreto"}}, code=1
                ),
                ("choco", "outdated", "--limit-output", "--no-progress"): reply(
                    "good|1.0|2.0|false"
                ),
            },
            {"npm", "choco"},
        )
        items, warnings = m.scan()
        self.assertEqual([r["package"] for r in items], ["good"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("npm global", warnings[0])
        self.assertNotIn("secreto", warnings[0])
        self.assertEqual(cli.call_count, 2)

    def test_dedup_disables_cross_manager_matches(self):
        self.simulated(
            {
                ("winget", "upgrade", "--disable-interactivity"): reply(
                    table([("7-Zip", "7zip.7zip", "1.0", "2.0", "winget")])
                ),
                ("choco", "outdated", "--limit-output", "--no-progress"): reply(
                    "7zip.install|1.0|2.0|false"
                ),
            },
            {"winget", "choco"},
        )
        items, warnings = m.scan()
        self.assertEqual(len(items), 1)
        self.assertFalse(items[0]["actionable"])
        self.assertIn("WinGet, Chocolatey", items[0]["notes"])
        self.assertFalse(warnings)

    def test_winget_does_not_include_explicit_upgrade_table(self):
        text = table([("Blocked", "Vendor.App", "1.0", "2.0", "winget")])
        self.simulated(
            {
                ("winget", "upgrade", "--disable-interactivity"): reply(
                    "Los siguientes paquetes requieren un destino explícito para la actualización:\n"
                    + text
                )
            },
            {"winget"},
        )
        self.assertEqual(m.scan(), ([], []))

    def test_exact_commands_and_post_verification_with_mature_source(self):
        cases = {
            "winget": (
                "Vendor.App",
                {"repository": "winget"},
                (
                    "upgrade",
                    "--id",
                    "Vendor.App",
                    "--exact",
                    "--version",
                    "2.0.0",
                    "--source",
                    "winget",
                    "--disable-interactivity",
                ),
            ),
            "choco": (
                "choco-tool",
                {},
                (
                    "upgrade",
                    "choco-tool",
                    "--version=2.0.0",
                    "--fail-on-not-installed",
                    "--fail-on-unfound",
                    "--yes",
                    "--no-progress",
                ),
            ),
            "npm": ("@sample/cli", {}, ("install", "--global", "@sample/cli@2.0.0")),
            "pnpm": ("pnpm-tool", {}, ("add", "--global", "pnpm-tool@2.0.0")),
            "bun": ("bun-tool", {}, ("add", "--global", "bun-tool@2.0.0")),
            "uv": (
                "uv-tool",
                {},
                (
                    "tool",
                    "upgrade",
                    "uv-tool==2.0.0",
                    "--no-python-downloads",
                ),
            ),
        }
        for manager, (package, extra, command) in cases.items():
            with self.subTest(manager=manager):
                row = m._item(manager, package, "1.0.0", "2.0.0", **extra)
                with (
                    patch.object(m, "_scan", return_value=([row], [])),
                    patch.object(
                        m, "_installed_versions", side_effect=[["1.0.0"], ["2.0.0"]]
                    ) as installed,
                    patch.object(m, "_pnpm_major", return_value=10),
                    patch.object(
                        m, "_publication_for", return_value=MATURE
                    ) as published,
                    patch.object(m, "_run", return_value=reply()) as run,
                ):
                    self.assertIsNone(m.update(dict(row)))
                    published.assert_called_once_with(row)
                    run.assert_called_once_with(
                        manager,
                        *command,
                        mutate=True,
                        ok=(0, 3010) if manager == "choco" else (0,),
                    )
                    self.assertEqual(installed.call_count, 2)

    def test_no_update_on_changed_version_ambiguous_or_injected_item(self):
        row = m._item("npm", "@sample/cli", "1.0.0", "2.0.0")
        with (
            patch.object(m, "_scan", return_value=([row], [])) as scan,
            patch.object(m, "_run") as run,
        ):
            for override in (
                {"package": "x&bad"},
                {"current": "--latest"},
                {"latest": "2.0.0;bad"},
                {"actionable": False},
            ):
                with self.assertRaises(ValueError):
                    m.update({**row, **override})
            scan.assert_not_called()
            with self.assertRaisesRegex(m.ManagerError, "cambió"):
                m.update({**row, "latest": "3.0.0"})
            with patch.object(
                m, "_installed_versions", return_value=["1.0.0", "1.0.0"]
            ):
                with self.assertRaisesRegex(m.ManagerError, "única"):
                    m.update(row)
            run.assert_not_called()

    def test_success_exit_without_expected_installed_version_raises(self):
        row = m._item("npm", "demo-cli", "1.0.0", "2.0.0")
        with (
            patch.object(m, "_scan", return_value=([row], [])),
            patch.object(m, "_installed_versions", side_effect=[["1.0.0"], ["3.0.0"]]),
            patch.object(m, "_publication_for", return_value=MATURE),
            patch.object(m, "_run", return_value=reply()) as run,
        ):
            with self.assertRaisesRegex(
                m.ManagerError, "no se confirmó la versión solicitada"
            ):
                m.update(row)
            self.assertTrue(run.call_args.kwargs["mutate"])

    def test_peer_manager_failure_blocks_potential_duplicate_update(self):
        row = m._item("npm", "demo-cli", "1.0.0", "2.0.0")
        with (
            patch.object(
                m, "_scan", return_value=([row], ["pnpm global: consulta incompleta."])
            ),
            patch.object(m, "_run") as run,
        ):
            with self.assertRaisesRegex(m.ManagerError, "otras instalaciones"):
                m.update(row)
            run.assert_not_called()

    def test_unpinnable_managers_cannot_update_even_with_forged_actionable(self):
        for manager, package in (("gh", "github/gh-models"), ("scoop", "tool")):
            with (
                self.subTest(manager=manager),
                patch.object(m, "_scan") as scan,
                patch.object(m, "_run") as run,
            ):
                row = m._item(manager, package, "1.0", "2.0")
                self.assertFalse(row["actionable"])
                with self.assertRaisesRegex(ValueError, "no permite fijar"):
                    m.update({**row, "actionable": True, "published_at": MATURE})
                scan.assert_not_called()
                run.assert_not_called()

    def test_native_exit_and_timeout_are_redacted(self):
        with patch.object(m, "_exe", return_value=r"C:\Apps\gh.exe"):
            self.process.side_effect = None
            self.process.return_value = subprocess.CompletedProcess(
                [], 4, b"private output", b"token=secret"
            )
            with self.assertRaisesRegex(m.ManagerError, "código 4") as error:
                m._run("gh", "extension", "list")
            self.assertNotIn("secret", str(error.exception))
            self.process.side_effect = subprocess.TimeoutExpired("secret", 10)
            with self.assertRaisesRegex(m.ManagerError, "antes de reintentar") as error:
                m._run("gh", "extension", "upgrade", "gh-tool", mutate=True)
            self.assertNotIn("secret", str(error.exception))

    def test_windows_newlines_preserve_uv_installed_version(self):
        self.process.side_effect = None
        self.process.return_value = subprocess.CompletedProcess(
            [], 0, b"uv-tool v2.0\r\n- uv-tool\r\n", b""
        )
        with patch.object(m, "_exe", return_value=r"C:\Apps\uv.exe"):
            self.assertEqual(m._installed_versions("uv", "uv-tool", {}), ["2.0"])

    def test_windows_batch_shims_cannot_receive_metacharacters_and_scoop_uses_ps1(self):
        self.process.side_effect = None
        self.process.return_value = subprocess.CompletedProcess([], 0, b"[]", b"")
        with patch.object(m, "_exe", return_value=r"C:\Program Files\nodejs\npm.cmd"):
            with self.assertRaises(m.ManagerError):
                m._run("npm", "install", "x&command")
            self.process.assert_not_called()
            m._run("npm", "install", "--global", "@sample/cli@2.0.0")
            self.assertIn('/v:off /s /c ""', self.process.call_args.args[0])
            self.assertFalse(self.process.call_args.kwargs["shell"])
        with (
            patch.object(m, "_exe", return_value=r"C:\user's tools\scoop.ps1"),
            patch.object(m, "_which", return_value=None),
        ):
            m._run("scoop", "status")
            argv = self.process.call_args.args[0]
            source = base64.b64decode(argv[-1]).decode("utf-16-le")
            self.assertIn("status --local 6>$null", source)
            self.assertIn("user''s tools", source)
            self.assertNotIn("Bypass", argv)

    def test_scoop_catalog_recency(self):
        self.assertFalse(m._scoop_catalog_recent("2000-01-01T00:00:00+00:00"))
        self.assertTrue(
            m._scoop_catalog_recent(datetime.now().astimezone().isoformat())
        )

    def test_pnpm_groups_cannot_lose_companions(self):
        path = r"C:\global\group\node_modules\@sample\cli"
        trees = [
            {"dependencies": {"@sample/cli": {"from": "@sample/cli", "path": path}}}
        ]
        for manifest, expected in [
            ({"dependencies": {"@sample/cli": "1"}}, True),
            ({"dependencies": {"@sample/cli": "1", "other": "1"}}, False),
        ]:
            with (
                self.subTest(expected=expected),
                patch.object(
                    m.Path, "open", return_value=io.StringIO(json.dumps(manifest))
                ),
            ):
                self.assertEqual(
                    m._pnpm_group_is_single("@sample/cli", trees), expected
                )

    def test_npm_update_round_trip_uses_fresh_outdated_and_local_listing(self):
        package = "typescript"
        installed = "1.0.0"

        def list_installed(**_):
            return reply({"dependencies": {package: {"version": installed}}})

        def install(*, mutate, **_):
            nonlocal installed
            self.assertTrue(mutate)
            installed = "2.0.0"
            return reply()

        cli = self.simulated(
            {
                ("npm", "outdated", "--global", "--json"): reply(
                    {package: {"current": "1.0.0", "latest": "2.0.0"}}, code=1
                ),
                ("npm", "list", "--global", "--depth=0", "--json"): list_installed,
                ("npm", "root", "--global"): reply(),
                ("npm", "install", "--global", f"{package}@2.0.0"): install,
            },
            {"npm"},
        )
        with patch.object(
            m,
            "_public_json",
            side_effect=lambda host, *_args, **_kw: (
                self.npm_packument(package, MATURE)
                if host == "registry.npmjs.org"
                else None
            ),
        ) as public:
            items, warnings = m.scan()
            self.assertFalse(warnings)
            self.assertEqual(items[0]["published_at"], MATURE)
            m.update(items[0])
        self.assertEqual(
            [call.args[0] for call in public.call_args_list],
            ["registry.npmjs.org", "api.github.com", "registry.npmjs.org"],
        )
        self.assertEqual(installed, "2.0.0")
        self.assertEqual(
            [call.args[1] for call in cli.call_args_list],
            ["outdated", "root", "outdated", "list", "install", "list"],
        )

    def test_forged_dates_cannot_override_recent_missing_or_unavailable_source(self):
        row = m._item("npm", "typescript", "1.0.0", "2.0.0")
        forged = {**row, "published_at": MATURE, "url": "https://private.invalid"}
        for source in (
            self.npm_packument("typescript", datetime.now(timezone.utc).isoformat()),
            self.npm_packument("typescript", None),
            OSError("no disponible"),
        ):
            with (
                self.subTest(source=source),
                patch.object(m, "_scan", return_value=([forged], [])),
                patch.object(m, "_installed_versions", return_value=["1.0.0"]),
                patch.object(m, "_public_json", side_effect=[source]) as public,
                patch.object(m, "_run") as run,
            ):
                with self.assertRaises(ValueError):
                    m.update(forged)
                public.assert_called_once_with(
                    "registry.npmjs.org", "/typescript", limit=m._NPM_METADATA_LIMIT
                )
                run.assert_not_called()

    def test_chocolatey_without_verified_date_cannot_update(self):
        row = m._item("choco", "demo", "1.0.0", "2.0.0")
        with (
            patch.object(m, "_scan", return_value=([row], [])),
            patch.object(m, "_installed_versions", return_value=["1.0.0"]),
            patch.object(m, "_run") as run,
        ):
            with self.assertRaises(ValueError):
                m.update({**row, "published_at": MATURE})
            run.assert_not_called()
            self.network.assert_not_called()

    def test_gh_release_uses_public_host_confirmed_by_manifest_and_exact_tag(self):
        row = m._item("gh", "github/gh-models", "v1.0", "v2.0")
        official = "https://github.com/github/gh-models/releases/tag/v2.0"
        manifest = "owner: github\nname: gh-models\nhost: github.com\ntag: v1.0\n"
        self.network.side_effect = None
        connection = self.network.return_value
        response = connection.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read1.side_effect = [
            json.dumps(
                {
                    "tag_name": "v2.0",
                    "draft": False,
                    "html_url": official,
                    "published_at": "2020-01-02T04:00:00+01:00",
                    "body": "## Changes\n- Added an option\n- Token: omit me",
                }
            ).encode(),
            b"",
        ]
        with patch.object(m, "_bounded_local", return_value=manifest):
            m._enrich(row)
        self.network.assert_called_once_with("api.github.com", timeout=3)
        method, path = connection.request.call_args.args
        self.assertEqual(
            (method, path), ("GET", "/repos/github/gh-models/releases/tags/v2.0")
        )
        self.assertNotIn(
            "Authorization", connection.request.call_args.kwargs["headers"]
        )
        self.assertEqual(row["url"], official)
        self.assertEqual(row["published_at"], MATURE)
        self.assertFalse(row["actionable"])
        self.assertIn("Added an option", row["notes"])
        self.assertNotIn("omit me", row["notes"])

    def test_release_rejects_redirect_wrong_tag_and_oversize(self):
        self.network.side_effect = None
        connection = self.network.return_value
        response = connection.getresponse.return_value.__enter__.return_value
        response.status = 302
        self.assertIsNone(m._public_release("github/gh-models", "v2"))
        response.read1.assert_not_called()
        response.status = 200
        response.read1.side_effect = [b'{"tag_name":"v3"}', b""]
        self.assertIsNone(m._public_release("github/gh-models", "v2"))
        response.read1.side_effect = None
        response.read1.return_value = b"abcdef"
        with patch.object(m, "_NOTES_LIMIT", 5):
            self.assertIsNone(m._public_release("github/gh-models", "v2"))

    def test_github_date_never_uses_draft_wrong_repo_wrong_case_tag_or_created_at(self):
        good = {
            "html_url": "https://github.com/github/gh-models/releases/tag/v2.0-RC",
            "tag_name": "v2.0-RC",
            "draft": False,
            "created_at": MATURE,
            "published_at": MATURE,
        }
        for changes in (
            {"draft": True},
            {"tag_name": "v2.0-rc"},
            {"html_url": good["html_url"].replace("-RC", "-rc")},
            {
                "html_url": good["html_url"].replace(
                    "github/gh-models", "other/gh-models"
                )
            },
        ):
            with self.subTest(changes=changes):
                self.public_response({**good, **changes})
                self.assertIsNone(m._public_release("github/gh-models", "v2.0-RC"))
        for invalid in (
            None,
            "2020-01-02",
            "2020-01-02T03:00:00",
            "2020-01-02T03:00:00-00:00",
        ):
            with self.subTest(invalid=invalid):
                self.public_response({**good, "published_at": invalid})
                self.assertIsNone(m._public_release("github/gh-models", "v2.0-RC")[2])

    def test_npm_publication_is_shared_by_node_managers_and_requires_exact_version(
        self,
    ):
        name = "@openai/codex"
        data = self.npm_packument(name, "2020-01-02T03:00:00Z")
        for manager in ("npm", "pnpm", "bun"):
            with self.subTest(manager=manager):
                row = m._item(manager, name, "1.0.0", "2.0.0")
                connection = self.public_response(data)
                self.assertEqual(m._publication_for(row), MATURE)
                self.assertEqual(
                    connection.request.call_args.args, ("GET", "/@openai%2Fcodex")
                )
                self.assertEqual(
                    connection.request.call_args.kwargs["headers"]["Cache-Control"],
                    "no-cache",
                )
                self.assertNotIn(
                    "Authorization", connection.request.call_args.kwargs["headers"]
                )
        for bad in (
            {**data, "name": "other"},
            {**data, "versions": {}},
            {**data, "versions": {"2.0.0": {"name": name, "version": "3.0.0"}}},
            {**data, "time": {"created": MATURE, "modified": MATURE, "3.0.0": MATURE}},
        ):
            with self.subTest(payload=bad):
                self.public_response(bad)
                self.assertIsNone(m._npm_publication(name, "2.0.0"))

    def test_pypi_exact_version_uses_newest_file_and_requires_aware_timestamps(self):
        data = {
            "info": {"name": "ruff", "version": "2.0.0"},
            "urls": [
                {"upload_time_iso_8601": "2020-01-02T04:00:00+05:00"},
                {"upload_time_iso_8601": "2020-01-02T03:00:00Z"},
            ],
        }
        connection = self.public_response(data)
        self.assertEqual(m._pypi_publication("ruff", "2.0.0"), MATURE)
        self.network.assert_called_once_with("pypi.org", timeout=3)
        self.assertEqual(
            connection.request.call_args.args, ("GET", "/pypi/ruff/2.0.0/json")
        )
        for bad in (
            {**data, "info": {"name": "ruff", "version": "3.0.0"}},
            {**data, "info": {"name": "other", "version": "2.0.0"}},
            {**data, "urls": []},
            {**data, "urls": [*data["urls"], {"upload_time": "2020-01-02T05:00:00"}]},
        ):
            with self.subTest(payload=bad):
                self.public_response(bad)
                self.assertIsNone(m._pypi_publication("ruff", "2.0.0"))

    def test_winget_validates_exact_public_package_and_release_link(self):
        row = m._item("winget", "GitHub.cli", "1.0.0", "2.0.0", repository="winget")
        details = (
            "Found GitHub CLI [GitHub.cli]\nVersion: 2.0.0\nRelease Date: 2020-01-02\n"
        )
        official = "https://github.com/cli/cli/releases/tag/v2.0.0"
        for text, accepted in (
            (details + f"Release Notes Url: {official}\n", True),
            (
                "Encontrado GitHub CLI [GitHub.cli]\nVersión: 2.0.0\n"
                f"Dirección URL de notas de la versión: {official}\n",
                True,
            ),
            (details, False),  # El día del manifiesto no tiene huso.
            (
                details
                + f"Release Notes Url: {official.replace('v2.0.0', 'v1.0.0')}\n",
                False,
            ),
            (
                details
                + f"Release Notes Url: {official.replace('cli/cli', 'internal/cli')}\n",
                False,
            ),
            (
                details.replace("Version: 2.0.0", "Version: 3.0.0")
                + f"Release Notes Url: {official}\n",
                False,
            ),
            (
                details.replace("[GitHub.cli]", "[Private.cli]")
                + f"Release Notes Url: {official}\n",
                False,
            ),
        ):
            with (
                self.subTest(text=text),
                patch.object(m, "_run", return_value=reply(text)) as run,
                patch.object(
                    m, "_public_release", return_value=("", official, MATURE)
                ) as release,
            ):
                candidate = row.copy()
                m._enrich(candidate)
                self.assertEqual(
                    candidate["published_at"], MATURE if accepted else None
                )
                run.assert_called_once_with(
                    "winget",
                    "show",
                    "--id",
                    "GitHub.cli",
                    "--exact",
                    "--version",
                    "2.0.0",
                    "--source",
                    "winget",
                    "--disable-interactivity",
                    timeout=10,
                )
                if accepted:
                    release.assert_called_once_with("cli/cli", "v2.0.0")
                else:
                    release.assert_not_called()

    def test_uv_does_not_send_local_build_identifiers(self):
        row = m._item("uv", "ruff", "1.0.0", "2.0.0+local-build")
        m._enrich(row, lambda _: "")
        self.assertIsNone(row["published_at"])
        self.network.assert_not_called()

    def test_private_packages_and_enterprise_extension_do_not_make_http_requests(self):
        manifest = (
            "owner: github\nname: gh-models\nhost: enterprise.invalid\ntag: v1.0\n"
        )
        with patch.object(m, "_bounded_local", return_value=manifest):
            for manager, package, version in (
                ("npm", "@internal/private", "1.0.0"),
                ("pnpm", "@internal/private", "1.0.0"),
                ("bun", "@internal/private", "1.0.0"),
                ("uv", "private-tool", "1.0.0"),
                ("gh", "github/gh-models", "v1.0"),
                ("gh", "internal/gh-private", "v1.0"),
            ):
                row = m._item(manager, package, version, "2.0.0")
                m._enrich(row, lambda _: "")
                self.assertIn("no disponibles", row["notes"])
                self.assertFalse(row["url"])
                self.assertIsNone(row["published_at"])
        self.network.assert_not_called()

    def test_node_and_uv_notes_use_known_public_releases_or_exact_local_sections(self):
        changelog = "## [2.0.0] - 2026-01-01\n- Cambio solicitado.\n## 1.0.0\n- Cambio anterior."
        for manager, package, repo, tag in (
            ("npm", "typescript", "microsoft/TypeScript", "v2.0.0"),
            ("pnpm", "pnpm", "pnpm/pnpm", "v2.0.0"),
            ("bun", "bun", "oven-sh/bun", "bun-v2.0.0"),
            ("uv", "ruff", "astral-sh/ruff", "2.0.0"),
        ):
            with (
                self.subTest(manager=manager),
                patch.object(
                    m,
                    "_public_release",
                    return_value=(
                        "Nota pública",
                        "https://github.com/example/release",
                        MATURE,
                    ),
                ) as release,
                patch.object(m, "_public_json", return_value=None),
            ):
                row = m._item(manager, package, "1.0.0", "2.0.0")
                m._enrich(row)
                release.assert_called_once_with(repo, tag)
                self.assertEqual(row["notes"], "Nota pública")
                self.assertIsNone(row["published_at"])
            with (
                patch.object(m, "_public_release", return_value=None),
                patch.object(m, "_public_json", return_value=None),
                patch.object(
                    m, "_local_package_root", return_value=m.Path(r"C:\ficticio")
                ),
                patch.object(m, "_bounded_local", return_value=changelog),
            ):
                row = m._item(manager, package, "1.0.0", "2.0.0")
                m._enrich(row)
                self.assertEqual(row["notes"], "Cambio solicitado.")
                self.assertIsNone(row["published_at"])
        self.assertFalse(m._changelog_section(changelog, "2.0"))

    def test_scoop_and_choco_metadata_links_are_not_fetched(self):
        scoop = m._item("scoop", "tool", "1.0", "2.0", bucket="main")
        good = "https://github.com/publisher/tool/releases"
        with (
            patch.object(m, "_exe", return_value=r"C:\fake\shims\scoop.ps1"),
            patch.object(
                m,
                "_bounded_local",
                return_value=json.dumps({"version": "2.0", "changelog": good}),
            ),
        ):
            m._enrich(scoop)
        self.assertEqual(scoop["url"], good)
        self.assertIn("exactas no disponibles", scoop["notes"])
        choco = m._item("choco", "tool", "1.0", "2.0")
        nuspec = f"<package><metadata><id>tool</id><version>1.0</version><releaseNotes>{good}</releaseNotes></metadata></package>"
        with (
            patch.dict(m.os.environ, {"ChocolateyInstall": r"C:\Chocolatey"}),
            patch.object(m, "_bounded_local", return_value=nuspec),
        ):
            m._enrich(choco)
        self.assertEqual(choco["url"], good)
        self.assertFalse(m._safe_metadata_link(good + "?token=secret"))
        self.assertFalse(m._safe_metadata_link("https://internal.local/changelog"))
        self.network.assert_not_called()


if __name__ == "__main__":
    unittest.main()
