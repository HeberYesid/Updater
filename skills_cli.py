"""Consulta informativa de skills.sh con el CLI ya instalado, sin descargarlo."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess


def command():
    node = shutil.which("node.exe")
    if not node:
        return None
    roots = [Path(node).parent / "node_modules/skills"]
    if appdata := os.getenv("APPDATA"):
        roots.append(Path(appdata) / "npm/node_modules/skills")
    cache = os.getenv("npm_config_cache") or (
        str(Path(os.environ["LOCALAPPDATA"]) / "npm-cache")
        if os.getenv("LOCALAPPDATA")
        else None
    )
    if cache:
        roots.extend(sorted((Path(cache) / "_npx").glob("*/node_modules/skills")))
    for root in roots:
        try:
            manifest = json.loads((root / "package.json").read_text(encoding="utf-8"))
            repo = manifest.get("repository")
            if isinstance(repo, dict):
                repo = repo.get("url")
            if manifest.get("name") != "skills" or repo not in (
                "vercel-labs/skills",
                "https://github.com/vercel-labs/skills",
                "git+https://github.com/vercel-labs/skills.git",
                "https://github.com/vercel-labs/skills.git",
            ):
                continue
            binpath = root / "bin/cli.mjs"
            if binpath.is_file():
                return [node, str(binpath)]
        except (ValueError, OSError, AttributeError):
            continue
    return None


def check(rows, cwd, warnings):
    cmd = command()
    if not cmd:
        warnings.append(
            "Skills: CLI de skills.sh no encontrado; se usó la revisión local."
        )
        return
    for scope, flag in [("global", "-g"), ("proyecto", "-p")]:
        if flag == "-p" and not (cwd / "skills-lock.json").is_file():
            continue
        try:
            result = subprocess.run(
                [*cmd, "check", flag],
                cwd=cwd,
                env={
                    **os.environ,
                    "NO_COLOR": "1",
                    "CI": "1",
                    "DISABLE_TELEMETRY": "1",
                    "GIT_TERMINAL_PROMPT": "0",
                    "GH_PROMPT_DISABLED": "1",
                },
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=90,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            warnings.append(f"Skills CLI ({scope}): no se pudo completar la consulta.")
            continue
        text = re.sub(
            r"\x1b\[[0-?]*[ -/]*[@-~]", "", result.stdout.decode("utf-8", "replace")
        )
        matches = re.findall(
            r"(?m)^\s*(?:↑|✎) ([\w.-]{1,80}) (has an update|has local changes)\s*$",
            text,
        )
        if (
            result.returncode not in (0, 1)
            or (result.returncode == 1 and not matches)
            or re.search(r"Failed to (?:check|update)", text, re.I)
        ):
            warnings.append(
                f"Skills CLI ({scope}): una o más fuentes no se pudieron comprobar."
            )
        for name, status in matches:
            if "copilot" in name.casefold():
                continue
            if status == "has local changes":
                warnings.append(f"Skills CLI ({scope}): {name} tiene cambios locales.")
                continue
            key = f"ext:skill-lock:{scope}:{name.lower()}"
            row = next((r for r in rows if r["id"] == key), None)
            if row and row.get("update_available") is True:
                continue
            if row is None:
                row = dict(
                    id=key,
                    name=name,
                    package=name,
                    source="Skills CLI",
                    current="",
                    url="",
                )
                rows.append(row)
            row.update(
                update_available=True,
                actionable=False,
                latest="Cambio detectado por skills.sh",
                published_at=None,
                notes="skills check detectó una actualización. El CLI no indicó la revisión exacta ni su fecha de publicación.",
            )
