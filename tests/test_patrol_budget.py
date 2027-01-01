import tempfile
import unittest
from pathlib import Path

from anti_artex.patrol_budget import ModelCallBudget


class ModelCallBudgetTests(unittest.TestCase):
    def test_hourly_cap_cooldown_retry_and_persistence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite3"
            now = [1000.0]
            budget = ModelCallBudget(
                path, max_calls_per_hour=2,
                session_cooldown_seconds=60, clock=lambda: now[0],
            )
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertIsNone(budget.claim("first"))
            self.assertEqual(budget.claim("first"), "session_cooldown")
            reopened = ModelCallBudget(
                path, max_calls_per_hour=2,
                session_cooldown_seconds=60, clock=lambda: now[0],
            )
            self.assertIsNone(reopened.claim("first", retry=True))
            self.assertEqual(reopened.claim("second"), "hourly_budget")
            now[0] += 3601
            self.assertIsNone(reopened.claim("second"))

    def test_invalid_limits_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite3"
            with self.assertRaises(ValueError):
                ModelCallBudget(path, max_calls_per_hour=0)
            with self.assertRaises(ValueError):
                ModelCallBudget(path, session_cooldown_seconds=-1)


if __name__ == "__main__":
    unittest.main()
