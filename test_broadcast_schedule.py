"""Schedule parsing independent of machine timezone."""
import unittest
from datetime import datetime,timezone
from broadcast_schedule import parse_schedule,schedule_label,schedule_input


class ScheduleTests(unittest.TestCase):
    def test_moscow_to_utc(self):
        due=int(datetime(2027,1,1,9,0,tzinfo=timezone.utc).timestamp())
        for value in ("01.01.2027 12:00","2027-01-01T12:00"):
            self.assertEqual(parse_schedule(value,now=due-100),due)
        self.assertEqual(schedule_label(due),"01.01.2027 12:00 МСК (UTC+3)")
        self.assertEqual(schedule_input(due),"2027-01-01T12:00")

    def test_clear_button_is_independent_of_ios_picker(self):
        from pathlib import Path
        source=Path("templates/broadcast.html").read_text()
        self.assertIn('id="broadcast-clear-scheduled" type="button"',source)
        self.assertIn("scheduleInput.value='';",source)
        self.assertIn("confirmation.style.display='none'",source)

    def test_empty_invalid_past_and_far(self):
        self.assertIsNone(parse_schedule("",now=100))
        for value in ("31.02.2027 12:00","2027-01-01T12:00+00:00","now","01.01.1970 03:00","01.01.2027 12:00"):
            with self.subTest(value=value),self.assertRaises(ValueError):
                parse_schedule(value,now=100)


if __name__=="__main__":
    unittest.main()
