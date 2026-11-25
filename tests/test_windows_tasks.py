from base64 import b64decode
from datetime import datetime
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import MagicMock, call, patch
from xml.etree import ElementTree as ET

import windows_tasks as tasks


PYTHONW = Path(r"C:\Python local\pythonw.exe")
APP = Path(r"C:\Trabajo & diseño\Parte Semanal\app.py")


class TaskContract(unittest.TestCase):
    def test_query_uses_scheduler_and_distinguishes_failure_from_absence(self):
        for state, enabled in (("enabled", True), ("disabled", False)):
            with (
                self.subTest(state=state),
                patch.object(tasks, "_task", return_value=state) as task,
            ):
                self.assertIs(tasks.scheduled(), enabled)
                task.assert_called_once_with("query")
        for reply in ("", "inesperado", tasks._WindowsError("Acceso denegado")):
            with (
                self.subTest(reply=reply),
                patch.object(tasks, "_task", side_effect=[reply]),
            ):
                with self.assertRaises(tasks.ScheduleError):
                    tasks.scheduled()

    def test_weekly_xml_uses_local_time_interactive_token_and_absolute_action(self):
        root = ET.fromstring(tasks._task_xml(PYTHONW, APP, datetime(2026, 11, 23, 11)))
        ns = {"": tasks._TASK_NS}
        trigger = root.find("Triggers/CalendarTrigger", ns)
        self.assertEqual(
            trigger.findtext("StartBoundary", namespaces=ns), "2026-11-30T10:00:00"
        )
        self.assertEqual(
            trigger.findtext("ScheduleByWeek/WeeksInterval", namespaces=ns), "1"
        )
        self.assertIsNotNone(trigger.find("ScheduleByWeek/DaysOfWeek/Monday", ns))
        self.assertIsNone(trigger.find("EndBoundary", ns))
        self.assertEqual(
            root.findtext("Principals/Principal/LogonType", namespaces=ns),
            "InteractiveToken",
        )
        self.assertEqual(
            root.findtext("Principals/Principal/RunLevel", namespaces=ns),
            "LeastPrivilege",
        )
        self.assertEqual(
            root.findtext("Settings/StartWhenAvailable", namespaces=ns), "true"
        )
        self.assertEqual(root.findtext("Settings/WakeToRun", namespaces=ns), "false")
        self.assertEqual(
            root.findtext("Settings/MultipleInstancesPolicy", namespaces=ns),
            "IgnoreNew",
        )
        self.assertEqual(
            root.findtext("Actions/Exec/Command", namespaces=ns), str(PYTHONW)
        )
        self.assertEqual(
            root.findtext("Actions/Exec/Arguments", namespaces=ns), f'"{APP}" --weekly'
        )
        self.assertEqual(
            root.findtext("Actions/Exec/WorkingDirectory", namespaces=ns),
            str(APP.parent),
        )

    def test_monday_before_ten_uses_today(self):
        self.assertEqual(
            tasks._next_monday(datetime(2026, 11, 23, 9)), datetime(2026, 11, 23, 10)
        )

    def test_enable_only_registers_user_artifacts_then_creates_task(self):
        ops = MagicMock()
        link = MagicMock()
        link.exists.return_value = False
        with (
            patch.object(tasks, "_require_windows"),
            patch.object(tasks, "_app_paths", return_value=(PYTHONW, APP)),
            patch.object(tasks, "_shortcut_path", return_value=link),
            patch.object(tasks, "_get_protocol", return_value=None),
            patch.object(tasks, "_put_protocol", ops.protocol),
            patch.object(tasks, "_write_shortcut", ops.link),
            patch.object(tasks, "_task", ops.task),
        ):
            self.assertIsNone(tasks.schedule(True))
        self.assertEqual([c[0] for c in ops.mock_calls], ["protocol", "link", "task"])
        self.assertEqual(ops.link.call_args, call(link, PYTHONW, APP))
        (operation,) = ops.task.call_args.args
        self.assertEqual(operation, "create")
        self.assertIn("--weekly", ops.task.call_args.kwargs["xml"])
        self.assertNotIn("%1", ops.protocol.call_args.args[0])

    def test_enable_rolls_back_only_new_registrations_on_failure(self):
        for already_registered in (False, True):
            with self.subTest(already_registered=already_registered):
                link = MagicMock()
                link.exists.return_value = already_registered
                failure = tasks._WindowsError("programador no disponible")
                previous = (
                    tasks._protocol_command(PYTHONW, APP)
                    if already_registered
                    else None
                )
                with (
                    patch.object(tasks, "_require_windows"),
                    patch.object(tasks, "_app_paths", return_value=(PYTHONW, APP)),
                    patch.object(tasks, "_shortcut_path", return_value=link),
                    patch.object(tasks, "_get_protocol", return_value=previous),
                    patch.object(tasks, "_put_protocol") as install,
                    patch.object(tasks, "_write_shortcut") as write,
                    patch.object(tasks, "_remove_protocol") as remove,
                    patch.object(tasks, "_task", side_effect=failure),
                ):
                    with self.assertRaisesRegex(
                        tasks.ScheduleError, "programador no disponible"
                    ):
                        tasks.schedule(True)
                self.assertEqual(install.call_count, int(not already_registered))
                self.assertEqual(write.call_count, int(not already_registered))
                self.assertEqual(remove.call_count, int(not already_registered))
                self.assertEqual(link.unlink.call_count, int(not already_registered))

    def test_disable_deletes_task_then_removes_registrations_without_app_paths(self):
        ops = MagicMock()
        link = MagicMock()
        ops.attach_mock(link, "link")
        with (
            patch.object(tasks, "_require_windows"),
            patch.object(tasks, "_app_paths") as paths,
            patch.object(tasks, "_task", ops.task),
            patch.object(tasks, "_remove_protocol", ops.protocol),
            patch.object(tasks, "_shortcut_path", return_value=link),
        ):
            self.assertIsNone(tasks.schedule(False))
        paths.assert_not_called()
        self.assertEqual(
            ops.mock_calls,
            [call.task("delete"), call.protocol(), call.link.unlink(missing_ok=True)],
        )


