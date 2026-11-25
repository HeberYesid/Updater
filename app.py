"""Parte Semanal: punto de entrada y coordinación del informe local."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from release_policy import hold_reason, require_mature


def timestamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def empty_report():
    return {"checked_at": "", "items": [], "warnings": []}


def available(row):
    if "update_available" in row:
        return row["update_available"] is True
    return bool(
        row.get("latest") and row.get("current") and row["current"] != row["latest"]
    )


def present(report):
    rows = []
    now = datetime.now(UTC)
    for raw in report["items"]:
        item = dict(raw)
        if available(item) and (reason := hold_reason(item, now=now)):
            item["age_hold"] = reason
            item["actionable"] = False
            item["notes"] = "\n\n".join(filter(None, (reason, item.get("notes"))))
        rows.append(item)
    return {**report, "items": rows}


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".parte-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def exclusive(folder):
    """El sistema libera el bloqueo incluso si un proceso termina inesperadamente."""
    import msvcrt

    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "actividad.lock").open("a+b") as f:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError(
                "Ya hay una revisión o instalación en curso. Inténtalo al terminar."
            ) from exc
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def excluded(item):
    terms = [str(item.get(k, "")).strip().casefold() for k in ("id", "package", "name")]
    if any("copilot" in term for term in terms):
        return True
    # También si los toolchains están instalados mediante un gestor de Windows.
    return any(
        term
        in {
            "go",
            "golang",
            "go.go",
            "golang.go",
            "rust",
            "rustup",
            "rustlang.rustup",
            "rustlang.rust.gnu",
            "rustlang.rust.msvc",
            "rust-analyzer",
            "gopls",
            "cargo",
        }
        for term in terms
    )


class Controller:
    def __init__(self, folder=None):
        self.folder = (
            Path(folder)
            if folder
            else Path(os.environ["LOCALAPPDATA"]) / "ParteSemanal"
        )
        self.report = self.folder / "informe.json"

    def load(self):
        return present(self._raw_report())

    def _raw_report(self):
        try:
            value = json.loads(self.report.read_text(encoding="utf-8"))
            if not (
                isinstance(value, dict)
                and isinstance(value.get("items"), list)
                and isinstance(value.get("warnings"), list)
                and isinstance(value.get("checked_at"), str)
                and all(
                    isinstance(row, dict) and isinstance(row.get("id"), str)
                    for row in value["items"]
                )
            ):
                raise ValueError
            value["items"] = [row for row in value["items"] if not excluded(row)]
            return value
        except FileNotFoundError:
            return empty_report()
        except (OSError, ValueError):
            return {
                **empty_report(),
                "warnings": [
                    "No se pudo leer el último informe. Vuelve a buscar actualizaciones."
                ],
            }

    def scan(self):
        import extras
        import managers

        with exclusive(self.folder):
            rows, warnings = [], []
            for label, check in (
                ("Gestores de paquetes", managers.scan),
                ("MCP, skills y portables", lambda: extras.scan(rows, self.folder)),
            ):
                try:
                    updates, issues = check()
                    rows.extend(r for r in updates if not excluded(r))
                    warnings.extend(issues)
                except Exception as exc:
                    warnings.append(
                        f"{label}: comprobación incompleta ({type(exc).__name__})."
                    )
            distinct = {row["id"]: row for row in rows}
            result = {
                "checked_at": timestamp(),
                "items": sorted(distinct.values(), key=lambda r: r["name"].casefold()),
                "warnings": list(dict.fromkeys(warnings)),
            }
            write_json(self.report, result)
            return present(result)

    def update(self, item):
        import extras
        import managers

        with exclusive(self.folder):
            report = self._raw_report()
            match = next(
                (r for r in report["items"] if r.get("id") == item.get("id")), None
            )
            if match:
                require_mature(match)
            if (
                match != item
                or not match
                or not available(match)
                or match.get("actionable") is not True
            ):
                raise ValueError(
                    "Este elemento ya no está disponible para instalar. Actualiza el informe."
                )
            if match["id"].startswith("mgr:"):
                managers.update(match)
            elif match["id"].startswith("ext:"):
                extras.update(match, self.folder)
            else:
                raise ValueError("Origen no compatible.")
            report["items"].remove(match)
            write_json(self.report, report)

    def scheduled(self):
        import windows_tasks

        return windows_tasks.scheduled()

    def theme(self):
        try:
            value = json.loads((self.folder / "tema.json").read_text(encoding="utf-8"))
            return value if value in ("light", "dark", "system") else "system"
        except (OSError, ValueError):
            return "system"

    def set_theme(self, value):
        if value not in ("system", "light", "dark"):
            raise ValueError("Tema no reconocido.")
        write_json(self.folder / "tema.json", value)

    def schedule(self, enabled):
        import windows_tasks

        windows_tasks.schedule(enabled)

    def edit_portables(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / "portables.json"
        try:
            with path.open("x", encoding="utf-8") as f:
                f.write("[]\n")
        except FileExistsError:
            pass
        subprocess.Popen(
            [
                str(Path(os.environ["SystemRoot"]) / "System32" / "notepad.exe"),
                str(path),
            ]
        )

    def weekly(self):
        import windows_tasks

        report = self.scan()
        count = sum(
            available(item) and not item.get("age_hold") for item in report["items"]
        )
        if count:
            windows_tasks.notify(count)


class Demo:
    """Fuente efímera: permite recorrer toda la interfaz sin usar los gestores."""

    def __init__(self):
        self.value = {
            "checked_at": timestamp(),
            "warnings": [],
            "items": [
                dict(
                    id="demo:1",
                    name="Grabador de campo",
                    package="grabador",
                    current="2.4.1",
                    latest="2.5.0",
                    source="WinGet",
                    notes="Recupera las grabaciones interrumpidas si el equipo entra en suspensión. Añade un indicador de nivel al exportar audio.",
                    url="",
                    actionable=True,
                ),
                dict(
                    id="demo:2",
                    name="Índice local",
                    package="indice-local",
                    current="1.8.2",
                    latest="1.8.3",
                    source="npm",
                    notes="Corrige la búsqueda en carpetas con tildes y conserva el orden de los resultados al reabrir un índice.",
                    url="",
                    actionable=True,
                    used_by=["MCP de ejemplo"],
                ),
            ],
        }
        self.enabled = False
        self._theme = "system"
        for row in self.value["items"]:
            row["published_at"] = (datetime.now(UTC) - timedelta(days=3)).isoformat()

    def theme(self):
        return self._theme

    def set_theme(self, value):
        self._theme = value

    def load(self):
        from copy import deepcopy

        return deepcopy(self.value)

    def scan(self):
        self.value["checked_at"] = timestamp()
        return self.load()

    def update(self, item):
        self.value["items"].remove(item)

    def scheduled(self):
        return self.enabled

    def schedule(self, enabled):
        self.enabled = enabled

    def edit_portables(self):
        raise ValueError("En la demostración no se editan archivos.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--weekly",
        action="store_true",
        help="Comprobar y notificar sin abrir el informe",
    )
    group.add_argument(
        "--demo",
        action="store_true",
        help="Abrir un informe de ejemplo sin modificar el equipo",
    )
    args = parser.parse_args()
    ctl = Demo() if args.demo else Controller()
    if args.weekly:
        try:
            ctl.weekly()
        except Exception as exc:
            # pythonw no dispone de consola; conservar un diagnóstico mínimo sin datos del inventario.
            write_json(
                ctl.folder / "ultimo-error.json",
                {"fecha": timestamp(), "error": type(exc).__name__},
            )
            return 1
    else:
        from ui import run_ui

        run_ui(ctl)
    return 0


if __name__ == "__main__":
    sys.exit(main())
