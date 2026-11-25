"""Inventario local y actualizaciones explícitas fuera de los gestores.

portables.json: lista de objetos con id, name, path (absoluta a un .exe),
repo (propietario/repositorio oficial de GitHub), y opcionalmente asset
(nombre exacto del .exe en Releases) y version (referencia manual si el PE
no expone versión). La instalación exige versión PE y SHA-256 de GitHub.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import time
import tomllib
from urllib.error import URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from release_policy import require_mature
import skills_cli


_DOCS = {
    "Claude Code": "https://code.claude.com/docs/en/mcp",
    "Codex": "https://developers.openai.com/codex/extend/mcp",
    "OpenCode": "https://opencode.ai/docs/mcp-servers/",
}
_PACKAGES = {
    ("npm", "@upstash/context7-mcp"): "https://github.com/upstash/context7",
    ("npm", "@playwright/mcp"): "https://github.com/microsoft/playwright-mcp",
    (
        "npm",
        "chrome-devtools-mcp",
    ): "https://github.com/ChromeDevTools/chrome-devtools-mcp",
    (
        "npm",
        "@modelcontextprotocol/server-filesystem",
    ): "https://github.com/modelcontextprotocol/servers",
    (
        "npm",
        "@modelcontextprotocol/server-memory",
    ): "https://github.com/modelcontextprotocol/servers",
    ("pypi", "mcp-server-git"): "https://github.com/modelcontextprotocol/servers",
    ("pypi", "mcp-server-fetch"): "https://github.com/modelcontextprotocol/servers",
}
# Solo ramas y repositorios públicos identificados; nunca consultar un origin arbitrario.
_SKILLS = {
    "anthropics/skills": "main",
    "openai/skills": "main",
    "vercel-labs/agent-skills": "main",
    "vercel-labs/skills": "main",
}
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
_NPM = re.compile(r"(?:@[a-z0-9][a-z0-9_.-]*/)?[a-z0-9][a-z0-9_.-]*")
_PYPI = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_VERSION = re.compile(r"[vV]?(\d{1,8}(?:\.\d{1,8}){0,3})", re.ASCII)
_REV = re.compile(r"[0-9a-f]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_JSONC = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/|,(?=\s*[}\]])')
_COMMENTS = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/')
_ASSET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}\.exe", re.IGNORECASE)
_DOWNLOAD_HOSTS = {
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
}
_MAX_TEXT = 8 * 1024 * 1024
_MAX_EXE = 256 * 1024 * 1024


def _object(value):
    return value if isinstance(value, dict) else {}


def _key(value):
    match = _VERSION.fullmatch(value) if isinstance(value, str) else None
    if not match:
        return None
    parts = tuple(map(int, match[1].split(".")))
    return parts + (0,) * (4 - len(parts))


def _newer(current, latest):
    installed, available = _key(current), _key(latest)
    return None if installed is None or available is None else available > installed


def _publication(value):
    if (
        not isinstance(value, str)
        or not _TIMESTAMP.fullmatch(value)
        or value.endswith("-00:00")
    ):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(
            timezone.utc
        )
    except (ValueError, OverflowError):
        return None


def _iso(value):
    return None if value is None else value.isoformat()


def _stable_release(release):
    return (
        _key(release.get("tag_name")) is not None
        and release.get("draft") is False
        and release.get("prerelease") is False
    )


def _github_release(repo, metadata):
    return _object(metadata.get(f"https://api.github.com/repos/{repo}/releases/latest"))


def _local_path(path):
    if (
        not path.is_absolute()
        or ".." in path.parts
        or str(path).startswith(("\\\\", "//"))
    ):
        return False
    # En Windows también cubre junctions y otros puntos de reanálisis.
    for part in reversed((path, *path.parents)):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if part.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
            return False
    return True


def _read(path, kind="json"):
    if not _local_path(path):
        raise ValueError("Ruta de configuración no admitida.")
    with path.open("rb") as stream:
        raw = stream.read(_MAX_TEXT + 1)
    if len(raw) > _MAX_TEXT:
        raise ValueError("Configuración demasiado grande.")
    text = raw.decode("utf-8-sig")
    if kind == "toml":
        return tomllib.loads(text)
    if kind == "jsonc":
        text = _COMMENTS.sub(lambda m: m[0] if m[0].startswith('"') else " ", text)
        text = _JSONC.sub(lambda m: "" if m[0] == "," else m[0], text)
    return json.loads(text)


class _Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        if (
            url.scheme != "https"
            or url.netloc not in _DOWNLOAD_HOSTS
            or urlsplit(req.full_url).netloc != "github.com"
        ):
            raise URLError("Redirección no admitida.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url):
    # Sin proxy ambiental, credenciales, cookies ni autenticación configurada por el usuario.
    request = Request(
        url, headers={"User-Agent": "ParteSemanal", "Cache-Control": "no-cache"}
    )
    return build_opener(ProxyHandler({}), _Redirect()).open(request, timeout=8)


class _Metadata:
    def __init__(self):
        self.cache = {}
        self.skill_blob_budget = 30

    def get(self, url):
        if url not in self.cache:
            try:
                with _open(url) as stream:
                    raw = stream.read(_MAX_TEXT + 1)
                self.cache[url] = json.loads(raw) if len(raw) <= _MAX_TEXT else None
            except (OSError, HTTPException, ValueError, RecursionError):
                self.cache[url] = None
        return self.cache[url]


def _notes(text):
    if not isinstance(text, str):
        return ""
    return "".join(ch for ch in text[:4000] if ch.isprintable() or ch == "\n").strip()


def _item(
    id_,
    name,
    package,
    source,
    notes,
    *,
    current="",
    latest="",
    url="",
    actionable=False,
    update_available=None,
    published_at=None,
):
    return dict(
        id="ext:" + id_,
        name=name,
        package=package,
        source=source,
        notes=notes,
        current=current,
        latest=latest,
        url=url,
        actionable=actionable,
        update_available=update_available,
        published_at=published_at,
    )


def _home_var(name, default):
    value = Path(os.environ[name]) if os.environ.get(name) else default
    return value if value.is_absolute() else default


def _opencode_dirs(home):
    return dict.fromkeys(
        [
            home / ".config" / "opencode",
            _home_var("XDG_CONFIG_HOME", home / ".config") / "opencode",
            _home_var("OPENCODE_CONFIG_DIR", home / ".config" / "opencode"),
        ]
    )


def _configs(home, cwd):
    claude = _home_var("CLAUDE_CONFIG_DIR", home / ".claude")
    codex = _home_var("CODEX_HOME", home / ".codex")
    yield "Claude Code", home / ".claude.json", "json"
    if claude != home / ".claude":
        yield "Claude Code", claude / ".claude.json", "json"
    yield "Claude Code", cwd / ".mcp.json", "json"
    for path in dict.fromkeys([codex / "config.toml", cwd / ".codex" / "config.toml"]):
        yield "Codex", path, "toml"
    dirs = dict.fromkeys([*_opencode_dirs(home), cwd, cwd / ".opencode"])
    paths = dict.fromkeys(
        folder / name for folder in dirs for name in ("opencode.json", "opencode.jsonc")
    )
    custom = os.environ.get("OPENCODE_CONFIG")
    if custom and Path(custom).suffix in {".json", ".jsonc"}:
        paths[Path(custom).absolute()] = None
    for path in paths:
        yield "OpenCode", path, path.suffix[1:]


def _servers(client, config, cwd):
    config = _object(config)
    if client == "OpenCode":
        block = _object(config.get("mcp"))
        # V2 envuelve los servidores; también admite inventariar las entradas antiguas.
        yield from _object(block.get("servers", block)).items()
    elif client == "Codex":
        yield from _object(config.get("mcp_servers")).items()
    else:
        yield from _object(config.get("mcpServers")).items()
        for key, project in _object(config.get("projects")).items():
            if os.path.normcase(key.replace("/", os.sep)) == os.path.normcase(str(cwd)):
                yield from _object(_object(project).get("mcpServers")).items()


def _launcher(client, server):
    command = server.get("command")
    if server.get("url") or server.get("environment_id", "local") != "local":
        return None
    if client == "OpenCode":
        return (
            command
            if server.get("type") == "local" and isinstance(command, list) and command
            else None
        )
    if (
        not isinstance(command, str)
        or not command
        or server.get("type", "stdio") != "stdio"
    ):
        return None
    args = server.get("args", [])
    return [command, *(args if isinstance(args, list) else [])]


def _package(argv):
    # Nunca se ejecuta; tampoco se reenvían opciones, rutas ni argumentos del servidor.
    if not isinstance(argv[0], str):
        return "", "", ""
    name = argv[0].casefold()
    args = iter(argv[1:])
    if name in {"cmd", "cmd.exe"}:
        if str(next(args, "")).casefold() != "/c":
            return "", "", ""
        name = str(next(args, "")).casefold()
    if name in {"npx", "npx.cmd", "npx.exe", "bunx", "bunx.exe"}:
        ecosystem, pattern, separator, flags = "npm", _NPM, "@", {"-y", "--yes", "--"}
        manager = "bun" if name.startswith("bunx") else "npm"
    elif name in {"uvx", "uvx.exe"}:
        ecosystem, pattern, separator, flags = "pypi", _PYPI, "==", {"--"}
        manager = "uv"
    else:
        return "", "", ""
    for arg in args:
        if not isinstance(arg, str):
            break
        if arg in flags:
            continue
        package, at, version = (
            arg[1:].partition(separator)
            if ecosystem == "npm" and arg.startswith("@")
            else arg.partition(separator)
        )
        if ecosystem == "npm" and arg.startswith("@"):
            package = "@" + package
        if not pattern.fullmatch(package) or len(package) > 214:
            break
        if ecosystem == "pypi":
            package = re.sub(r"[-_.]+", "-", package).lower()
        return (
            manager,
            package,
            (version if _key(version) else "fijada") if at else "",
        )
    return "", "", ""


def _mcp_release(ecosystem, package, metadata):
    # Solo los nombres de la lista pública; nunca solicitar una versión fijada localmente.
    if (ecosystem, package) not in _PACKAGES:
        return "", None
    if ecosystem == "npm":
        data = _object(
            metadata.get(f"https://registry.npmjs.org/{quote(package, safe='@')}")
        )
        version = _object(data.get("dist-tags")).get("latest")
        if data.get("name") != package or not _key(version):
            return "", None
        manifest = _object(_object(data.get("versions")).get(version))
        if manifest.get("version") != version or manifest.get("name") != package:
            return version, None
        return version, _iso(_publication(_object(data.get("time")).get(version)))

    data = _object(metadata.get(f"https://pypi.org/pypi/{package}/json"))
    info = _object(data.get("info"))
    name, version = info.get("name"), info.get("version")
    if (
        not isinstance(name, str)
        or re.sub(r"[-_.]+", "-", name).lower() != package
        or not _key(version)
    ):
        return "", None
    files = data.get("urls")  # En este endpoint son los archivos de info.version.
    if info.get("yanked") is not False or not isinstance(files, list) or not files:
        return version, None
    uploads = [
        _publication(_object(file).get("upload_time_iso_8601")) for file in files
    ]
    if any(upload is None for upload in uploads) or not any(
        _object(file).get("yanked") is False for file in files
    ):
        return version, None
    return version, _iso(min(uploads))


def _mcp(managed, metadata, home, cwd, warnings):
    rows = {}
    for client, path, kind in _configs(home, cwd):
        try:
            config = _read(path, kind)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            warnings.append(f"{client}: no se pudo leer una configuración MCP local.")
            continue
        for alias, entry in _servers(client, config, cwd):
            entry = _object(entry)
            argv = _launcher(client, entry)
            if not argv:
                continue
            manager, package, pinned = _package(argv)
            ecosystem = "pypi" if manager == "uv" else "npm"
            if "copilot" in alias.lower() or "copilot" in package:
                continue
            label = alias if _ID.fullmatch(alias) else "servidor local"
            consumer = f"{client}: {label}"
            candidates = []
            if package and not pinned:
                for row in managed:
                    source = str(row.get("source", "")).lower()
                    target = str(row.get("package", ""))
                    if manager == "uv" and source in {"uv", "uv tool", "uv tools"}:
                        target = re.sub(r"[-_.]+", "-", target).lower()
                    elif manager not in {"npm", "bun"} or source not in {
                        manager,
                        f"{manager} global",
                    }:
                        continue
                    if package == target:
                        candidates.append(row)
            if len(candidates) == 1:
                used = candidates[0].get("used_by")
                values = (
                    [v for v in used if isinstance(v, str)]
                    if isinstance(used, list)
                    else []
                )
                candidates[0]["used_by"] = list(dict.fromkeys([*values, consumer]))
                continue
            official = _PACKAGES.get((ecosystem, package))
            if official:
                latest, published_at = _mcp_release(ecosystem, package, metadata)
                notes = (
                    "Versión fijada en la configuración; el lanzador no se ejecutó."
                    if pinned
                    else "No se comprobó la versión que resuelve el lanzador en su caché."
                )
                notes += " Consulta el proyecto oficial para cambiar la versión. No se modificó la configuración."
            else:
                latest, published_at = "", None
                notes = "Servidor local detectado. No se ejecutó su comando ni se consultó un origen sin verificar."
            if entry.get("disabled") is True or entry.get("enabled") is False:
                notes = "Deshabilitado en esta configuración. " + notes
            key = hashlib.sha256(
                f"{client}\0{path}\0{alias}".encode("utf-8", "surrogatepass")
            ).hexdigest()[:24]
            rows[key] = _item(
                f"mcp:{key}",
                consumer,
                package if official else label,
                "MCP",
                notes,
                current=pinned if official and _key(pinned) else "",
                latest=latest,
                url=official or _DOCS[client],
                update_available=_newer(pinned, latest),
                published_at=published_at,
            )
    return list(rows.values())


def _skill_roots(home, cwd):
    return dict.fromkeys(
        [
            home / ".agents" / "skills",
            home / ".claude" / "skills",
            _home_var("CLAUDE_CONFIG_DIR", home / ".claude") / "skills",
            _home_var("CODEX_HOME", home / ".codex") / "skills",
            cwd / ".agents" / "skills",
            cwd / ".claude" / "skills",
            cwd / ".codex" / "skills",
            cwd / ".opencode" / "skills",
            *(path / "skills" for path in _opencode_dirs(home)),
        ]
    )


def _skill_paths(home, cwd, warnings):
    for root in _skill_roots(home, cwd):
        try:
            if not _local_path(root) or not root.is_dir():
                continue
            if (root / ".git").exists():
                yield root
                continue
            for child in sorted(root.iterdir()):
                if _local_path(child) and child.is_dir() and (child / ".git").exists():
                    yield child
        except OSError:
            warnings.append("Skills Git: no se pudo leer una carpeta local.")


def _skill_tree(entry, metadata):
    repo, ref, path = (entry.get(k) for k in ("source", "ref", "skillPath"))
    repo = repo.lower() if isinstance(repo, str) else ""
    if entry.get("sourceType") != "github" or repo not in _SKILLS:
        return None, "Origen no reconocido como un repositorio público conocido."
    if ref is None:
        ref = "HEAD"
    elif ref != _SKILLS[repo]:
        return None, "La referencia fijada no es una rama oficial comprobable."
    if not isinstance(path, str):
        return None, "El lock no registra una ruta de la skill."
    parts = path.replace("\\", "/").split("/")
    if (
        len(parts) < 2
        or parts[-1].lower() != "skill.md"
        or any(
            not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", part) or part in {".", ".."}
            for part in parts
        )
    ):
        return (
            None,
            "La ruta no permite verificar un árbol de carpeta de forma inequívoca.",
        )
    folder = "/".join(parts[:-1])
    # No se publican la ruta local, skillPath, sourceUrl, ref arbitrarios ni hashes locales.
    tree = _object(
        metadata.get(f"https://api.github.com/repos/{repo}/git/trees/{ref}?recursive=1")
    )
    if tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
        return None, "El árbol público no está disponible o está incompleto."
    items = [_object(item) for item in tree["tree"]]
    path = "/".join(parts)
    directory = [
        item
        for item in items
        if item.get("path") == folder and item.get("type") == "tree"
    ]
    if (
        len(directory) != 1
        or not _valid_hash(directory[0].get("sha"), _REV)
        or not any(
            item.get("path") == path and item.get("type") == "blob" for item in items
        )
    ):
        return (
            None,
            "La carpeta o el SKILL.md oficial ya no aparece en la referencia comprobada.",
        )
    return (repo, folder, directory[0]["sha"], items), ""


def _skill_release(repo, metadata):
    release = _github_release(repo, metadata)
    # Una etiqueta movible podría atribuir al commit nuevo una publicación vieja.
    if not _stable_release(release) or release.get("immutable") is not True:
        return None, None
    published_at = _publication(release.get("published_at"))
    if published_at is None:
        return None, None
    api = f"https://api.github.com/repos/{repo}"
    tag = release["tag_name"]
    ref = _object(metadata.get(f"{api}/git/ref/tags/{tag}"))
    if ref.get("ref") != f"refs/tags/{tag}":
        return None, None
    obj = _object(ref.get("object"))
    if obj.get("type") == "tag" and _valid_hash(obj.get("sha"), _REV):
        sha = obj["sha"]  # Obtenido de la etiqueta pública, nunca de Git local.
        annotated = _object(metadata.get(f"{api}/git/tags/{sha}"))
        if annotated.get("sha") != sha or annotated.get("tag") != tag:
            return None, None
        obj = _object(annotated.get("object"))
    if obj.get("type") == "commit" and _valid_hash(obj.get("sha"), _REV):
        return obj["sha"], _iso(published_at)
    return None, None


def _valid_hash(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _locked_publication(repo, folder, tree_sha, metadata):
    commit, published_at = _skill_release(repo, metadata)
    if published_at is None:
        return None
    api = f"https://api.github.com/repos/{repo}/git"
    released_commit = _object(metadata.get(f"{api}/commits/{commit}"))
    root = _object(released_commit.get("tree")).get("sha")
    if released_commit.get("sha") != commit or not _valid_hash(root, _REV):
        return None
    tree = _object(metadata.get(f"{api}/trees/{root}?recursive=1"))
    if (
        tree.get("sha") != root
        or tree.get("truncated") is not False
        or not isinstance(tree.get("tree"), list)
    ):
        return None
    directories = [
        item.get("sha")
        for item in map(_object, tree["tree"])
        if item.get("path") == folder and item.get("type") == "tree"
    ]
    return published_at if directories == [tree_sha] else None


def _project_skill_hash(repo, folder, items, metadata):
    # Formato v2 de skills-lock.json: SHA-256 de rutas UTF-8 y contenido enmarcado;
    # no equivale a un SHA de árbol Git. Rechazar árboles con enlaces, sin adivinar.
    files = {}
    prefix = folder + "/"
    remaining = _MAX_TEXT
    for item in items:
        full = item.get("path")
        if not isinstance(full, str) or not full.startswith(prefix):
            continue
        path = full[len(prefix) :]
        parts = path.split("/")
        if "metadata.json" in parts or any(
            p in {".git", "__pycache__", "__pypackages__"} for p in parts[:-1]
        ):
            continue
        if item.get("type") == "tree":
            continue
        sha, size = item.get("sha"), item.get("size")
        if (
            item.get("type") != "blob"
            or item.get("mode") not in {"100644", "100755"}
            or not _valid_hash(sha, _REV)
            or type(size) is not int
            or not 0 <= size <= remaining
            or path in files
            or "\\" in path
            or len(files) >= 24
        ):
            return None
        files[path] = (sha, size)
        remaining -= size
    if not files:
        return None
    result = hashlib.sha256()
    try:
        for path in sorted(files, key=lambda name: name.encode("utf-8")):
            sha, size = files[path]
            if metadata.skill_blob_budget <= 0:
                return None
            metadata.skill_blob_budget -= 1
            data = _object(
                metadata.get(f"https://api.github.com/repos/{repo}/git/blobs/{sha}")
            )
            if data.get("encoding") != "base64" or not isinstance(
                data.get("content"), str
            ):
                return None
            raw = base64.b64decode(data["content"].replace("\n", ""), validate=True)
            if (
                len(raw) != size
                or hashlib.sha1(f"blob {size}\0".encode() + raw).hexdigest() != sha
            ):
                return None
            if b"\0" not in raw:
                raw = raw.replace(b"\r\n", b"\n")
            result.update(
                path.encode("utf-8") + b"\0" + str(len(raw)).encode() + b"\0" + raw
            )
    except (ValueError, UnicodeError):
        return None
    return result.hexdigest()


def _locked_skills(home, cwd, metadata, warnings):
    state = _home_var("XDG_STATE_HOME", Path())
    global_lock = (
        state / "skills" if state.is_absolute() else home / ".agents"
    ) / ".skill-lock.json"
    covered = set()
    for path, base, is_global, schema in (
        (global_lock, home, True, 3),
        (cwd / "skills-lock.json", cwd, False, 2),
    ):
        try:
            lock = _read(path)
        except FileNotFoundError:
            continue
        except (ValueError, OSError, RecursionError):
            lock = None
        if not isinstance(lock, dict) or not isinstance(lock.get("skills"), dict):
            warnings.append(f"Skills: no se pudo leer {path.name}.")
            continue
        if type(lock.get("version")) is not int or lock["version"] != schema:
            warnings.append(
                f"Skills: versión de {path.name} no compatible; no se compararon hashes."
            )
            continue
        for name, entry in sorted(lock["skills"].items()):
            if not _ID.fullmatch(name) or "copilot" in name.casefold():
                continue
            local = base / ".agents" / "skills" / name
            if not _skill_marker(local) or (local / ".git").exists():
                continue
            covered.add(local)
            entry = _object(entry)
            current = entry.get("skillFolderHash" if is_global else "computedHash")
            if not _valid_hash(current, _REV if is_global else _SHA256):
                current = ""
            url, latest = "", ""
            published_at = None
            details = "El lock no registra un hash compatible para la copia instalada."
            if current:
                info, details = _skill_tree(entry, metadata)
                if info is not None:
                    repo, folder, tree_sha, items = info
                    url = f"https://github.com/{repo}"
                    latest = (
                        tree_sha
                        if is_global
                        else _project_skill_hash(repo, folder, items, metadata) or ""
                    )
                    if not latest:
                        details = "No se pudo calcular el hash de contenido v2 del árbol público."
                    elif latest == current:
                        details = (
                            "La revisión oficial coincide con la registrada en el lock."
                        )
                    else:
                        details = (
                            "La revisión oficial difiere de la registrada en el lock."
                        )
                    if latest:
                        published_at = _locked_publication(
                            repo, folder, tree_sha, metadata
                        )
            yield _item(
                f"skill-lock:{'global' if is_global else 'proyecto'}:{name.lower()}",
                name,
                name,
                "Skills CLI",
                f"{details} No se verificaron ni modificaron los archivos locales; actualización manual.",
                current=current,
                latest=latest,
                url=url,
                update_available=(latest != current) if current and latest else None,
                published_at=published_at,
            )
    unknown = 0
    for root in _skill_roots(home, cwd):
        try:
            if not _local_path(root) or not root.is_dir() or (root / ".git").exists():
                continue
            unknown += sum(
                child not in covered
                and _skill_marker(child)
                and not (child / ".git").exists()
                and "copilot" not in child.name.casefold()
                for child in root.iterdir()
            )
        except OSError:
            continue
    if unknown:
        count = "1 carpeta" if unknown == 1 else f"{unknown} carpetas"
        warnings.append(
            f"Skills: {count} sin origen Git verificable ni registro compatible; revisión manual."
        )


def _skill_marker(path):
    try:
        marker = path / "SKILL.md"
        return _local_path(marker) and marker.is_file()
    except OSError:
        return False


class _GitError(RuntimeError):
    pass


def _git(path, *args):
    # Ejecutable Git del PATH absoluto, no scripts .cmd ni binarios de la skill.
    try:
        folders = [part for part in os.get_exec_path() if _local_path(Path(part))]
        name = "git.exe" if os.name == "nt" else "git"
        executable = next(
            (
                candidate
                for part in folders
                if not Path(part).is_relative_to(path)
                and (candidate := Path(part) / name).is_file()
                and _local_path(candidate)
            ),
            None,
        )
    except OSError:
        executable = None
    if executable is None:
        raise _GitError("No se encontró un ejecutable Git compatible.")
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC"}
    }
    env.update(
        PATH=os.pathsep.join(folders),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_ALLOW_PROTOCOL="https",
        GIT_TRACE="0",
    )
    command = [
        str(executable),
        "--no-pager",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "credential.helper=",
        "-c",
        "http.followRedirects=false",
        "-c",
        "http.sslVerify=true",
        "-c",
        "gc.auto=0",
        "-c",
        "maintenance.auto=false",
        "-c",
        "fetch.negotiationAlgorithm=noop",
    ]
    if args[0] != "config":
        command.extend(["--git-dir", str(path / ".git"), "--work-tree", str(path)])
    command.extend(args)
    try:
        result = subprocess.run(
            command,
            cwd=executable.parent,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=25,
            check=True,
        )
        return result.stdout.decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        raise _GitError("Git no pudo completar la operación de forma segura.") from None


def _git_origin(path):
    base = path / ".git"
    config = base / "config"
    if not _local_path(config) or not config.is_file():
        raise _GitError("Solo se admiten repositorios Git autónomos, sin enlaces.")
    if any(
        (base / name).exists()
        for name in (
            "commondir",
            "config.worktree",
            "objects/info/alternates",
            "info/attributes",
            "info/grafts",
            "shallow",
            "MERGE_HEAD",
            "REBASE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "BISECT_START",
            "sequencer",
            "rebase-apply",
            "rebase-merge",
        )
    ):
        raise _GitError("Estado o configuración local de Git no compatible.")
    if not all(
        _local_path(base / name)
        for name in (
            "HEAD",
            "index",
            "refs",
            "objects",
            "packed-refs",
            "FETCH_HEAD",
            "ORIG_HEAD",
            "logs",
            "info",
        )
    ):
        raise _GitError("Repositorio Git con rutas enlazadas.")
    raw = _git(
        path, "config", "--file", str(config), "--no-includes", "--null", "--list"
    )
    entries = {}
    for record in raw.rstrip("\0").split("\0"):
        key, _, value = record.partition("\n")
        if key in entries:
            raise _GitError("Configuración Git duplicada; revisión manual.")
        entries[key] = value
    origin = entries.get("remote.origin.url", "")
    match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+?)(?:\.git)?/?", origin)
    repo = match[1].lower() if match else ""
    if repo not in _SKILLS:
        raise _GitError("Origen Git no reconocido; revisión manual.")
    branch = _SKILLS[repo]
    allowed = {
        "core.repositoryformatversion": {"0"},
        "core.filemode": {"true", "false"},
        "core.bare": {"false"},
        "core.logallrefupdates": {"true", "false"},
        "core.symlinks": {"false"},
        "core.ignorecase": {"true", "false"},
        "core.autocrlf": {"true", "false", "input"},
        "remote.origin.url": {origin},
        "remote.origin.fetch": {
            "+refs/heads/*:refs/remotes/origin/*",
            f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
        },
        f"branch.{branch}.remote": {"origin"},
        f"branch.{branch}.merge": {f"refs/heads/{branch}"},
        f"branch.{branch}.vscode-merge-base": {f"origin/{branch}"},
    }
    if any(value not in allowed.get(key, ()) for key, value in entries.items()):
        raise _GitError("Configuración Git no compatible; revisión manual.")
    for directory in ("refs", "objects", "logs", "info"):
        tree = base / directory
        if not tree.exists():
            continue
        for folder, subdirs, files in os.walk(tree, onerror=_reraise):
            if any(not _local_path(Path(folder) / name) for name in (*subdirs, *files)):
                raise _GitError("Repositorio Git con rutas enlazadas.")
    return repo, branch


def _reraise(error):
    raise error


def _tree_path(path, entry):
    filename = entry.partition("\t")[2]
    relative = Path(filename)
    return bool(
        filename
        and not relative.anchor
        and ":" not in filename
        and all(part.casefold() != ".git" for part in relative.parts)
        and _local_path(path / relative)
    )


def _git_state(path, branch):
    current = _git(path, "rev-parse", "--verify", "HEAD").strip()
    if not _REV.fullmatch(current):
        raise _GitError("No se pudo verificar el commit local.")
    ref = _git(path, "symbolic-ref", "--quiet", "HEAD").strip()
    if ref != f"refs/heads/{branch}":
        raise _GitError("No está activa la rama oficial.")
    index = _git(path, "ls-files", "-v", "--stage", "-z").split("\0")
    entries = [line for line in index if line]
    if not any(line.endswith(("\tSKILL.md", "/SKILL.md")) for line in entries):
        raise _GitError("El repositorio no contiene una skill rastreada.")
    if any(not line.startswith(("H 100644 ", "H 100755 ")) for line in entries):
        raise _GitError(
            "Índice Git con submódulos, enlaces o archivos excluidos de la revisión."
        )
    if any(not _tree_path(path, line) for line in entries):
        raise _GitError("El árbol local contiene rutas enlazadas.")
    dirty = bool(
        _git(
            path,
            "status",
            "--porcelain=v1",
            "--ignored=matching",
            "--untracked-files=normal",
            "--ignore-submodules=none",
        )
    )
    return current, dirty


def _skill(path, metadata):
    token = hashlib.sha256(os.fsencode(path)).hexdigest()[:24]
    name = path.name if _ID.fullmatch(path.name) else "Skill Git"
    entry = _item(f"skill:{token}", name, name, "Skill Git", "")
    try:
        repo, branch = _git_origin(path)
        entry["url"] = f"https://github.com/{repo}"
        current, dirty = _git_state(path, branch)
    except (OSError, _GitError) as error:
        entry["notes"] = (
            str(error)
            if isinstance(error, _GitError)
            else "No se pudo leer el repositorio local."
        )
        return entry
    entry["current"] = current
    # Solo se transmite una ruta pública fija; nunca el SHA ni el estado local.
    info = _object(
        metadata.get(f"https://api.github.com/repos/{repo}/commits/{branch}")
    )
    latest = info.get("sha")
    if isinstance(latest, str) and _REV.fullmatch(latest):
        entry["latest"] = latest
        released_commit, published_at = _skill_release(repo, metadata)
        if released_commit == latest:
            entry["published_at"] = published_at
        entry["update_available"] = current != latest
        message = _notes(_object(info.get("commit")).get("message"))
        advice = (
            "Hay cambios locales o archivos sin rastrear; no se actualizará."
            if dirty
            else "La actualización exige que el commit oficial descienda del local."
            if current != latest
            else "La skill ya está en el commit oficial."
        )
        entry["notes"] = (
            f"{advice}\n\nÚltimo commit oficial: {message}" if message else advice
        )
        entry["actionable"] = not dirty and current != latest
    else:
        entry["notes"] = "No se pudo comprobar el commit oficial."
    return entry


def _update_skill(item, home, cwd):
    for path in _skill_paths(home, cwd, []):
        token = hashlib.sha256(os.fsencode(path)).hexdigest()[:24]
        if item["id"] != f"ext:skill:{token}":
            continue
        fresh = _skill(path, _Metadata())
        _verify_item(item, fresh)
        repo, branch = _git_origin(path)
        url = f"https://github.com/{repo}.git"
        require_mature(fresh)
        _git(
            path,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-auto-maintenance",
            "--refmap=",
            url,
            f"refs/heads/{branch}",
        )
        target = _git(path, "rev-parse", "--verify", "FETCH_HEAD").strip()
        current, dirty = _git_state(path, branch)
        if target != fresh["latest"] or current != fresh["current"] or dirty:
            raise ValueError("El origen o la copia local cambió. Vuelve a revisar.")
        _git(path, "merge-base", "--is-ancestor", current, target)
        tree = _git(path, "ls-tree", "-r", "-z", target).split("\0")
        if any(
            line
            and (
                not line.startswith(("100644 blob ", "100755 blob "))
                or not _tree_path(path, line)
            )
            for line in tree
        ):
            raise ValueError(
                "El commit oficial contiene enlaces o submódulos; revisión manual."
            )
        _git(
            path,
            "merge",
            "--ff-only",
            "--no-autostash",
            "--no-overwrite-ignore",
            target,
        )
        return
    raise ValueError("La skill ya no está disponible en las carpetas inspeccionadas.")


def _portable_records(data_dir, warnings):
    try:
        raw = _read(data_dir.absolute() / "portables.json")
    except FileNotFoundError:
        return
    except (OSError, ValueError, RecursionError):
        raw = None
    if not isinstance(raw, list):
        warnings.append("portables.json debe contener una lista JSON válida.")
        return
    records = []
    ids, paths = {}, {}
    for index, raw_entry in enumerate(raw, 1):
        item = _object(raw_entry)
        key, name, local, repo = (item.get(k) for k in ("id", "name", "path", "repo"))
        asset, version = item.get("asset", ""), item.get("version", "")
        if not all(
            isinstance(x, str) for x in (key, name, local, repo, asset, version)
        ):
            warnings.append(f"Portable #{index}: faltan campos de texto obligatorios.")
            continue
        path = Path(local)
        asset = asset or path.name
        if (
            not _ID.fullmatch(key)
            or not name.strip()
            or len(name) > 100
            or not name.isprintable()
            or not _REPO.fullmatch(repo)
            or repo.split("/")[1] in {".", ".."}
            or repo.endswith(".git")
            or not _ASSET.fullmatch(asset)
            or path.suffix.lower() != ".exe"
            or not path.is_absolute()
            or ".." in path.parts
            or any(ch in local for ch in ("\0", "\n", "\r"))
            or ":" in str(path)[len(path.drive) :]
            or (version and not _key(version))
        ):
            warnings.append(
                f"Portable #{index}: identificador, nombre, ruta, origen, asset o versión inválidos."
            )
            continue
        if "copilot" in f"{key} {name} {repo} {asset}".lower():
            continue
        try:
            if not _local_path(path):
                raise OSError
        except OSError:
            warnings.append(
                f"Portable #{index}: la ruta debe ser local y no usar enlaces."
            )
            continue
        key = key.lower()
        path_key = os.path.normcase(str(path))
        ids[key] = ids.get(key, 0) + 1
        paths[path_key] = paths.get(path_key, 0) + 1
        records.append((index, key, path_key, name.strip(), path, repo, asset, version))
    for index, key, path_key, name, path, repo, asset, version in records:
        if ids[key] != 1 or paths[path_key] != 1:
            warnings.append(f"Portable #{index}: identificador o ruta duplicados.")
        else:
            yield key, name, path, repo, asset, version


def _pe_version(path):
    if os.name != "nt":
        return ""
    import ctypes
    from ctypes import wintypes

    # Consulta el recurso VS_VERSIONINFO como datos; no inicia ni carga el .exe.
    api = ctypes.WinDLL("version.dll", winmode=0x800, use_last_error=True)
    api.GetFileVersionInfoSizeW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    api.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    api.GetFileVersionInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
    ]
    api.GetFileVersionInfoW.restype = wintypes.BOOL
    api.VerQueryValueW.argtypes = [
        wintypes.LPCVOID,
        wintypes.LPCWSTR,
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.UINT),
    ]
    api.VerQueryValueW.restype = wintypes.BOOL
    size = api.GetFileVersionInfoSizeW(str(path), None)
    if not 0 < size <= _MAX_TEXT:
        return ""
    buffer = ctypes.create_string_buffer(size)
    if not api.GetFileVersionInfoW(str(path), 0, size, buffer):
        return ""
    value, length = wintypes.LPVOID(), wintypes.UINT()
    if (
        not api.VerQueryValueW(buffer, "\\", ctypes.byref(value), ctypes.byref(length))
        or length.value < 24
    ):
        return ""
    signature, _, file_hi, file_lo, product_hi, product_lo = struct.unpack(
        "<6I", ctypes.string_at(value, 24)
    )
    if signature != 0xFEEF04BD:
        return ""
    hi, lo = (
        (product_hi, product_lo) if product_hi or product_lo else (file_hi, file_lo)
    )
    parts = [hi >> 16, hi & 0xFFFF, lo >> 16, lo & 0xFFFF]
    return ".".join(map(str, parts)) if any(parts) else ""


def _pe_machine(path):
    with path.open("rb") as stream:
        dos = stream.read(64)
        if len(dos) != 64 or dos[:2] != b"MZ":
            return None
        offset = struct.unpack_from("<I", dos, 60)[0]
        if not 64 <= offset <= _MAX_TEXT:
            return None
        stream.seek(offset)
        coff = stream.read(24)
        if len(coff) != 24 or coff[:4] != b"PE\x00\x00":
            return None
        machine, _, _, _, _, _, flags = struct.unpack_from("<HHIIIHH", coff, 4)
        return machine if flags & 0x0002 and not flags & 0x2000 else None


def _asset(release, repo, tag, name):
    if not _key(tag) or not isinstance(release.get("assets"), list):
        return None
    assets = [a for a in release["assets"] if _object(a).get("name") == name]
    if len(assets) != 1:
        return None
    asset = assets[0]
    expected = f"https://github.com/{repo}/releases/download/{tag}/{name}"
    digest, size = asset.get("digest"), asset.get("size")
    if (
        asset.get("browser_download_url") != expected
        or not isinstance(digest, str)
        or not re.fullmatch(r"sha256:[a-fA-F0-9]{64}", digest)
        or type(size) is not int
        or not 0 < size <= _MAX_EXE
    ):
        return None
    return expected, digest[7:].lower(), size


def _portable(record, metadata):
    key, name, path, repo, asset, version = record
    item = _item(
        f"portable:{key}",
        name,
        repo,
        "Portable",
        "",
        url=f"https://github.com/{repo}/releases/latest",
    )
    try:
        installed = _pe_version(path) if path.is_file() else ""
    except OSError:
        installed = ""
    item["current"] = installed or version
    release = _github_release(repo, metadata)
    tag = release.get("tag_name")
    if not _stable_release(release):
        item["notes"] = (
            "No se encontró una versión estable de GitHub con etiqueta numérica."
        )
        return item, None
    item["latest"] = tag
    item["published_at"] = _iso(_publication(release.get("published_at")))
    item["update_available"] = _newer(installed, tag)
    info = _asset(release, repo, tag, asset)
    current = _key(item["current"])
    if not installed:
        status = "No se pudo verificar la versión del .exe local. La actualización es manual."
    elif current >= _key(tag):
        status = "No hay una versión estable posterior."
    elif info is None:
        status = "No hay un .exe con el nombre registrado, URL oficial y digest SHA-256. La actualización es manual."
    else:
        status = "Se puede reemplazar el .exe sin ejecutarlo. Cierra el programa antes de actualizar."
        item["actionable"] = True
        # Vincula el consentimiento al destino y al artefacto mostrados en el informe.
        item["fingerprint"] = hashlib.sha256(
            os.fsencode(path) + b"\0" + repr(info).encode()
        ).hexdigest()
    body = _notes(release.get("body"))
    item["notes"] = f"{status}\n\nNotas oficiales:\n{body}" if body else status
    return item, info


def _verify_item(requested, fresh):
    fields = ("id", "current", "latest", "package", "url", "fingerprint")
    if not fresh["actionable"] or any(requested.get(k) != fresh.get(k) for k in fields):
        raise ValueError(
            "El elemento o la versión cambiaron. Vuelve a revisar antes de actualizar."
        )


def _replace_exe(path, info, latest, current):
    url, checksum, size = info
    try:
        if not _local_path(path) or not path.is_file():
            raise ValueError("El portable local ya no está disponible.")
        before = path.stat()
        machine = _pe_machine(path)
        if not machine or _pe_version(path) != current:
            raise ValueError("No se pudo comprobar el ejecutable local.")
        digest = hashlib.sha256()
        received = 0
        deadline = time.monotonic() + 120
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=path.parent, prefix=".parte-", suffix=".exe", delete=False
            ) as stream:
                tmp = Path(stream.name)
                with _open(url) as download:
                    while chunk := download.read(65536):
                        received += len(chunk)
                        if received > size or time.monotonic() > deadline:
                            raise ValueError("Descarga demasiado grande o lenta.")
                        digest.update(chunk)
                        stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            if received != size or digest.hexdigest() != checksum:
                raise ValueError("La descarga no coincide con el SHA-256 oficial.")
            if _pe_machine(tmp) != machine or _key(_pe_version(tmp)) != _key(latest):
                raise ValueError(
                    "La arquitectura o versión interna del .exe descargado no coincide."
                )
            if not _local_path(path) or path.stat() != before:
                raise ValueError("El ejecutable local cambió durante la descarga.")
            os.replace(tmp, path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    except OSError:
        raise RuntimeError(
            "No se pudo descargar o reemplazar el portable. Cierra el programa y verifica el acceso a la carpeta."
        ) from None


def scan(managed: list[dict], data_dir: Path) -> tuple[list[dict], list[str]]:
    """Lee configuraciones y metadatos públicos; no ejecuta MCP ni instala nada."""
    home, cwd = Path.home(), Path.cwd()
    metadata, warnings = _Metadata(), []
    rows = _mcp(managed, metadata, home, cwd, warnings)
    rows.extend(_skill(path, metadata) for path in _skill_paths(home, cwd, warnings))
    rows.extend(_locked_skills(home, cwd, metadata, warnings))
    skills_cli.check(rows, cwd, warnings)
    rows.extend(
        _portable(record, metadata)[0]
        for record in _portable_records(data_dir, warnings)
    )
    return rows, list(dict.fromkeys(warnings))


def update(item: dict, data_dir: Path) -> None:
    """Actualiza una skill Git o un portable comprobados; jamás ejecuta el MCP."""
    key = item.get("id")
    if not isinstance(key, str) or item.get("actionable") is not True:
        raise ValueError("Este elemento requiere actualización manual.")
    if key.startswith("ext:skill:"):
        _update_skill(item, Path.home(), Path.cwd())
        return
    if key.startswith("ext:portable:"):
        for record in _portable_records(data_dir, []):
            if key == f"ext:portable:{record[0]}":
                fresh, asset = _portable(record, _Metadata())
                _verify_item(item, fresh)
                require_mature(fresh)
                _replace_exe(record[2], asset, fresh["latest"], fresh["current"])
                return
    raise ValueError("Este elemento ya no es actualizable.")