class NotificationContract(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(tasks, "_require_windows"))
        self.enterContext(
            patch.object(tasks, "_app_paths", return_value=(PYTHONW, APP))
        )
        self.protocol = self.enterContext(
            patch.object(
                tasks,
                "_get_protocol",
                return_value=tasks._protocol_command(PYTHONW, APP),
            )
        )
        self.link = self.enterContext(
            patch.object(tasks, "_shortcut_path")
        ).return_value
        self.link.is_file.return_value = True
        self.send = self.enterContext(patch.object(tasks, "_powershell"))

    def test_both_body_and_button_open_report_with_fixed_uri(self):
        for count, label in (
            (1, "1 actualización disponible"),
            (7, "7 actualizaciones disponibles"),
        ):
            with self.subTest(count=count):
                self.assertIsNone(tasks.notify(count))
                script, payload = self.send.call_args.args
                self.assertIn("$notifier.Setting", script)
                self.assertIn("$notifier.Show($toast)", script)
                self.assertEqual(payload["appId"], tasks._APP_ID)
                xml = ET.fromstring(payload["xml"])
                self.assertEqual(xml.get("activationType"), "protocol")
                self.assertEqual(xml.get("launch"), tasks._URI)
                self.assertIn(label, xml.findall("visual/binding/text")[1].text)
                self.assertEqual(
                    xml.find("actions/action").attrib,
                    {
                        "activationType": "protocol",
                        "arguments": tasks._URI,
                        "content": "Abrir informe",
                    },
                )

    def test_notification_unavailable_for_missing_protocol_or_shortcut(self):
        self.protocol.return_value = None
        with self.assertRaises(tasks.NotificationUnavailable):
            tasks.notify(1)
        self.protocol.return_value = tasks._protocol_command(PYTHONW, APP)
        self.link.is_file.return_value = False
        with self.assertRaises(tasks.NotificationUnavailable):
            tasks.notify(1)
        self.send.assert_not_called()

    def test_notification_unavailable_when_windows_blocks_delivery(self):
        self.send.side_effect = tasks._WindowsError("DisabledByGroupPolicy")
        with self.assertRaisesRegex(
            tasks.NotificationUnavailable, "DisabledByGroupPolicy"
        ):
            tasks.notify(1)

    def test_zero_does_not_notify_and_invalid_counts_fail(self):
        self.assertIsNone(tasks.notify(0))
        for value in (-1, "1", True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                tasks.notify(value)
        self.send.assert_not_called()

    def test_activation_ignores_external_arguments_and_opens_existing_report(self):
        with (
            patch.object(tasks.sys, "argv", ["windows_tasks.py", "--weekly"]),
            patch.object(tasks.subprocess, "Popen") as spawn,
        ):
            tasks._open_report()
        spawn.assert_called_once_with(
            [str(PYTHONW), str(APP)], cwd=APP.parent, shell=False
        )


class PowerShellBoundary(unittest.TestCase):
    def test_fixed_script_has_no_payload_and_stdin_keeps_it_unchanged(self):
        payload = {"xml": "á & ' $env:PATH; & otro.exe"}
        ps = Path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
        result = subprocess.CompletedProcess([], 0, b"enabled\r\n", b"")
        with (
            patch.object(tasks, "_powershell_path", return_value=ps),
            patch.object(tasks.subprocess, "run", return_value=result) as run,
        ):
            self.assertEqual(tasks._powershell(tasks._PS_TASK, payload), "enabled")
        (cmd,) = run.call_args.args
        self.assertEqual(cmd[0], str(ps))
        self.assertEqual(
            b64decode(cmd[-1]).decode("utf-16-le"), tasks._PS_PREAMBLE + tasks._PS_TASK
        )
        self.assertEqual(json.loads(b64decode(run.call_args.kwargs["input"])), payload)
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual(run.call_args.kwargs["timeout"], 30)

    def test_rejected_call_reports_error_and_never_becomes_false(self):
        error = subprocess.CompletedProcess([], 1, b"disabled", b"Acceso denegado")
        with (
            patch.object(tasks, "_powershell_path", return_value="powershell.exe"),
            patch.object(tasks.subprocess, "run", return_value=error),
        ):
            with self.assertRaisesRegex(tasks.ScheduleError, "Acceso denegado"):
                tasks.scheduled()

    def test_timeout_is_not_reported_as_success(self):
        with (
            patch.object(tasks, "_powershell_path", return_value="powershell.exe"),
            patch.object(
                tasks.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 30)
            ),
        ):
            with self.assertRaisesRegex(tasks.ScheduleError, "30 segundos"):
                tasks.scheduled()


