import unittest
from datetime import UTC, datetime

from release_policy import hold_reason


class ReleasePolicyTests(unittest.TestCase):
    def test_strict_window_uses_elapsed_time_across_offsets(self):
        now = datetime(2026, 3, 30, 2, tzinfo=UTC)
        for stamp, eligible in (
            ("2026-03-29T03:59:59.999999+02:00", True),
            ("2026-03-29T04:00:00+02:00", False),
            ("2026-03-29T04:00:00.000001+02:00", False),
            ("2026-03-31T04:00:00Z", False),
            ("2020-01-01", False),
            ("2020-01-01T12:00:00", False),
            (None, False),
            ("no disponible", False),
            (123, False),
        ):
            with self.subTest(stamp=stamp):
                self.assertEqual(
                    not hold_reason({"published_at": stamp}, now=now), eligible
                )
