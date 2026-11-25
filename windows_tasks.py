"""Integración local con el Programador de tareas y las notificaciones de Windows.

Activar la revisión registra una tarea del usuario (lunes, 10:00 local), un
acceso directo en Inicio y un protocolo en HKCU. El protocolo ignora la URI
recibida y abre app.py sin argumentos: muestra el informe guardado.
Desactivar retira los tres registros; no borra el informe ni detiene una
revisión que ya está en curso. Un aviso antiguo puede quedar en el centro de
notificaciones, pero su enlace deja de funcionar al retirar el protocolo.

Requiere Windows 10/11, una sesión interactiva, Windows PowerShell 5.1 y
pythonw.exe junto al intérprete actual. No instala paquetes ni servicios.
"""

from __future__ import annotations

from base64 import b64encode
from contextlib import ExitStack
import ctypes as ct
from ctypes import wintypes as wt
from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
import uuid
from xml.etree import ElementTree as ET


class ScheduleError(RuntimeError):
    """No se pudo consultar o cambiar la revisión programada."""


class NotificationUnavailable(RuntimeError):
    """Windows no pudo aceptar o activar una notificación nativa."""


_APP_ID = "ParteSemanal.Informe.9E28960B"
_STUB_CLSID = "{9E28960B-290A-4B60-BDD4-B4ACAD970AD5}"
_PROTOCOL = "parte-semanal-informe-9e28960b"
_URI = f"{_PROTOCOL}:informe"
_PROTOCOL_KEY = rf"Software\Classes\{_PROTOCOL}"
_COMMAND_KEY = r"shell\open\command"
_LINK_NAME = "Parte Semanal (aviso semanal 9E28960B).lnk"
_TASK_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"


class _WindowsError(RuntimeError):
    pass


def _require_windows():
    if sys.platform != "win32":
        raise _WindowsError("Esta operación requiere Windows.")


def _app_paths():
    pythonw = Path(sys.executable).resolve().with_name("pythonw.exe")
    app = Path(__file__).resolve().with_name("app.py")
    if not pythonw.is_file() or not app.is_file():
        raise _WindowsError("No se encontró pythonw.exe o app.py en la ruta esperada.")
    # El Programador puede expandir variables en Command, Arguments y WorkingDirectory.
    if any("%" in str(path) for path in (pythonw, app)):
        raise _WindowsError("La ruta de Python o de Parte Semanal contiene '%'.")
    return pythonw, app


def _next_monday(now: datetime) -> datetime:
    first = (now + timedelta(days=-now.weekday() % 7)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )
    return first if first > now else first + timedelta(days=7)


def _task_xml(pythonw: Path, app: Path, now: datetime) -> str:
    task = ET.Element("Task", xmlns=_TASK_NS, version="1.2")
    registration = ET.SubElement(task, "RegistrationInfo")
    ET.SubElement(registration, "Description").text = "Revisar Parte Semanal."
    trigger = ET.SubElement(ET.SubElement(task, "Triggers"), "CalendarTrigger")
    ET.SubElement(trigger, "StartBoundary").text = _next_monday(now).isoformat()
    week = ET.SubElement(trigger, "ScheduleByWeek")
    ET.SubElement(week, "WeeksInterval").text = "1"
    ET.SubElement(ET.SubElement(week, "DaysOfWeek"), "Monday")
    principal = ET.SubElement(ET.SubElement(task, "Principals"), "Principal", id="User")
    # RegisterTask recibe el SID del usuario mediante la API COM.
    ET.SubElement(principal, "LogonType").text = "InteractiveToken"
    ET.SubElement(principal, "RunLevel").text = "LeastPrivilege"
    settings = ET.SubElement(task, "Settings")
    for key, value in (
        ("MultipleInstancesPolicy", "IgnoreNew"),
        ("DisallowStartIfOnBatteries", "false"),
        ("StopIfGoingOnBatteries", "false"),
        ("StartWhenAvailable", "true"),
        ("ExecutionTimeLimit", "PT1H"),
        ("WakeToRun", "false"),
    ):
        ET.SubElement(settings, key).text = value
    action = ET.SubElement(ET.SubElement(task, "Actions", Context="User"), "Exec")
    ET.SubElement(action, "Command").text = str(pythonw)
    ET.SubElement(action, "Arguments").text = f'"{app}" --weekly'
    ET.SubElement(action, "WorkingDirectory").text = str(app.parent)
    return ET.tostring(task, encoding="unicode")