class ShortcutContract(unittest.TestCase):
    def test_shortcut_declares_explicit_app_id_and_unregistered_activator(self):
        ole = MagicMock()
        ole.CoInitializeEx.return_value = 0
        ole.CoCreateInstance.return_value = 0
        calls = []

        def com_call(obj, slot, restype, argtypes, *args):
            if slot == 6 and len(args) == 2 and not isinstance(args[0], str):
                key, variant = (arg._obj for arg in args)
                pointer = variant.value[0]
                value = (
                    tasks.ct.wstring_at(pointer)
                    if variant.vt == 31
                    else tasks.ct.string_at(pointer, 16)
                )
                calls.append((key.pid, variant.vt, value))
            return 0

        with (
            patch.object(tasks.ct, "WinDLL", return_value=ole, create=True),
            patch.object(tasks, "_com_call", side_effect=com_call) as com,
        ):
            tasks._write_shortcut(APP.with_suffix(".lnk"), PYTHONW, APP)

        self.assertEqual(
            calls,
            [
                (5, 31, tasks._APP_ID),
                (26, 72, tasks.uuid.UUID(tasks._STUB_CLSID).bytes_le),
            ],
        )
        self.assertEqual(sum(entry.args[1] == 2 for entry in com.call_args_list), 3)
        ole.CoUninitialize.assert_called_once_with()
