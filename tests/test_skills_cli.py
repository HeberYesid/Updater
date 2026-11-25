from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

import skills_cli


class Consultas(unittest.TestCase):
    def test_update_and_local_changes_are_distinct_and_never_installable(self):
        out = "↑ ejemplo has an update\n✎ otra has local changes\n".encode()
        with (
            tempfile.TemporaryDirectory() as cwd,
            patch.object(skills_cli, "command", return_value=["node", "cli.mjs"]),
            patch.object(
                skills_cli.subprocess,
                "run",
                return_value=CompletedProcess([], 1, out, b""),
            ) as run,
        ):
            rows, warnings = [], []
            skills_cli.check(rows, Path(cwd), warnings)
            self.assertEqual(run.call_args.args[0][-2:], ["check", "-g"])
            self.assertEqual(len(rows), 1)
            self.assertFalse(rows[0]["actionable"])
            self.assertIsNone(rows[0]["published_at"])
            self.assertIn("cambios locales", warnings[0])
