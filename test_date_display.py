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


class SubscriptionExpiryDisplayTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        import sqlite3
        from pathlib import Path
        from subscription_expiry_evidence import record
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        self.utc_end="2027-01-09T21:22:33.376377"
        self.msk_end="2027-01-10T00:22:33.376377"
        instant=int(datetime.fromisoformat(self.utc_end).replace(tzinfo=timezone.utc).timestamp()*1000)
        with sqlite3.connect(self.path) as db:
            record(db,1,self.utc_end,instant,"issue")
            record(db,2,self.msk_end,instant,"legacy")

    def test_exact_expiry_utc_and_moscow_show_same_instant(self):
        from date_display import display_subscription_expiry
        for sid,raw in ((1,self.utc_end),(2,self.msk_end)):
            self.assertEqual(display_subscription_expiry(self.path,sid,raw),"10.01.2027")
        self.assertEqual(display_subscription_expiry(self.path,99,"2027-01-09T21:22:33Z"),"10.01.2027")
        self.assertEqual(display_subscription_expiry(self.path,99,"2027-01-10T00:22:33+03:00"),"10.01.2027")
        self.assertEqual(display_subscription_expiry(self.path,99,"2027-01-09T21:22:33Z",with_time=True),"10.01.2027 00:22 МСК")

    def test_unknown_or_stale_evidence_no_false_shift(self):
        from date_display import display_subscription_expiry
        self.assertEqual(display_subscription_expiry(self.path,99,self.utc_end),"09.01.2027")
        self.assertEqual(display_subscription_expiry(self.path,1,"2027-01-09T22:22:33"),"09.01.2027")
        self.assertEqual(display_subscription_expiry(self.path,1,"2027-01-09"),"09.01.2027")
        self.assertEqual(display_subscription_expiry(self.path,1,None),"Неизвестно")

    def test_status_and_key_label_use_same_verified_instant(self):
        from subscription_renewal import expiry_presentation,key_button_label
        now=datetime(2027,1,9,21,0,tzinfo=timezone.utc)
        for sid,raw in ((1,self.utc_end),(2,self.msk_end)):
            self.assertEqual(expiry_presentation(raw,now=now,path=self.path,subscription_id=sid),(True,"10.01.2027","Менее суток"))
            self.assertEqual(expiry_presentation(raw,now=now+timedelta(hours=1),path=self.path,subscription_id=sid),(False,"10.01.2027","Срок действия истёк"))
            self.assertIn("10.01.2027",key_button_label("key",raw,path=self.path,subscription_id=sid))
        self.assertEqual(expiry_presentation("",path=self.path,subscription_id=1)[1],"Бессрочно")
        self.assertIn("срок неизвестен",key_button_label("key",None,path=self.path,subscription_id=1))

    def test_read_only_no_file_creation_or_database_changes(self):
        from date_display import display_subscription_expiry
        before=self.path.read_bytes()
        self.assertEqual(display_subscription_expiry(self.path,1,self.utc_end),"10.01.2027")
        self.assertEqual(self.path.read_bytes(),before)
        absent=self.path.with_name("absent.db")
        self.assertEqual(display_subscription_expiry(absent,1,self.utc_end),"09.01.2027")
        self.assertFalse(absent.exists())


class AdminThemeContrastTests(unittest.TestCase):
    def test_dark_muted_and_secondary_contrast(self):
        import re
        from pathlib import Path
        source=Path("templates/admin_theme.html").read_text()
        dark=source.split('[data-theme="dark"] {',1)[1].split("}",1)[0]
        colors=dict(re.findall(r"--([a-z-]+): (#[0-9a-f]{6});",dark))
        def lum(color):
            channels=[int(color[i:i+2],16)/255 for i in (1,3,5)]
            return sum(w*(c/12.92 if c<=0.04045 else ((c+0.055)/1.055)**2.4) for w,c in zip((.2126,.7152,.0722),channels))
        for text in ("text-muted","text-secondary"):
            for bg in ("bg-body","bg-card","bg-hover","bg-sidebar","bg-input"):
                a,b=sorted((lum(colors[text]),lum(colors[bg])))
                self.assertGreaterEqual((b+.05)/(a+.05),4.5,(text,bg))