# Los datos viajan por stdin como JSON/Base64. No se interpolan en PowerShell.
_PS_PREAMBLE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$json = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::ReadLine()))
$data = ConvertFrom-Json -InputObject $json
"""

_PS_TASK = r"""
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$name = 'ParteSemanal-9E28960B-' + $sid
$service = New-Object -ComObject 'Schedule.Service'
$service.Connect()
$folder = $service.GetFolder('\')

function Is-TaskMissing($failure) {
    for ($e = $failure.Exception; $null -ne $e; $e = $e.InnerException) {
        if ($e.HResult -eq -2147024894) { return $true } # 0x80070002
    }
    return $false
}

switch ($data.operation) {
    'query' {
        try { $task = $folder.GetTask($name) }
        catch { if (Is-TaskMissing $_) { 'disabled'; break }; throw }
        if ($task.Enabled) { 'enabled' } else { 'disabled' }
    }
    'create' {
        [xml]$definition = $data.xml
        $principal = $definition.DocumentElement['Principals']['Principal']
        $userId = $definition.CreateElement('UserId', $principal.NamespaceURI)
        $userId.InnerText = $sid
        $null = $principal.PrependChild($userId)
        $task = $folder.RegisterTask($name, $definition.OuterXml, 6, $sid, $null, 3, $null)
        if (-not $task.Enabled) { throw 'Windows no habilitó la tarea.' }
    }
    'delete' {
        try { $folder.DeleteTask($name, 0) }
        catch { if (-not (Is-TaskMissing $_)) { throw } }
    }
    default { throw 'Operación desconocida.' }
}
"""

_PS_TOAST = r"""
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime]
$null = [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType=WindowsRuntime]
$null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime]
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($data.appId)
if ([int]$notifier.Setting -ne 0) {
    throw ('Windows bloquea estas notificaciones: ' + $notifier.Setting)
}
$xml = [Windows.Data.Xml.Dom.XmlDocument]::new()
$xml.LoadXml($data.xml)
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$notifier.Show($toast)
"""


def _powershell_path() -> Path:
    # No buscar ejecutables en el PATH ni en el directorio de trabajo.
    _require_windows()
    buffer = ct.create_unicode_buffer(32768)
    get_directory = ct.WinDLL("kernel32").GetSystemDirectoryW
    get_directory.argtypes = [wt.LPWSTR, wt.UINT]
    get_directory.restype = wt.UINT
    length = get_directory(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise _WindowsError("No se encontró el directorio del sistema de Windows.")
    return Path(buffer.value) / "WindowsPowerShell" / "v1.0" / "powershell.exe"


def _powershell(script, payload):
    command = b64encode((_PS_PREAMBLE + script).encode("utf-16-le")).decode("ascii")
    data = b64encode(json.dumps(payload).encode("utf-8")) + b"\n"
    try:
        result = subprocess.run(
            [
                str(_powershell_path()),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-EncodedCommand",
                command,
            ],
            input=data,
            capture_output=True,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise _WindowsError("Windows PowerShell no respondió en 30 segundos.") from exc
    except OSError as exc:
        raise _WindowsError("No se pudo ejecutar Windows PowerShell 5.1.") from exc
    if result.returncode:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        # PowerShell usa CLIXML en stderr con -EncodedCommand. Quitar el envoltorio.
        if message.startswith("#< CLIXML"):
            try:
                errors = ET.fromstring(message.partition("\n")[2].strip())
                message = " ".join(
                    node.text.strip().replace("_x000D__x000A_", " ")
                    for node in errors.iter()
                    if node.get("S") == "Error" and node.text
                )
            except ET.ParseError:
                message = ""
        raise _WindowsError(
            message[:500] or f"Windows devolvió el código {result.returncode}."
        )
    return result.stdout.decode("utf-8-sig", errors="replace").strip()


def _task(operation, **data):
    return _powershell(_PS_TASK, {"operation": operation, **data})


def scheduled() -> bool:
    """Devuelve False si no hay tarea habilitada; no oculta fallos de consulta."""
    try:
        state = _task("query")
        if state in ("enabled", "disabled"):
            return state == "enabled"
        raise _WindowsError("El Programador devolvió un estado inesperado.")
    except (OSError, _WindowsError) as exc:
        raise ScheduleError(f"No se pudo consultar la revisión semanal: {exc}") from exc


def _protocol_command(pythonw: Path, app: Path) -> str:
    # Sin %1: una URI externa nunca aporta rutas, opciones ni código al proceso.
    return f'"{pythonw}" -I "{app.with_name("windows_tasks.py")}"'


def _open_report():
    # Aunque la Shell agregara la URI al comando, no se usa sys.argv.
    pythonw, app = _app_paths()
    subprocess.Popen([str(pythonw), str(app)], cwd=app.parent, shell=False)


def _get_protocol():
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PROTOCOL_KEY) as root:
            winreg.QueryValueEx(root, "URL Protocol")
            with winreg.OpenKey(root, _COMMAND_KEY) as command:
                value, kind = winreg.QueryValueEx(command, "")
                return value if kind == winreg.REG_SZ else None
    except FileNotFoundError:
        return None


def _put_protocol(command):
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _PROTOCOL_KEY) as root:
        winreg.SetValueEx(root, "", 0, winreg.REG_SZ, "URL:Informe de Parte Semanal")
        with winreg.CreateKey(root, _COMMAND_KEY) as handler:
            winreg.SetValueEx(handler, "", 0, winreg.REG_SZ, command)
        winreg.SetValueEx(root, "URL Protocol", 0, winreg.REG_SZ, "")


def _remove_protocol():
    import winreg

    for suffix in (r"\shell\open\command", r"\shell\open", r"\shell", ""):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, _PROTOCOL_KEY + suffix)
        except FileNotFoundError:
            pass


class _Guid(ct.Structure):
    _fields_ = [("raw", ct.c_ubyte * 16)]

    @classmethod
    def parse(cls, value):
        return cls.from_buffer_copy(uuid.UUID(value).bytes_le)


class _PropertyKey(ct.Structure):
    _fields_ = [("fmtid", _Guid), ("pid", wt.DWORD)]


class _PropVariant(ct.Structure):
    # Dos punteros reservan el tamaño de la unión PROPVARIANT en x86 y x64.
    _fields_ = [("vt", wt.WORD), ("reserved", wt.WORD * 3), ("value", ct.c_void_p * 2)]


def _check_hresult(hr):
    if hr < 0:
        raise _WindowsError(f"Windows devolvió HRESULT 0x{hr & 0xFFFFFFFF:08X}.")


def _shortcut_path() -> Path:
    _require_windows()
    shell32 = ct.WinDLL("shell32")
    get_path = shell32.SHGetKnownFolderPath
    get_path.argtypes = [
        ct.POINTER(_Guid),
        wt.DWORD,
        wt.HANDLE,
        ct.POINTER(ct.c_wchar_p),
    ]
    get_path.restype = ct.c_long
    programs = _Guid.parse("A77F5D77-2E2B-44C3-A6A2-ABA601054A51")
    path = ct.c_wchar_p()
    try:
        _check_hresult(get_path(ct.byref(programs), 0, None, ct.byref(path)))
        if not path.value:
            raise _WindowsError(
                "No se encontró la carpeta de programas del menú Inicio."
            )
        return Path(path.value) / _LINK_NAME
    finally:
        free = ct.WinDLL("ole32").CoTaskMemFree
        free.argtypes = [ct.c_void_p]
        free.restype = None
        free(path)


def _com_call(obj, slot, restype, argtypes, *args):
    vtable = ct.cast(obj, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
    function = ct.WINFUNCTYPE(restype, ct.c_void_p, *argtypes)(vtable[slot])
    return function(obj, *args)


def _com_interface(stack, obj, iid):
    interface = ct.c_void_p()
    _check_hresult(
        _com_call(
            obj,
            0,
            ct.c_long,
            (ct.c_void_p, ct.c_void_p),
            ct.byref(_Guid.parse(iid)),
            ct.byref(interface),
        )
    )
    stack.callback(_com_call, interface, 2, wt.ULONG, ())  # IUnknown.Release
    return interface


def _write_shortcut(path, pythonw, app):
    """IShellLinkW + IPropertyStore + IPersistFile; sin servidor COM propio."""
    ole = ct.WinDLL("ole32")
    ole.CoInitializeEx.argtypes = [ct.c_void_p, wt.DWORD]
    ole.CoInitializeEx.restype = ct.c_long
    ole.CoUninitialize.restype = None
    ole.CoCreateInstance.argtypes = [
        ct.c_void_p,
        ct.c_void_p,
        wt.DWORD,
        ct.c_void_p,
        ct.c_void_p,
    ]
    ole.CoCreateInstance.restype = ct.c_long
    with ExitStack() as stack:
        hr = ole.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
        if hr != -2147417850:  # RPC_E_CHANGED_MODE: el hilo ya tiene otro apartamento.
            _check_hresult(hr)
            stack.callback(ole.CoUninitialize)
        link = ct.c_void_p()
        clsid = _Guid.parse("00021401-0000-0000-C000-000000000046")
        iid_shell_link_w = _Guid.parse("000214F9-0000-0000-C000-000000000046")
        _check_hresult(
            ole.CoCreateInstance(
                ct.byref(clsid), None, 1, ct.byref(iid_shell_link_w), ct.byref(link)
            )
        )
        stack.callback(_com_call, link, 2, wt.ULONG, ())
        for slot, value in ((20, str(pythonw)), (11, f'"{app}"'), (9, str(app.parent))):
            _check_hresult(_com_call(link, slot, ct.c_long, (ct.c_wchar_p,), value))

        properties = _com_interface(stack, link, "886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")
        fmt = _Guid.parse("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3")
        # PKEY_AppUserModel_ID (5) y PKEY_AppUserModel_ToastActivatorCLSID (26).
        for pid, variant_type, value in (
            (5, 31, ct.create_unicode_buffer(_APP_ID)),  # VT_LPWSTR
            (26, 72, _Guid.parse(_STUB_CLSID)),  # VT_CLSID
        ):
            key = _PropertyKey(fmt, pid)
            variant = _PropVariant(vt=variant_type)
            variant.value[0] = ct.addressof(value)
            _check_hresult(
                _com_call(
                    properties,
                    6,
                    ct.c_long,
                    (ct.c_void_p, ct.c_void_p),
                    ct.byref(key),
                    ct.byref(variant),
                )
            )
        _check_hresult(_com_call(properties, 7, ct.c_long, ()))  # Commit

        persist = _com_interface(stack, link, "0000010B-0000-0000-C000-000000000046")
        _check_hresult(
            _com_call(persist, 6, ct.c_long, (ct.c_wchar_p, wt.BOOL), str(path), True)
        )


def _remove_registration():
    # Intentar ambos aunque falle el primero; no confundir permisos con ausencia.
    try:
        _remove_protocol()
    finally:
        _shortcut_path().unlink(missing_ok=True)


def _enable():
    pythonw, app = _app_paths()
    path = _shortcut_path()
    command = _protocol_command(pythonw, app)
    previous = _get_protocol()
    if previous is not None and previous != command:
        raise _WindowsError("Desactiva la revisión antes de activarla desde otra ruta.")
    had_shortcut = path.exists()
    try:
        if previous is None:
            _put_protocol(command)
        if not had_shortcut:
            _write_shortcut(path, pythonw, app)
        _task("create", xml=_task_xml(pythonw, app, datetime.now()))
    except (OSError, _WindowsError) as exc:
        try:
            if previous is None:
                _remove_protocol()
        except OSError as rollback:
            exc.add_note(f"No se pudo retirar el protocolo: {rollback}")
        try:
            if not had_shortcut:
                path.unlink(missing_ok=True)
        except OSError as rollback:
            exc.add_note(f"No se pudo retirar el acceso directo: {rollback}")
        raise


def schedule(enabled: bool) -> None:
    """Registra o retira la tarea y el mecanismo de clic del aviso."""
    if type(enabled) is not bool:
        raise TypeError("enabled debe ser bool.")
    try:
        _require_windows()
        if enabled:
            _enable()
        else:
            _task("delete")
            _remove_registration()
    except (OSError, _WindowsError) as exc:
        action = "activar" if enabled else "desactivar"
        error = ScheduleError(f"No se pudo {action} la revisión semanal: {exc}")
        for note in getattr(exc, "__notes__", ()):
            error.add_note(note)
        raise error from exc


def _toast_xml(count: int) -> str:
    toast = ET.Element("toast", activationType="protocol", launch=_URI)
    binding = ET.SubElement(
        ET.SubElement(toast, "visual"), "binding", template="ToastGeneric"
    )
    ET.SubElement(binding, "text").text = "Parte Semanal"
    detail = (
        "1 actualización disponible"
        if count == 1
        else f"{count} actualizaciones disponibles"
    )
    ET.SubElement(
        binding, "text"
    ).text = f"{detail}. Abre el informe para ver los detalles."
    ET.SubElement(
        ET.SubElement(toast, "actions"),
        "action",
        content="Abrir informe",
        arguments=_URI,
        activationType="protocol",
    )
    return ET.tostring(toast, encoding="unicode")


def notify(count: int) -> None:
    """Solicita un aviso nativo; Windows controla su presentación final."""
    if type(count) is not int or count < 0:
        raise ValueError("count debe ser un entero no negativo.")
    if count == 0:
        return
    try:
        _require_windows()
        command = _protocol_command(*_app_paths())
        if _get_protocol() != command or not _shortcut_path().is_file():
            raise _WindowsError("Activa la revisión semanal para registrar los avisos.")
        _powershell(_PS_TOAST, {"appId": _APP_ID, "xml": _toast_xml(count)})
    except (OSError, _WindowsError) as exc:
        raise NotificationUnavailable(
            f"No se pudo notificar el informe: {exc}"
        ) from exc


if __name__ == "__main__":
    _open_report()
