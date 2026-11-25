import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import Controller, Demo, exclusive


class ControllerTests(unittest.TestCase):
    def test_exclusions_apply_across_package_managers(self):
        from app import excluded

        for pkg in ("GoLang.Go", "Rustlang.Rustup", "@github/copilot", "gh-copilot"):
            with self.subTest(pkg=pkg):
                self.assertTrue(excluded({"package": pkg}))
        self.assertFalse(
            excluded({"name": "Google Chrome", "package": "Google.Chrome"})
        )

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.controller = Controller(Path(temp.name))
        self.item = {**Demo().load()["items"][0], "id": "mgr:example"}
        self.managers, self.extras, self.tasks = Mock(), Mock(), Mock()
        self.managers.scan.return_value = ([self.item], [])
        self.extras.scan.return_value = ([], [])
        modules = patch.dict(
            "sys.modules",
            {
                "managers": self.managers,
                "extras": self.extras,
                "windows_tasks": self.tasks,
            },
        )
        modules.start()
        self.addCleanup(modules.stop)

    def test_persists_merge_with_mcp_and_ignores_copilot(self):
        self.managers.scan.return_value[0].append(
            {**self.item, "name": "GitHub Copilot"}
        )

        def extras(managed, folder):
            self.assertEqual(len(managed), 1)
            managed[0]["used_by"] = ["MCP"]
            return [], []

        self.extras.scan.side_effect = extras
        report = self.controller.scan()
        self.assertEqual(report, Controller(self.controller.folder).load())
        self.assertEqual(report["items"][0]["used_by"], ["MCP"])

    def test_parallel_scan_fails_without_running_managers(self):
        with exclusive(self.controller.folder):
            with self.assertRaisesRegex(RuntimeError, "en curso"):
                self.controller.scan()
        self.managers.scan.assert_not_called()
        self.assertEqual(len(self.controller.scan()["items"]), 1)

    def test_stale_report_cannot_install_changed_target(self):
        old = self.controller.scan()["items"][0]
        self.managers.scan.return_value = ([{**old, "latest": "9.8.0"}], [])
        self.controller.scan()
        with self.assertRaises(ValueError):
            self.controller.update(old)
        self.managers.update.assert_not_called()

    def test_failed_update_remains_and_success_cannot_be_replayed(self):
        item = self.controller.scan()["items"][0]
        self.managers.update.side_effect = RuntimeError("Prueba")
        with self.assertRaises(RuntimeError):
            self.controller.update(item)
        self.assertIn(item, self.controller.load()["items"])
        self.managers.update.side_effect = None
        self.controller.update(item)
        with self.assertRaises(ValueError):
            self.controller.update(item)
        self.assertEqual(self.managers.update.call_count, 2)

    def test_weekly_only_notifies_and_records_partial_coverage(self):
        self.extras.scan.side_effect = TimeoutError
        self.controller.weekly()
        self.tasks.notify.assert_called_once_with(1)
        self.managers.update.assert_not_called()
        self.assertTrue(self.controller.load()["warnings"])
        self.managers.scan.return_value = ([], [])
        self.controller.weekly()
        self.tasks.notify.assert_called_once()

    def test_unconfirmed_versions_do_not_notify(self):
        self.managers.scan.return_value = ([], [])
        self.extras.scan.return_value = ([{**self.item, "update_available": None}], [])
        self.controller.weekly()
        self.tasks.notify.assert_not_called()

    def test_invalid_cache_is_reported(self):
        self.controller.report.write_text(json.dumps({"items": None}))
        self.assertTrue(self.controller.load()["warnings"])

    def test_theme_is_persistent_without_touching_report(self):
        self.assertEqual(self.controller.theme(), "system")
        self.controller.set_theme("dark")
        self.assertEqual(Controller(self.controller.folder).theme(), "dark")
        self.assertFalse(self.controller.report.exists())
        with self.assertRaises(ValueError):
            self.controller.set_theme("???")

    def test_old_cache_and_undated_rows_are_never_recommended_or_installed(self):
        old_item = self.item.copy()
        del old_item["published_at"]
        self.managers.scan.return_value = ([old_item], [])
        self.controller.weekly()
        self.tasks.notify.assert_not_called()
        row = self.controller.load()["items"][0]
        self.assertFalse(row["actionable"])
        self.assertIn("Sin fecha", row["age_hold"])
        for payload in (
            row,
            old_item,
            {**old_item, "published_at": "2000-01-01T00:00:00Z"},
        ):
            with self.assertRaises(ValueError):
                self.controller.update(payload)
        self.managers.update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
