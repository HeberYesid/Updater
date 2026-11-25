"""Adaptadores de gestores de Windows, sin dependencias externas."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import time
import unicodedata
from urllib.parse import quote, unquote, urlsplit
import xml.etree.ElementTree as ET

from release_policy import require_mature


_LABEL = {
    "winget": "WinGet",
    "scoop": "Scoop",
    "choco": "Chocolatey",
    "npm": "npm global",
    "pnpm": "pnpm global",
    "bun": "Bun global",
    "uv": "uv tools",
    "gh": "GitHub CLI extensions",
}
_SIMPLE = r"[A-Za-z0-9][A-Za-z0-9._-]{0,179}"
_JS_NAME = rf"(?:@{_SIMPLE}/)?{_SIMPLE}"
_GH_NAME = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/gh-[A-Za-z0-9][A-Za-z0-9._-]{0,100}"
_VERSION = r"[A-Za-z0-9][A-Za-z0-9._+-]{0,79}"
_SEMVER = r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-([A-Za-z0-9.-]+))?(?:\+[A-Za-z0-9.-]+)?"
_PEP = r"(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc|\.post|\.dev)[0-9]+)*(?:\+[a-z0-9]+(?:[._-][a-z0-9]+)*)?"
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_WINGET_EMPTY = {0x8A150014, 0x8A15002B}
_DESKTOP_GROUP = {"winget", "scoop", "choco"}
_NODE_GROUP = {"npm", "pnpm", "bun"}
_PUBLIC_JS = {
    "npm": ("npm/cli", "v"),
    "pnpm": ("pnpm/pnpm", "v"),
    "@pnpm/exe": ("pnpm/pnpm", "v"),
    "bun": ("oven-sh/bun", "bun-v"),
    "typescript": ("microsoft/TypeScript", "v"),
    "@openai/codex": ("openai/codex", "rust-v"),
    "@anthropic-ai/claude-code": ("anthropics/claude-code", "v"),
    "opencode-ai": ("sst/opencode", "v"),
    "@playwright/mcp": ("microsoft/playwright-mcp", "v"),
}
_PUBLIC_UV = {
    "ruff": ("astral-sh/ruff", ""),
    "uv": ("astral-sh/uv", ""),
    "pipx": ("pypa/pipx", ""),
    "httpie": ("httpie/cli", ""),
    "black": ("psf/black", ""),
}
_PUBLIC_GH = {"github/gh-models", "dlvhdr/gh-dash", "cli/gh-webhook"}
_PUBLIC_WINGET = {
    "github.cli": ("cli/cli", "v"),
    "microsoft.powershell": ("PowerShell/PowerShell", "v"),
    "microsoft.windowsterminal": ("microsoft/terminal", "v"),
    "microsoft.windowsterminal.preview": ("microsoft/terminal", "v"),
}
_UNPINNABLE = {"scoop", "gh"}
_NOTES_LIMIT = 256 * 1024
# El registro npm solo incluye el mapa de fechas en el documento completo.
_NPM_METADATA_LIMIT = 48 * 1024 * 1024


class ManagerError(RuntimeError):
    """Fallo seguro de mostrar: nunca contiene stderr ni rutas del usuario."""


def _exe(manager):
    names = {
        "scoop": ("scoop.ps1",),
        "npm": ("npm.exe", "npm.cmd"),
        "pnpm": ("pnpm.exe", "pnpm.cmd"),
    }.get(manager, (f"{manager}.exe",))
    return next((found for name in names if (found := _which(name))), None)


def _which(name):
    # .ps1 no suele figurar en PATHEXT; buscar solo en entradas absolutas de PATH.
    for entry in os.get_exec_path():
        directory = Path(entry.strip('"'))
        if directory.is_absolute() and (candidate := directory / name).is_file():
            return str(candidate)
    return None


def _decode(raw):
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="replace")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("oem" if os.name == "nt" else "utf-8", errors="replace")
    return text.replace("\r\n", "\n")


def _run(manager, *args, ok=(0,), mutate=False, timeout=None):
    exe = _exe(manager)
    if not exe:
        raise ManagerError("ejecutable no disponible en PATH")
    argv = [os.path.abspath(exe), *args]
    cmd = None
    if manager == "scoop":
        # Scoop devuelve objetos PowerShell; el puente conserva las columnas y su alcance.
        operation, *values = args
        if operation == "status":
            body = "$r = @(& $scoop status --local 6>$null | Select-Object Name,'Installed Version','Latest Version',Info); ConvertTo-Json -InputObject $r -Compress"
        elif operation == "list":
            body = "$r = @(& $scoop list 6>$null | Select-Object Name,Version,Source,Info); ConvertTo-Json -InputObject $r -Compress"
        elif operation == "config":
            body = "& $scoop config last_update"
        elif (
            operation == "update"
            and len(values) in (1, 2)
            and _matches(_SIMPLE, values[0])
            and values[1:] in ([], ["--global"])
        ):
            scope = " --global" if values[1:] else ""
            body = f"& $scoop update '{values[0]}' --independent{scope}"
        else:
            raise ManagerError("operación Scoop no válida")
        literal = argv[0].replace("'", "''")
        script = (
            "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; "
            "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
            f"$scoop = '{literal}'; $global:LASTEXITCODE = 0; {body}; exit $LASTEXITCODE"
        )
        powershell = _which("pwsh.exe") or _system_path(
            r"WindowsPowerShell\v1.0\powershell.exe"
        )
        argv = [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            base64.b64encode(script.encode("utf-16-le")).decode("ascii"),
        ]
    elif Path(argv[0]).suffix.lower() in {".cmd", ".bat"}:
        # Los shims npm/pnpm son batch. Nunca aceptar sintaxis de cmd en sus operandos.
        if re.search(r'[%"\r\n]', argv[0]) or any(
            not _matches(r"[A-Za-z0-9@/._=+\-]+", a) for a in args
        ):
            raise ManagerError("argumentos no seguros para el shim de Windows")
        cmd = _system_path("cmd.exe")
        command = " ".join([f'"{argv[0]}"', *args])
        argv = f'"{cmd}" /d /v:off /s /c "{command}"'
    env = os.environ.copy()
    env.pop("FORCE_COLOR", None)
    env.pop("GH_FORCE_TTY", None)
    env.update(
        NO_COLOR="1",
        GH_PROMPT_DISABLED="1",
        COREPACK_ENABLE_AUTO_PIN="0",
        COREPACK_ENABLE_NETWORK="0",
        COREPACK_ENABLE_PROJECT_SPEC="0",
    )
    try:
        result = subprocess.run(
            argv,
            shell=False,
            executable=cmd,
            # El inventario global no pertenece al proyecto ni a sus ancestros.
            cwd=os.environ.get("SystemRoot") if manager == "pnpm" else None,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=env,
            timeout=timeout or (900 if mutate else 60),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        suffix = "; comprueba el estado antes de reintentar" if mutate else ""
        raise ManagerError(f"se agotó el tiempo de espera{suffix}") from None
    except OSError:
        raise ManagerError("no se pudo iniciar el comando") from None
    if result.returncode not in ok and (result.returncode & 0xFFFFFFFF) not in ok:
        raise ManagerError(f"el comando terminó con código {result.returncode}")
    return (
        _ANSI.sub("", _decode(result.stdout)),
        _ANSI.sub("", _decode(result.stderr)),
        result.returncode,
    )


def _system_path(file):
    return str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / file)


def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _valid(manager, package):
    pattern = (
        _GH_NAME
        if manager == "gh"
        else _JS_NAME
        if manager in {"npm", "pnpm", "bun"}
        else _SIMPLE
    )
    return _matches(pattern, package)


def _valid_version(manager, value):
    if not _matches(r"[^\s]{1,80}", value):
        return False
    return _matches(
        {"uv": _PEP, "npm": _SEMVER, "pnpm": _SEMVER, "bun": _SEMVER}.get(
            manager, _VERSION
        ),
        value,
    )


def _excluded(package, name=""):
    if "copilot" in f"{package} {name}".casefold():
        return True
    leaf = package.casefold().rsplit("/", 1)[-1]
    return leaf in {
        "cargo",
        "cargo-binstall",
        "rustup",
        "rustup.install",
        "rustlang.rustup",
        "go",
        "golang",
        "golang.go",
        "goup",
        "gvm",
    }


def _item(
    manager,
    package,
    current,
    latest,
    *,
    name=None,
    notes="",
    url="",
    actionable=True,
    **extra,
):
    if not _valid(manager, package) or _excluded(package, name or ""):
        return None
    if (
        not all(_valid_version(manager, v) for v in (current, latest))
        or current.casefold() == latest.casefold()
        or any(
            v.casefold() in {"unknown", "desconocido", "latest"}
            for v in (current, latest)
        )
    ):
        return None
    return dict(
        id=f"mgr:{manager}:{package.casefold()}",
        name=name or package,
        package=package,
        current=current,
        latest=latest,
        source=_LABEL[manager],
        notes=notes,
        url=url,
        published_at=None,
        actionable=actionable and manager not in _UNPINNABLE,
        **extra,
    )


def _json(text, expected):
    try:
        data = json.loads(text)
    except ValueError:
        raise ManagerError("respuesta JSON no reconocida") from None
    if not isinstance(data, expected):
        raise ManagerError("estructura JSON no reconocida")
    return data


def _winget_rows(text):
    # WinGet alinea por celdas; dos columnas llenas tienen un solo espacio entre ellas.
    def width(c):
        if unicodedata.combining(c):
            return 0
        return 2 if unicodedata.east_asian_width(c) in {"W", "F"} else 1

    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.search(
            r"(?:require(?:s)? explicit|destino expl[ií]cito|pinned|anclad[oa]s?|fijad[oa]s?)",
            line,
            re.I,
        ):
            return
        if not re.fullmatch(r"-{3,} *", line) or not i:
            continue
        header = lines[i - 1]
        columns = list(re.finditer(r"\S+", header))
        if len(columns) not in (3, 4, 5) or columns[1].group().casefold() != "id":
            raise ManagerError("tabla WinGet no reconocida para este idioma o formato")
        starts = [sum(map(width, header[: m.start()])) for m in columns]
        for row in lines[i + 1 :]:
            if not row.strip():
                break
            fields = [""] * len(starts)
            column = position = 0
            for c in row:
                if column + 1 < len(starts) and position >= starts[column + 1]:
                    column += 1
                fields[column] += c
                position += width(c)
            fields = [field.strip() for field in fields]
            if not fields[2]:
                break
            if _matches(_SIMPLE, fields[1]):
                yield fields
        return


def _winget(items, warnings):
    text, err, code = _run(
        "winget", "upgrade", "--disable-interactivity", ok=(0, *_WINGET_EMPTY)
    )
    if err.strip() or re.search(
        r"(?im)^.*(?:failed (?:to|when).*sourc|error.*origen).*$", text
    ):
        warnings.append("WinGet: al menos un origen devolvió un aviso o error.")
    if code:
        return
    for fields in _winget_rows(text):
        if len(fields) < 4:
            continue
        name, package, current, latest, *sources = fields
        source = sources[0] if sources else ""
        if _excluded(package, name):
            continue
        if (
            "…" in name
            or "..." in name
            or not _matches(r"[\w .,&!()+™®©’'–-]{1,160}", name)
        ):
            name = package
        safe = source in {"winget", "msstore"}
        items.append(
            _item(
                "winget",
                package,
                current,
                latest,
                name=name,
                repository=source if safe else "",
                actionable=safe,
                notes="" if safe else "WinGet no indicó un origen estándar inequívoco.",
            )
        )


def _choco(items, warnings):
    text, _, code = _run(
        "choco", "outdated", "--limit-output", "--no-progress", ok=(0, 2)
    )
    seen = False
    for line in text.splitlines():
        fields = line.split("|")
        if len(fields) != 4 or fields[3].casefold() not in {"true", "false"}:
            continue
        seen = True
        package, current, latest, pinned = fields
        held = pinned.casefold() == "true"
        items.append(
            _item(
                "choco",
                package,
                current,
                latest,
                actionable=not held,
                notes="Chocolatey tiene una versión fijada." if held else "",
            )
        )
    if code == 2 and not seen:
        warnings.append(
            "Chocolatey: se indicaron pendientes, pero no se pudo leer el formato."
        )


def _scoop_list():
    return _json(_run("scoop", "list")[0], list)


def _scoop(items, warnings):
    statuses = _json(_run("scoop", "status")[0], list)
    if not statuses:
        return
    installed = _scoop_list()
    recent = _scoop_catalog_recent(_run("scoop", "config")[0].strip())
    for row in statuses:
        if not isinstance(row, dict):
            continue
        package, current, latest = (
            row.get(k) for k in ("Name", "Installed Version", "Latest Version")
        )
        matches = [
            entry
            for entry in installed
            if isinstance(entry, dict) and entry.get("Name") == package
        ]
        entry = matches[0] if len(matches) == 1 else {}
        scope = "global" if "Global install" in str(entry.get("Info", "")) else "user"
        blocked = (
            not _matches(_SIMPLE, entry.get("Source"))
            or entry.get("Version") != current
            or bool(row.get("Info"))
        )
        notes = (
            "Scoop: instalación retenida, no estándar o de alcance ambiguo."
            if blocked
            else "Actualiza manualmente: Scoop no permite fijar la versión de destino."
        )
        if not recent and not blocked:
            notes = "El catálogo local no es reciente. Ejecuta `scoop update` por separado y vuelve a buscar."
        items.append(
            _item(
                "scoop",
                package,
                current,
                latest,
                scope=scope,
                bucket=entry.get("Source")
                if _matches(_SIMPLE, entry.get("Source"))
                else "",
                actionable=not blocked and recent,
                notes=notes,
            )
        )


def _semver_key(value):
    match = re.fullmatch(_SEMVER, value)
    if not match:
        return ()
    pre = match[4]
    sequence = (
        tuple((0, int(p)) if p.isdigit() else (1, p) for p in pre.split("."))
        if pre
        else ()
    )
    return (*map(int, match.groups()[:3]), pre is None, sequence)


def _node_items(manager, items, warnings):
    text, err, code = _run(manager, "outdated", "--global", "--json", ok=(0, 1))
    if manager == "pnpm":
        text = re.sub(r"\A(?:\[WARN\][^\n]*\n)+", "", text)
    data = _json(text, dict) if text.strip() else {}
    if "error" in data and isinstance(data["error"], dict) and "code" in data["error"]:
        raise ManagerError("el gestor notificó un error de consulta")
    if not data and (code or err.strip() and not text.strip()):
        raise ManagerError("no se pudo confirmar el resultado de la consulta")
    for package, row in data.items():
        entries = row if isinstance(row, list) else [row]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            current, latest = entry.get("current"), entry.get("latest")
            if (
                _valid_version(manager, current)
                and _valid_version(manager, latest)
                and _semver_key(current) < _semver_key(latest)
            ):
                alias = any(
                    entry.get(k) not in (None, "", package)
                    for k in ("name", "packageName", "alias")
                )
                blocked = alias or len(entries) != 1
                items.append(
                    _item(
                        manager,
                        package,
                        current,
                        latest,
                        actionable=not blocked,
                        notes="Paquete con alias o varias instalaciones."
                        if blocked
                        else "",
                    )
                )
    if manager == "pnpm" and any(row for row in items if row and row["actionable"]):
        try:
            if _pnpm_major() < 11:
                return
            trees = _node_trees("pnpm")
        except ManagerError as exc:
            warnings.append(
                f"pnpm global: no se pudieron comprobar los grupos ({exc})."
            )
            trees = []
        for row in items:
            if (
                row
                and row["actionable"]
                and not _pnpm_group_is_single(row["package"], trees)
            ):
                row["actionable"] = False
                row["notes"] = (
                    "No se confirmó un grupo global dedicado a este paquete; actualízalo manualmente."
                )


def _bun(items, warnings):
    text, err, code = _run("bun", "outdated", "--global", ok=(0, 1))
    if code and "missing package.json, nothing outdated" in err.casefold():
        return
    if code or re.search(r"(?im)^\s*error:", err + "\n" + text):
        raise ManagerError("Bun notificó un error de consulta")
    for line in text.splitlines():
        if not line.strip().startswith(("│", "|")):
            continue
        fields = [x.strip() for x in re.split("[│|]", line.strip())[1:-1]]
        if len(fields) < 4:
            continue
        package, current, _, latest = fields[:4]
        if (
            _valid_version("bun", current)
            and _valid_version("bun", latest)
            and _semver_key(current) < _semver_key(latest)
        ):
            items.append(_item("bun", package, current, latest))


def _uv(items, warnings):
    text, err, code = _run(
        "uv",
        "tool",
        "list",
        "--outdated",
        "--show-version-specifiers",
        "--no-python-downloads",
        ok=(0, 2),
    )
    if code:
        if "unexpected argument '--outdated'" not in err:
            raise ManagerError(f"el comando terminó con código {code}")
        installed, diagnostic, _ = _run(
            "uv", "tool", "list", "--show-version-specifiers", "--no-python-downloads"
        )
        if "no tools installed" in (
            installed + diagnostic
        ).casefold() and not re.search(r"(?m)^\S+ v\d", installed):
            return
        warnings.append(
            "uv tools: esta versión de uv no permite consultar novedades con --outdated. Actualiza uv para revisar sus herramientas."
        )
        return
    for line in text.splitlines():
        match = re.fullmatch(
            rf"({_SIMPLE}) v(\S+)(.*?)\s+\[latest: (\S+)\]", line.strip()
        )
        if match:
            package, current, requirement, latest = match.groups()
            # No reemplazar herramientas fijadas o de origen directo a ciegas.
            blocked = bool(requirement.strip())
            items.append(
                _item(
                    "uv",
                    package,
                    current,
                    latest,
                    actionable=not blocked,
                    notes="La herramienta tiene una restricción o un origen explícito."
                    if blocked
                    else "",
                )
            )


def _gh_list():
    text, err, code = _run("gh", "extension", "list", ok=(0, 1))
    if code and "no installed extensions found" not in err.casefold():
        raise ManagerError("no se pudo listar las extensiones instaladas")
    rows = []
    for line in text.splitlines():
        match = re.fullmatch(
            r"gh ([A-Za-z0-9][A-Za-z0-9._-]*)\s+(\S+)\s+(\S+)", line.strip()
        )
        if match:
            name, repo, version = match.groups()
            if (
                _valid("gh", repo)
                and repo.split("/", 1)[1].casefold() == f"gh-{name.casefold()}"
            ):
                rows.append((name, repo, version))
    return rows


def _gh(items, warnings):
    for name, repo, version in _gh_list():
        if _excluded(repo):
            continue
        try:
            text, _, _ = _run("gh", "extension", "upgrade", f"gh-{name}", "--dry-run")
        except ManagerError as exc:
            warnings.append(f"GitHub CLI extensions: una consulta falló ({exc}).")
            continue
        match = re.search(
            rf"(?m)^\[\s*{re.escape(name)}\]: would have upgraded from (\S+) to (\S+)\s*$",
            text,
        )
        if match and match[1] == version:
            items.append(
                _item(
                    "gh",
                    repo,
                    version,
                    match[2],
                    name=f"gh {name}",
                    notes="Actualiza manualmente: GitHub CLI no permite fijar la versión de destino.",
                )
            )


_SCANNERS = {
    "winget": _winget,
    "scoop": _scoop,
    "choco": _choco,
    "npm": lambda items, notes: _node_items("npm", items, notes),
    "pnpm": lambda items, notes: _node_items("pnpm", items, notes),
    "bun": _bun,
    "uv": _uv,
    "gh": _gh,
}


def _collect(manager):
    items, warnings = [], []
    try:
        if _exe(manager):
            _SCANNERS[manager](items, warnings)
    except ManagerError as exc:
        warnings.append(f"{_LABEL[manager]}: {exc}.")
    except (ValueError, OSError):
        warnings.append(f"{_LABEL[manager]}: no se pudo interpretar el resultado.")
    return [row for row in items if row], warnings


def _key(item):
    package = item["package"].casefold()
    manager = item["id"].split(":")[1]
    if manager == "gh" or package.startswith("@"):
        # Una extensión y un paquete npm no son necesariamente el mismo artefacto.
        return ("gh" if manager == "gh" else "js", package)
    if manager == "winget" and item.get("repository") == "msstore":
        package = item["name"].casefold()
    if manager == "winget" and "." in package:
        package = package.split(".", 1)[1]
    package = re.sub(r"\.(?:install|portable)$", "", package)
    package = re.sub(r"[^a-z0-9]", "", package)
    aliases = {
        "7zip": "7zip",
        "7zip7zip": "7zip",
        "githubcli": "gh",
        "visualstudiocode": "vscode",
        "pythonpython3": "python3",
        "microsoftpowershell": "powershell",
        "openjsnodejslts": "nodejslts",
    }
    return "app", aliases.get(package, package)


def _dedupe(items):
    groups = {}
    for row in items:
        groups.setdefault(_key(row), []).append(row)
    result = []
    for rows in groups.values():
        row = rows[0].copy()
        if len(rows) > 1:
            row["actionable"] = False
            row["ambiguous"] = True
            labels = ", ".join(dict.fromkeys(r["source"] for r in rows))
            row["notes"] = (
                f"Más de una coincidencia ({labels}); confirma el gestor y actualiza manualmente."
            )
        result.append(row)
    return result


def _release_notes(text, headings):
    """Texto breve: no copiar URL, rutas, comandos ni campos de credenciales."""
    lines = []
    for line in text.splitlines():
        line = line.strip().lstrip("# -*").strip()
        if (
            line
            and len(line) <= 200
            and not re.search(
                r"[<>`\\@]|://|\b(?:password|passwd|token|secret|api.?key|authorization|credential)\b",
                line,
                re.I,
            )
        ):
            lines.append(line)
        if len(lines) == headings:
            break
    return "\n".join(lines)


def _bounded_local(path):
    if not path:
        return ""
    if os.name == "nt" and not re.match(r"^[A-Za-z]:[\\/]", str(path)):
        return ""
    path = path.resolve()
    if os.name == "nt" and not re.match(r"^[A-Za-z]:[\\/]", str(path)):
        return ""
    if not path.is_file():
        return ""
    with path.open("rb") as stream:
        data = stream.read(_NOTES_LIMIT + 1)
    return _decode(data) if len(data) <= _NOTES_LIMIT else ""


def _public_json(host, path, *, accept="application/json", limit=None):
    # Destinos fijos y nombres públicos preidentificados por cada adaptador.
    # Sin tokens, cookies, redirecciones ni proxies del entorno.
    limit = _NOTES_LIMIT if limit is None else limit
    deadline = time.monotonic() + 5
    with closing(http.client.HTTPSConnection(host, timeout=3)) as connection:
        connection.request(
            "GET",
            path,
            headers={
                "User-Agent": "ParteSemanal/1",
                "Accept": accept,
                "Cache-Control": "no-cache",
                "Connection": "close",
            },
        )
        with connection.getresponse() as response:
            if response.status != 200:
                return None
            data = bytearray()
            while len(data) <= limit:
                if time.monotonic() >= deadline:
                    return None
                chunk = response.read1(min(65536, limit + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            if len(data) > limit:
                return None
    return _json(data, dict)


def _publication_time(value):
    if not _matches(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
        value,
    ) or value.endswith("-00:00"):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(
            timezone.utc
        )
    except (ValueError, OverflowError):
        return None


def _iso_utc(value):
    timestamp = _publication_time(value)
    return timestamp.isoformat() if timestamp is not None else None


def _matches_release_url(url, repo, tag):
    match = re.fullmatch(
        r"https://github\.com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/releases/tag/"
        r"([A-Za-z0-9._+%-]+)",
        url,
    )
    return bool(
        match and match[1].casefold() == repo.casefold() and unquote(match[2]) == tag
    )


def _public_release(repo, tag):
    allowed = _PUBLIC_GH | {
        name.casefold()
        for mapping in (_PUBLIC_JS, _PUBLIC_UV, _PUBLIC_WINGET)
        for name, _ in mapping.values()
    }
    if repo.casefold() not in allowed or not _matches(_VERSION, tag):
        return None
    quoted_tag = quote(tag, safe="")
    release = _public_json(
        "api.github.com",
        f"/repos/{repo}/releases/tags/{quoted_tag}",
        accept="application/vnd.github+json",
    )
    if (
        release
        and release.get("tag_name") == tag
        and release.get("draft") is False
        and _matches_release_url(str(release.get("html_url", "")), repo, tag)
    ):
        body = release.get("body")
        return (
            _release_notes(body, 6) if isinstance(body, str) else "",
            f"https://github.com/{repo}/releases/tag/{quoted_tag}",
            _iso_utc(release.get("published_at")),
        )
    return None


def _npm_publication(package, version):
    if package not in _PUBLIC_JS or not _matches(_SEMVER, version):
        return None
    data = _public_json(
        "registry.npmjs.org", f"/{quote(package, safe='@')}", limit=_NPM_METADATA_LIMIT
    )
    if not data or data.get("name") != package:
        return None
    versions, times = data.get("versions"), data.get("time")
    if isinstance(versions, dict) and isinstance(times, dict):
        exact = versions.get(version)
        if (
            isinstance(exact, dict)
            and exact.get("name") == package
            and exact.get("version") == version
        ):
            return _iso_utc(times.get(version))
    return None


def _pypi_publication(package, version):
    # PyPI no admite etiquetas locales de compilaciones privadas o derivadas.
    if package not in _PUBLIC_UV or not _matches(_PEP, version) or "+" in version:
        return None
    data = _public_json("pypi.org", f"/pypi/{package}/{quote(version, safe='')}/json")
    if not data:
        return None
    info, files = data.get("info"), data.get("urls")
    if (
        not isinstance(info, dict)
        or info.get("name") != package
        or info.get("version") != version
        or not isinstance(files, list)
        or not files
    ):
        return None
    # PyPI fecha las subidas, no la versión. Sin conocer qué archivo instalará
    # uv, usar la más reciente para no dar por madura una subida posterior.
    dates = []
    for file in files:
        stamp = (
            _publication_time(file.get("upload_time_iso_8601"))
            if isinstance(file, dict)
            else None
        )
        if stamp is None:
            return None
        dates.append(stamp)
    return max(dates).isoformat()


def _safe_metadata_link(value):
    # No inferir enlaces ni publicar query, usuario, puerto, host interno o fragmentos.
    if not _matches(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9._~+/\-]{1,360}", value):
        return ""
    host = urlsplit(value).hostname
    return (
        value
        if host
        in {
            "github.com",
            "www.npmjs.com",
            "pypi.org",
            "gitlab.com",
            "community.chocolatey.org",
            "learn.microsoft.com",
        }
        else ""
    )


def _changelog_section(text, version):
    heading = re.compile(
        r"(?im)^ {0,3}#{1,4}\s+(?:(?:version|release)\s+)?\[?v?(?P<version>\d[\w.+!-]*)\]?(?=$|\s|\(|:).*$"
    )
    headings = list(heading.finditer(text))
    for index, match in enumerate(headings):
        if match["version"].casefold() == version.casefold():
            end = (
                headings[index + 1].start() if index + 1 < len(headings) else len(text)
            )
            return _release_notes(text[match.end() : end], 6)
    return ""


def _local_changelog(root, version):
    if root is None:
        return ""
    for name in ("CHANGELOG.md", "CHANGELOG.rst", "CHANGES.md", "HISTORY.md"):
        text = _bounded_local(root / name)
        if name.endswith(".rst"):
            text = re.sub(r"(?m)^(\[?v?\d[^\n]{0,90})\n[-=]{3,}$", r"## \1", text)
        if notes := _changelog_section(text, version):
            return notes
    return ""


def _local_package_index(manager):
    if manager == "npm":
        return _run(manager, "root", "--global", timeout=6)[0].strip()
    if manager == "pnpm":
        return _node_trees(manager, timeout=6)
    if manager == "bun":
        text = _run(manager, "pm", "ls", "--global", timeout=6)[0]
        found = re.search(r"(?m)^(.+) node_modules \(\d+ installed\)\s*$", text)
        return found[1] if found else ""
    return _run("uv", "tool", "dir", timeout=6)[0].strip()


def _local_package_root(manager, package, index):
    output = index(manager)
    if manager == "npm":
        suffix = package.split("/")
    elif manager == "pnpm":
        entries = list(_node_entries(output or [], package))
        output = entries[0].get("path", "") if len(entries) == 1 else ""
        suffix = []
    elif manager == "bun":
        suffix = ["node_modules", *package.split("/")]
    else:
        suffix = [package, "Lib", "site-packages", package.replace("-", "_")]
    return (
        Path(output).joinpath(*suffix)
        if isinstance(output, str) and re.match(r"^[A-Za-z]:[\\/]", output)
        else None
    )


def _gh_manifest_matches(repo, current):
    owner, name = repo.split("/", 1)
    xdg, local = os.environ.get("XDG_DATA_HOME"), os.environ.get("LOCALAPPDATA")
    root = (
        Path(xdg) / "gh"
        if xdg
        else Path(local) / "GitHub CLI"
        if local
        else Path.home() / ".local/share/gh"
    )
    text = _bounded_local(root / "extensions" / name / "manifest.yml")
    expected = {"owner": owner, "name": name, "host": "github.com", "tag": current}
    for key, value in expected.items():
        matches = re.findall(rf"(?m)^{key}:[ \t]*([^\n]+)$", text)
        if (
            len(matches) != 1
            or matches[0].strip().strip("\"'").casefold() != value.casefold()
        ):
            return False
    return True


def _scoop_manifest(item):
    bucket = item.get("bucket")
    executable = _exe("scoop")
    if not executable or not _matches(_SIMPLE, bucket):
        return {}
    root = Path(os.environ.get("SCOOP") or Path(executable).parent.parent)
    repo = root / "buckets" / bucket
    for directory in (repo / "bucket", repo):
        text = _bounded_local(directory / (item["package"] + ".json"))
        if text:
            data = _json(text, dict)
            if data.get("version") == item["latest"]:
                return data
    return {}


def _choco_release_link(item):
    base = os.environ.get("ChocolateyInstall")
    if not base or not re.match(r"^[A-Za-z]:[\\/]", base):
        return "", ""
    package = item["package"]
    text = _bounded_local(Path(base) / "lib" / package / (package + ".nuspec"))
    if not text or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", text, re.I):
        return "", ""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return "", ""
    meta = root.find("{*}metadata")
    if meta is None or meta.findtext("{*}id", "").casefold() != package.casefold():
        return "", ""
    raw = meta.findtext("{*}releaseNotes", "").strip()
    notes = (
        _release_notes(raw, 6) if meta.findtext("{*}version") == item["latest"] else ""
    )
    return notes, _safe_metadata_link(raw)


def _winget_details(item):
    package, latest = item["package"], item["latest"]
    text = _run(
        "winget",
        "show",
        "--id",
        package,
        "--exact",
        "--version",
        latest,
        "--source",
        "winget",
        "--disable-interactivity",
        timeout=10,
    )[0]
    notes = re.search(
        r"(?im)^[ \t]*(?:Release Notes|Notas de la versi[oó]n):[ \t]*([\s\S]*?)(?=\n\S[^:\n]*:|\Z)",
        text,
    )
    links = re.findall(
        r"(?im)^[ \t]*(?:Release Notes Url|Direcci[oó]n URL de notas de la versi[oó]n):[ \t]*(https://\S+)[ \t]*$",
        text,
    )
    url = (
        links[0]
        if len(links) == 1
        and _matches(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9._~+/%\-]{1,360}", links[0])
        else ""
    )
    ids = re.findall(
        r"(?m)^(?:Found|Encontrad[oa])[ \t]+[^\n]+\[([^\n\[\]]+)\][ \t]*$", text
    )
    versions = re.findall(r"(?im)^(?:Version|Versi[oó]n):[ \t]*(\S+)[ \t]*$", text)
    exact = [value.casefold() for value in ids] == [
        package.casefold()
    ] and versions == [latest]
    # ReleaseDate del manifiesto es de tipo date, sin hora ni huso documentados.
    return _release_notes(notes[1], 4) if notes else "", url, exact


def _optional_publication(lookup, *args):
    try:
        return lookup(*args)
    except (
        ManagerError,
        ValueError,
        OSError,
        http.client.HTTPException,
        RecursionError,
    ):
        return None


def _winget_publication(item, details):
    _, url, exact = details
    mapped = _PUBLIC_WINGET.get(item["package"].casefold())
    if mapped and exact:
        repo, prefix = mapped
        tag = prefix + item["latest"]
        if _matches_release_url(url, repo, tag):
            release = _optional_publication(_public_release, repo, tag)
            return release[2] if release else None
    return None


def _publication_for(item, winget_details=None):
    manager = item["id"].split(":")[1]
    package, latest = item["package"], item["latest"]
    if item.get("ambiguous"):
        return None
    if manager in _NODE_GROUP:
        # La fecha válida para npm/pnpm/bun es la del registro, no la de GitHub.
        return _optional_publication(_npm_publication, package, latest)
    if manager == "uv":
        return _optional_publication(_pypi_publication, package, latest)
    if manager == "winget" and item.get("repository") == "winget":
        if package.casefold() in _PUBLIC_WINGET:
            details = winget_details or _optional_publication(_winget_details, item)
            if details:
                return _winget_publication(item, details)
    return None


def _notes_for(item, index):
    if item.get("ambiguous"):
        return "", ""
    manager = item["id"].split(":")[1]
    package, latest = item["package"], item["latest"]
    if manager == "winget" and item.get("repository") == "winget":
        details = _winget_details(item)
        item["published_at"] = _publication_for(item, details)
        return details[:2]
    if manager == "scoop":
        manifest = _scoop_manifest(item)
        return "", _safe_metadata_link(manifest.get("changelog"))
    if manager == "choco":
        return _choco_release_link(item)
    if manager == "gh":
        if package.casefold() in _PUBLIC_GH and _gh_manifest_matches(
            package, item["current"]
        ):
            release = _optional_publication(_public_release, package.lower(), latest)
            if release:
                item["published_at"] = release[2]
                return release[:2]
    if manager in _NODE_GROUP or manager == "uv":
        item["published_at"] = _publication_for(item)
        mapped = (_PUBLIC_UV if manager == "uv" else _PUBLIC_JS).get(package)
        result = None
        if mapped and (manager != "uv" or "+" not in latest):
            repo, prefix = mapped
            result = _optional_publication(_public_release, repo, prefix + latest)
            if result and result[0]:
                return result[:2]
        local = _local_changelog(_local_package_root(manager, package, index), latest)
        return local, (result[1] if result else "")
    return "", ""


def _enrich(item, index=_local_package_index):
    notes, url = _notes_for(item, index)
    if url:
        item["url"] = url
    message = notes or (
        "Notas exactas no disponibles; consulta el enlace oficial."
        if url
        else "Notas oficiales no disponibles para esta versión."
    )
    item["notes"] = "\n\n".join(filter(None, (item["notes"], message)))


def _scan(enrich):
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_collect, _SCANNERS))
    items = _dedupe(row for rows, _ in results for row in rows)
    warnings = [warn for _, issues in results for warn in issues]
    if enrich:
        needed = {row["id"].split(":")[1] for row in items} & (_NODE_GROUP | {"uv"})

        def locate(manager):
            try:
                return _local_package_index(manager)
            except (ManagerError, OSError, ValueError):
                return [] if manager == "pnpm" else ""

        with ThreadPoolExecutor(max_workers=4) as pool:
            index = dict(zip(needed, pool.map(locate, needed)))

        def notes(item):
            try:
                _enrich(item, index.get)
            except Exception:
                # Las notas son opcionales: conservar la actualización ya detectada.
                item["notes"] = "\n\n".join(
                    filter(
                        None,
                        (
                            item["notes"],
                            "No se pudieron consultar las notas oficiales.",
                        ),
                    )
                )
                return f"{item['source']}: no se pudieron consultar todas las notas oficiales."
            return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            warnings.extend(issue for issue in pool.map(notes, items) if issue)
    return sorted(items, key=lambda row: (row["name"].casefold(), row["id"])), list(
        dict.fromkeys(warnings)
    )


def scan() -> tuple[list[dict], list[str]]:
    """Consulta los gestores disponibles de forma independiente; no instala paquetes."""
    return _scan(enrich=True)


def _node_trees(manager, *, timeout=None):
    output = _run(manager, "list", "--global", "--depth=0", "--json", timeout=timeout)[
        0
    ]
    trees = _json(output, (dict, list))
    return trees if isinstance(trees, list) else [trees]


def _node_entries(trees, package):
    for tree in trees:
        if isinstance(tree, dict) and isinstance(tree.get("dependencies"), dict):
            entry = tree["dependencies"].get(package)
            if (
                isinstance(entry, dict)
                and entry.get("name", entry.get("from", package)) == package
            ):
                if not entry.get("link") and not str(
                    entry.get("resolved", "")
                ).startswith(("file:", "git+")):
                    yield entry


def _pnpm_major():
    match = re.fullmatch(_SEMVER, _run("pnpm", "--version")[0].strip())
    if not match:
        raise ManagerError("no se pudo identificar la versión de pnpm")
    return int(match[1])


def _pnpm_group_is_single(package, trees):
    # pnpm 11+ reemplaza el grupo completo. Exigir un grupo dedicado antes de add.
    entries = list(_node_entries(trees, package))
    path = entries[0].get("path") if len(entries) == 1 else None
    if not isinstance(path, str) or not re.match(r"^[A-Za-z]:[\\/]", path):
        return False
    install = Path(path)
    for part in reversed(package.split("/")):
        if install.name.casefold() != part.casefold():
            return False
        install = install.parent
    if install.name.casefold() != "node_modules":
        return False
    try:
        with (install.parent / "package.json").open(encoding="utf-8-sig") as file:
            data = json.load(file)
    except (OSError, ValueError):
        return False
    return (
        isinstance(data, dict)
        and isinstance(data.get("dependencies"), dict)
        and set(data["dependencies"]) == {package}
        and not any(
            data.get(k)
            for k in ("optionalDependencies", "devDependencies", "peerDependencies")
        )
    )


def _installed_versions(manager, package, row):
    if manager == "winget":
        output = _run(
            manager,
            "list",
            "--id",
            package,
            "--exact",
            "--source",
            row["repository"],
            "--disable-interactivity",
        )[0]
        return [
            fields[2]
            for fields in _winget_rows(output)
            if fields[1].casefold() == package.casefold()
        ]
    if manager == "choco":
        version = _run(manager, "--version")[0].strip()
        major = re.match(r"^(\d+)\.", version)
        if not major:
            raise ManagerError("no se pudo identificar la versión de Chocolatey")
        old = ["--local-only"] if int(major[1]) < 2 else []
        output = _run(manager, "list", package, "--exact", "--limit-output", *old)[0]
        return [
            cells[1]
            for line in output.splitlines()
            if len(cells := line.split("|")) == 2
            and cells[0].casefold() == package.casefold()
        ]
    if manager == "scoop":
        return [
            entry.get("Version")
            for entry in _scoop_list()
            if isinstance(entry, dict)
            and entry.get("Name") == package
            and ("Global install" in str(entry.get("Info", "")))
            == (row["scope"] == "global")
        ]
    if manager in {"npm", "pnpm"}:
        return [
            entry.get("version")
            for entry in _node_entries(_node_trees(manager), package)
        ]
    if manager == "bun":
        output = _run(manager, "pm", "ls", "--global")[0]
        return re.findall(
            rf"(?m)^\s*(?:[├└]──|[+`]-{{2}})\s+{re.escape(package)}@(\S+)\s*$", output
        )
    if manager == "uv":
        output = _run(manager, "tool", "list")[0]
        return re.findall(rf"(?m)^{re.escape(package)} v(\S+)(?:[ \t].*)?$", output)
    return [
        version
        for _, repo, version in _gh_list()
        if repo.casefold() == package.casefold()
    ]


def _scoop_catalog_recent(timestamp):
    try:
        age = (
            datetime.now().astimezone() - datetime.fromisoformat(timestamp).astimezone()
        )
    except ValueError:
        return False
    return timedelta(0) <= age < timedelta(hours=2, minutes=55)


def update(item: dict) -> None:
    """Revalida la fila, actualiza un paquete y comprueba la versión instalada."""
    if not isinstance(item, dict) or item.get("actionable") is not True:
        raise ValueError("La actualización no está habilitada.")
    item_id = item.get("id")
    parts = item_id.split(":", 2) if isinstance(item_id, str) else []
    if len(parts) != 3 or parts[0] != "mgr" or parts[1] not in _SCANNERS:
        raise ValueError("Identificador de actualización no válido.")
    manager, package = parts[1], item.get("package")
    if manager in _UNPINNABLE:
        raise ValueError(
            "El gestor no permite fijar la versión; actualiza manualmente."
        )
    current, latest = item.get("current"), item.get("latest")
    if (
        not _valid(manager, package)
        or _excluded(package)
        or parts[2] != package.casefold()
        or not all(_valid_version(manager, v) for v in (current, latest))
        or current == latest
    ):
        raise ValueError("Paquete o versión de actualización no válidos.")
    fresh, warnings = _scan(enrich=False)
    protected_fields = (
        "id",
        "package",
        "current",
        "latest",
        "source",
        "scope",
        "bucket",
        "repository",
        "actionable",
    )
    row = next(
        (r for r in fresh if all(r.get(k) == item.get(k) for k in protected_fields)),
        None,
    )
    if not row:
        raise ManagerError(
            "la actualización cambió, está retenida o es ambigua; vuelve a buscar"
        )
    overlap = (
        _DESKTOP_GROUP
        if manager in _DESKTOP_GROUP
        else _NODE_GROUP
        if manager in _NODE_GROUP
        else set()
    )
    if any(
        warning.startswith(f"{_LABEL[other]}:")
        for warning in warnings
        for other in overlap
    ):
        raise ManagerError(
            "no se pudieron descartar otras instalaciones del paquete; vuelve a buscar"
        )
    if _installed_versions(manager, package, row) != [current]:
        raise ManagerError(
            "no se confirmó una única instalación en la versión mostrada"
        )
    # No usar --force, --all, aceptación global de términos ni cambios de registro.
    if manager == "winget":
        args = (
            "upgrade",
            "--id",
            package,
            "--exact",
            "--version",
            latest,
            "--source",
            row["repository"],
            "--disable-interactivity",
        )
    elif manager == "choco":
        args = (
            "upgrade",
            package,
            f"--version={latest}",
            "--fail-on-not-installed",
            "--fail-on-unfound",
            "--yes",
            "--no-progress",
        )
    elif manager in {"npm", "pnpm", "bun"}:
        if (
            manager == "pnpm"
            and _pnpm_major() >= 11
            and not _pnpm_group_is_single(package, _node_trees("pnpm"))
        ):
            raise ManagerError(
                "pnpm: no se confirmó que el grupo global tenga un solo paquete; actualízalo manualmente"
            )
        command = "install" if manager == "npm" else "add"
        args = (command, "--global", f"{package}@{latest}")
    elif manager == "uv":
        # El requisito posicional actúa como restricción de esta actualización,
        # sin convertir la restricción en un pin persistente del recibo.
        args = (
            "tool",
            "upgrade",
            f"{package}=={latest}",
            "--no-python-downloads",
        )
    # No confiar en fechas de la UI/caché ni enriquecer gestores ajenos al objetivo.
    row = {**row, "published_at": _publication_for(row)}
    require_mature(row)
    _run(manager, *args, mutate=True, ok=(0, 3010) if manager == "choco" else (0,))
    if _installed_versions(manager, package, row) != [latest]:
        raise ManagerError(
            "el comando terminó, pero no se confirmó la versión solicitada; revisa la instalación antes de reintentar"
        )
