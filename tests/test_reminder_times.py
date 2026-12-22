import asyncio
import datetime as dt
import os
import tempfile
import unittest
import zoneinfo

import src.tools.reminders as reminders_module
from src.memory import SQLiteMemoryManager
from src.tools.reminders import AmendReminderTool, ScheduleReminderTool, local_to_utc

UTC = dt.timezone.utc


class TestReminderLocalTimes(unittest.TestCase):
    """Timezone arithmetic is done in code, not by the model."""

    def setUp(self):
        # A throwaway database, swapped into the tools module (never the real data/blaine.db).
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.memory = SQLiteMemoryManager(db_path=os.path.join(self.tmp_dir.name, "test.db"))
        self._original = reminders_module.memory_manager
        reminders_module.memory_manager = self.memory
        self.uid = 4242

    def tearDown(self):
        reminders_module.memory_manager = self._original
        self.tmp_dir.cleanup()

    def run_tool(self, tool, **kwargs):
        return asyncio.run(tool.execute(user_id=self.uid, **kwargs))

    def test_local_time_uses_saved_timezone_with_daylight_saving(self):
        self.memory.store_fact(self.uid, "timezone", "America/New_York")
        self.assertEqual(local_to_utc(self.uid, "2026-12-23 09:00"), dt.datetime(2026, 12, 23, 14, 0, tzinfo=UTC))  # EST, UTC-5
        self.assertEqual(local_to_utc(self.uid, "2026-07-01 09:00"), dt.datetime(2026, 7, 1, 13, 0, tzinfo=UTC))    # EDT, UTC-4

    def test_local_time_defaults_to_utc_without_timezone(self):
        self.assertEqual(local_to_utc(self.uid, "2026-12-23T09:00"), dt.datetime(2026, 12, 23, 9, 0, tzinfo=UTC))
        self.assertIsNone(local_to_utc(self.uid, "tomorrow at nine"))

    def test_schedule_with_local_time(self):
        self.memory.store_fact(self.uid, "timezone", "Europe/London")
        tomorrow = (dt.datetime.now(zoneinfo.ZoneInfo("Europe/London")) + dt.timedelta(days=1)).date()
        res = self.run_tool(ScheduleReminderTool(), reminder_text="Call mum", local_time=f"{tomorrow} 09:00")
        self.assertEqual(res["status"], "SUCCESS")
        self.assertIn("09:00 Europe/London", res["message"])

    def test_schedule_rejects_unreadable_local_time(self):
        res = self.run_tool(ScheduleReminderTool(), reminder_text="x", local_time="soonish")
        self.assertEqual(res["status"], "ERROR")

    def test_shift_minutes_moves_relative_to_current_time(self):
        start = (dt.datetime.now(UTC) + dt.timedelta(days=2)).replace(hour=15, minute=0, second=0, microsecond=0)
        self.memory.add_reminder(self.uid, self.uid, "Dentist appointment", start.strftime("%Y-%m-%d %H:%M:%S"))
        res = self.run_tool(AmendReminderTool(), reminder_text="dentist", shift_minutes=60)
        self.assertIn("now due", res["message"])
        due = self.memory.get_active_reminders(self.uid)[0]["trigger_at"]
        self.assertEqual(due, (start + dt.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"))

        self.run_tool(AmendReminderTool(), reminder_text="dentist", shift_minutes=-90)
        due = self.memory.get_active_reminders(self.uid)[0]["trigger_at"]
        self.assertEqual(due, (start - dt.timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S"))

    def test_loose_descriptions_find_the_reminder(self):
        from src.tools.reminders import find_reminder
        start = (dt.datetime.now(UTC) + dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.memory.add_reminder(self.uid, self.uid, "Dentist appointment", start)
        self.memory.add_reminder(self.uid, self.uid, "Call mum about Christmas", start)
        self.assertEqual(find_reminder(self.uid, None, "the dentist reminder")["reminder_text"], "Dentist appointment")
        self.assertEqual(find_reminder(self.uid, None, "mum")["reminder_text"], "Call mum about Christmas")
        self.assertIsNone(find_reminder(self.uid, None, "my reminder"))     # only filler words
        self.assertIsNone(find_reminder(self.uid, None, "car service"))     # no overlap

        res = self.run_tool(AmendReminderTool(), reminder_text="dentist reminder", shift_minutes=60)
        self.assertIn("Dentist appointment", res["message"])

    def test_ambiguous_description_matches_nothing(self):
        from src.tools.reminders import find_reminder
        start = (dt.datetime.now(UTC) + dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.memory.add_reminder(self.uid, self.uid, "Call mum", start)
        self.memory.add_reminder(self.uid, self.uid, "Call dad", start)
        self.assertIsNone(find_reminder(self.uid, None, "the call reminder"))

    def test_cancel_with_loose_description(self):
        from src.tools.reminders import CancelReminderTool
        start = (dt.datetime.now(UTC) + dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.memory.add_reminder(self.uid, self.uid, "Dentist appointment", start)
        res = self.run_tool(CancelReminderTool(), reminder_text="dentist reminder")
        self.assertIn("Cancelled", res["message"])
        self.assertEqual(self.memory.get_active_reminders(self.uid), [])

    def test_shift_reports_missing_reminder(self):
        res = self.run_tool(AmendReminderTool(), reminder_text="nonexistent", shift_minutes=30)
        self.assertIn("no active reminders", res["message"])

    def test_unspecified_reminder_lists_ids_instead_of_guessing(self):
        from src.tools.reminders import CancelReminderTool
        start = (dt.datetime.now(UTC) + dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.memory.add_reminder(self.uid, self.uid, "Dentist appointment", start)
        for tool, kwargs in ((AmendReminderTool(), {"shift_minutes": 60}), (CancelReminderTool(), {})):
            res = self.run_tool(tool, **kwargs)
            self.assertEqual(res["status"], "ERROR")
            self.assertIn("'Dentist appointment'", res["message"])
            self.assertIn("reminder_id", res["message"])
        self.assertEqual(len(self.memory.get_active_reminders(self.uid)), 1)  # nothing changed or cancelled
        self.assertEqual(self.memory.get_active_reminders(self.uid)[0]["trigger_at"], start)

    def test_text_only_amend_says_time_unchanged(self):
        start = (dt.datetime.now(UTC) + dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.memory.add_reminder(self.uid, self.uid, "Gym", start)
        res = self.run_tool(AmendReminderTool(), reminder_text="gym", new_reminder_text="Gym (legs)")
        self.assertIn("time unchanged", res["message"])


if __name__ == "__main__":
    unittest.main()
