import unittest
from datetime import date, datetime, timezone, timedelta
from date_display import display_date


class DisplayDateTests(unittest.TestCase):
    def test_calendar_date_and_iso_timestamp(self):
        for value in ("2026-11-30", "2026-11-30 18:19:00", "2026-11-30T18:19:00Z",
                      "30.11.2026", date(2026,11,30), datetime(2026,11,30,18,19)):
            with self.subTest(value=value):
                self.assertEqual(display_date(value),"30.11.2026")
        self.assertEqual(display_date("2026-01-02"),"02.01.2026")

    def test_optional_time_and_calendar_day_preserved(self):
        self.assertEqual(display_date("2026-11-30T23:59:00-03:00",with_time=True),"30.11.2026 23:59")
        self.assertEqual(display_date("2026-11-30 09:05:00",with_time=True),"30.11.2026 09:05")
        self.assertEqual(display_date("2026-11-30",with_time=True),"30.11.2026")
        self.assertEqual(display_date(datetime(2026,11,30,23,59,tzinfo=timezone(timedelta(hours=-3)))),"30.11.2026")

    def test_missing_and_invalid_values(self):
        for value in (None,""," ","not a date","2026-02-30",123,False):
            self.assertEqual(display_date(value),"—")
            self.assertEqual(display_date(value,"Неизвестно"),"Неизвестно")
        self.assertEqual(display_date(None,"бессрочно"),"бессрочно")

    def test_jinja_date_filter(self):
        from jinja2 import Environment, FileSystemLoader
        env=Environment(loader=FileSystemLoader("templates"))
        env.filters["display_date"]=display_date
        from admin_number_format import register_number_filters
        register_number_filters(env)
        template=env.from_string("{{ value|display_date('Неизвестно', with_time=true) }}")
        self.assertEqual(template.render(value="2026-11-30T18:19:00"),"30.11.2026 18:19")
        self.assertEqual(template.render(value=None),"Неизвестно")
        for name in ("users.html","user_detail.html","dashboard.html","analytics.html","edit_promocode.html"):
            env.get_template(name)
