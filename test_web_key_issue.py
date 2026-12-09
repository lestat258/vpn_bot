import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from web_key_issue import prepare, IssuePreviews, revalidate, issue, notify_recipient, grant_context, GrantConflict
from admin_broadcast import Previews


class WebGrantTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"test.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,is_blocked INTEGER);
            INSERT INTO users VALUES(43,0),(44,1);
            CREATE TABLE tariffs(id INTEGER,name TEXT,price_rub REAL,duration_days INTEGER,
                traffic_gb REAL,ip_limit INTEGER,is_active INTEGER);
            INSERT INTO tariffs VALUES(1,'Admin Tariff',0,0,0,0,0),
                (2,'Paid',120,30,50,3,1),(3,'Old',120,30,50,3,0);""")

    def test_preview_explicit_zero(self):
        plan=prepare(self.path,43,1,"0","0","0")
        self.assertEqual(plan[2],(0,0.0,0))
        self.assertEqual(prepare(self.path,43,2,"/skip","/skip","/skip")[2],(30,50.0,3))

    def test_blank_blocked_and_inactive_rejected(self):
        for args in ((43,1,"","0","0"),(44,1,"0","0","0"),(43,3,"0","0","0")):
            with self.assertRaises(ValueError):
                prepare(self.path,*args)

    def test_csrf_and_single_use_session_binding(self):
        previews=IssuePreviews()
        plan=prepare(self.path,43,1,"0","0","0")
        token=previews.create("first",plan)
        self.assertTrue(previews.check("first",previews.csrf("first")))
        self.assertFalse(previews.check("second",previews.csrf("first")))
        with self.assertRaises(ValueError):
            previews.take("second",token,43)
        self.assertEqual(previews.take("first",token,43),plan)
        with self.assertRaises(ValueError):
            previews.take("first",token,43)

    def test_expired_confirmation_and_wrong_recipient(self):
        now=[0]
        previews=IssuePreviews(store=Previews(clock=lambda: now[0]))
        plan=prepare(self.path,43,1,"0","0","0")
        token=previews.create("first",plan)
        now[0]=301
        with self.assertRaises(ValueError):
            previews.take("first",token,43)
        token=previews.create("first",plan)
        with self.assertRaises(ValueError):
            previews.take("first",token,44)

    async def test_issue_exactly_confirmed_parameters(self):
        plan=prepare(self.path,43,2,"0","2,5","0")
        vpn=SimpleNamespace(create_subscription=AsyncMock(return_value={"success":True}))
        self.assertTrue((await issue(self.path,plan,vpn))["success"])
        vpn.create_subscription.assert_awaited_once_with(telegram_id=43,tariff_id=2,
            days=0,traffic_gb=2.5,ip_limit=0,allow_additional_key=True,manual_issue=True)

    async def test_changed_tariff_never_calls_panel(self):
        plan=prepare(self.path,43,2,"0","0","0")
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE tariffs SET ip_limit=5 WHERE id=2")
        vpn=SimpleNamespace(create_subscription=AsyncMock())
        with self.assertRaises(ValueError):
            await issue(self.path,plan,vpn)
        vpn.create_subscription.assert_not_awaited()



    async def test_single_revalidation_and_distinct_provisioning_error(self):
        plan=prepare(self.path,43,2,"0","0","0")
        vpn=SimpleNamespace(create_subscription=AsyncMock(side_effect=ValueError("remote error")))
        with patch("web_key_issue.revalidate",wraps=revalidate) as check:
            with self.assertRaises(ValueError) as caught:
                await issue(self.path,plan,vpn)
            self.assertNotIsInstance(caught.exception,GrantConflict)
            check.assert_called_once_with(self.path,plan)
        vpn.create_subscription.assert_awaited_once()

    async def test_changed_owner_never_calls_panel(self):
        plan=prepare(self.path,43,2,"0","0","0")
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE users SET is_blocked=1 WHERE telegram_id=43")
        vpn=SimpleNamespace(create_subscription=AsyncMock())
        with self.assertRaises(ValueError):
            await issue(self.path,plan,vpn)
        vpn.create_subscription.assert_not_awaited()

    def test_snapshot_checked_before_next_form_step(self):
        expected=grant_context(self.path,43,2)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE tariffs SET ip_limit=5 WHERE id=2")
        with self.assertRaises(ValueError):
            grant_context(self.path,43,2,expected=list(expected))
        with self.assertRaises(ValueError):
            prepare(self.path,43,2,"0","0","0",expected=expected)

    async def test_shared_notice_uses_exact_owner_and_key(self):
        plan=prepare(self.path,43,1,"0","0","0")
        bot=SimpleNamespace(send_message=AsyncMock())
        result=dict(success=True,email="a<b",link="https://sub.invalid/a?x=1&y=2",subscription_id=99)
        self.assertTrue(await notify_recipient(bot,plan,result))
        kwargs=bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"],43)
        self.assertIn("Бессрочно",kwargs["text"])
        self.assertIn("a&lt;b",kwargs["text"])
        self.assertIn("&amp;",kwargs["text"])
        self.assertEqual(kwargs["reply_markup"].inline_keyboard[0][0].callback_data,"notice_install_key_99")
        bot.send_message.assert_awaited_once()

    async def test_notice_failure_never_replayed_or_sent_on_failed_issue(self):
        plan=prepare(self.path,43,1,"0","0","0")
        bot=SimpleNamespace(send_message=AsyncMock(side_effect=TimeoutError))
        self.assertFalse(await notify_recipient(bot,plan,{"success":False}))
        bot.send_message.assert_not_awaited()
        self.assertFalse(await notify_recipient(bot,plan,dict(success=True,link="https://sub.invalid/a")))
        bot.send_message.assert_awaited_once()

class WebKeyFormTests(unittest.IsolatedAsyncioTestCase):
    def test_shared_fields_render_values_and_explicit_skip(self):
        from jinja2 import Environment,FileSystemLoader,select_autoescape
        from admin_number_format import register_number_filters
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        register_number_filters(env)
        html=env.get_template("manual_key_fields.html").render(
            csrf="test",tariffs=[(2,"Paid",120,30,50,3,1)],
            values={"tariff_id":"2","days":"0","traffic_gb":"2,5","ip_limit":"/skip"})
        self.assertIn('value="2" selected',html)
        self.assertIn('value="0" required',html)
        self.assertIn('value="2,5" required',html)
        self.assertEqual(html.count(">Пропустить</button>"),3)
        html=env.get_template("manual_key_fields.html").render(
            csrf="test",tariffs=[],values={"days":'"><script>'})
        self.assertNotIn("<script>",html)
        self.assertIn("&lt;script&gt;",html)

    async def test_issue_revise_consumes_confirmation_without_issuing(self):
        from test_renewal_checkout import load_functions
        from unittest.mock import Mock
        store=IssuePreviews()
        plan=(43,(2,"Paid",120,30,50,3,1),(0,2.5,0))
        token=store.create("session",plan)
        request=SimpleNamespace(cookies={"session_id":"session"},form=AsyncMock(return_value={
            "csrf":store.csrf("session"),"confirm_token":token,"revise":"yes"}))
        page=Mock(return_value="form")
        provision=AsyncMock()
        env=load_functions("admin_modules/users.py",{"add_key_confirm"},dict(
            Request=object,check_auth=lambda request:True,key_previews=store,
            key_issue_page=page,issue=provision,DB_PATH="must-not-be-opened"))
        self.assertEqual(await env["add_key_confirm"](request,43),"form")
        self.assertEqual(page.call_args.kwargs["values"],{"tariff_id":"2","days":"0","traffic_gb":"2.5","ip_limit":"0"})
        provision.assert_not_awaited()
        with self.assertRaises(ValueError):
            store.take("session",token,43)

    async def test_edit_revise_keeps_exact_date_skip_and_consumes_confirmation(self):
        from test_renewal_checkout import load_functions
        from unittest.mock import Mock
        store=IssuePreviews()
        plan={"snapshot":{"end":"2027-01-01T10:12:34","fingerprint":"original"},
              "issued_days":None,"traffic_gb":0,"ip_limit":3}
        token=store.create("session",(43,9,plan))
        request=SimpleNamespace(cookies={"session_id":"session"},form=AsyncMock(return_value={
            "csrf":store.csrf("session"),"confirm_token":token,"revise":"yes"}))
        page=Mock(return_value="form")
        env=load_functions("admin_modules/users.py",{"edit_key_confirm"},dict(
            Request=object,check_auth=lambda request:True,edit_previews=store,
            key_edit_page=page,DB_PATH="must-not-be-opened"))
        with patch("admin_key_edit.apply") as apply:
            self.assertEqual(await env["edit_key_confirm"](request,43,9),"form")
            self.assertEqual(page.call_args.kwargs["snapshot"],plan["snapshot"])
            self.assertEqual(page.call_args.kwargs["values"],{"days":"/skip","traffic_gb":"0","ip_limit":"3"})
            apply.assert_not_called()
        with self.assertRaises(ValueError):
            store.take("session",token,43)


if __name__=="__main__":
    unittest.main()
