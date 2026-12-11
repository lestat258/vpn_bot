import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path

from payment_fulfillment import process_verified_payment, drain_deferred_renewals


class FakeVpn:
    def __init__(self, *, fail=False, raise_error=False, existing_id=7):
        self.create_count = 0
        self.extend_count = 0
        self.fail = fail
        self.raise_error = raise_error
        self.existing_id = existing_id

    async def create_subscription(self, **kwargs):
        self.create_count += 1
        self.create_args=kwargs
        self.allow_additional_key = kwargs.get("allow_additional_key", False)
        if self.raise_error:
            raise TimeoutError('Unknown remote result')
        if self.fail:
            return {'success': False, 'error': 'remote error'}
        return {'success': True, 'subscription_id': self.existing_id,
                'end_date': '2026-12-24', 'link': 'https://example.invalid/sub/test'}

    async def extend_subscription(self, **kwargs):
        self.extend_count += 1
        self.extend_args=kwargs
        if self.raise_error:
            raise TimeoutError('Unknown remote result')
        if self.fail:
            return {'success': False}
        return {'success': True, 'new_end_date': '2026-12-24'}

    async def get_subscription_link(self, subscription_id):
        return 'https://example.invalid/sub/test'


class PaymentFulfillmentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / 'data.db')
        with sqlite3.connect(self.path) as db:
            db.executescript('''
                CREATE TABLE payments (payment_id TEXT PRIMARY KEY,
                   telegram_id INTEGER, tariff_id INTEGER, amount_rub REAL,
                   status TEXT DEFAULT 'pending');
                CREATE TABLE tariffs (id INTEGER PRIMARY KEY, name TEXT,
                   duration_days INTEGER, traffic_gb REAL, ip_limit INTEGER);
                CREATE TABLE subscriptions (id INTEGER PRIMARY KEY,
                   telegram_id INTEGER, is_active INTEGER, end_date TEXT, xui_email TEXT);
                CREATE TABLE payment_processing (
                   payment_id TEXT PRIMARY KEY, is_legacy INTEGER NOT NULL DEFAULT 0,
                   payment_state TEXT NOT NULL DEFAULT 'pending',
                   vpn_state TEXT NOT NULL DEFAULT 'not_started',
                   tax_state TEXT NOT NULL DEFAULT 'not_started',
                   refund_state TEXT NOT NULL DEFAULT 'none',
                   subscription_id INTEGER, receipt_uuid TEXT UNIQUE,
                   receipt_url TEXT, last_error TEXT,
                   created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                   updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
                INSERT INTO tariffs VALUES (5,'120 руб',30,0,3);
                INSERT INTO payments VALUES ('new1',1001,5,120,'pending');
                INSERT INTO payments VALUES ('renew1',1001,5,120,'pending');
                INSERT INTO payments VALUES ('fail1',1001,5,120,'pending');
                INSERT INTO payments VALUES ('notify1',1001,5,120,'pending');
                INSERT INTO payments VALUES ('bad1',1001,5,120,'pending');
                INSERT INTO subscriptions VALUES (7,1001,1,'2026-12-01','key<&>7');
            ''')
            from order_terms import ensure_schema
            ensure_schema(db)
            db.execute("""INSERT INTO checkout_terms SELECT p.payment_id,p.payment_id,p.telegram_id,
                t.id,t.name,t.duration_days,t.traffic_gb,t.ip_limit FROM payments p JOIN tariffs t ON p.tariff_id=t.id""")
        self.messages = []

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def notify(self, user_id, text):
        self.messages.append((user_id, text))

    def payload(self, payment_id, action='new_key', sub_id=None):
        md = {'telegram_id': '1001', 'tariff_id': '5', 'action': action}
        if sub_id is not None:
            md['subscription_id'] = sub_id
        return {'object': {'id': payment_id, 'metadata': md}}

    async def run_payment(self, pid, payload, vpn, notify=None):
        return await process_verified_payment(
            pid, payload, db_path=self.path, vpn_api=vpn,
            notifier=notify or self.notify,
        )

    def row(self, pid):
        with sqlite3.connect(self.path) as db:
            return db.execute('''SELECT p.status, l.vpn_state, l.subscription_id
                FROM payments p LEFT JOIN payment_processing l
                  ON p.payment_id=l.payment_id WHERE p.payment_id=?''', (pid,)).fetchone()

    async def test_missing_original_terms_require_review(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM checkout_terms WHERE payment_id='new1'")
        vpn = FakeVpn()
        self.assertFalse(await self.run_payment('new1', self.payload('new1'), vpn))
        self.assertEqual(self.row('new1')[1], 'needs_review')
        self.assertEqual(vpn.create_count, 0)

    async def test_new_order_preserves_unlimited_ip_from_checkout(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE checkout_terms SET ip_limit=0,traffic_gb=20 WHERE payment_id='new1'")
            db.execute("INSERT INTO subscriptions VALUES (8,1001,1,'2026-12-24','panel-key-8')")
        vpn=FakeVpn(existing_id=8)
        self.assertTrue(await self.run_payment('new1',self.payload('new1'),vpn))
        self.assertEqual((vpn.create_args["traffic_gb"],vpn.create_args["ip_limit"]),(20,0))

    async def test_new_and_duplicate_webhook(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO subscriptions VALUES (8,1001,1,'2026-12-24','panel-key-8')")
        vpn = FakeVpn(existing_id=8)
        self.assertTrue(await self.run_payment('new1', self.payload('new1'), vpn))
        self.assertTrue(vpn.allow_additional_key)
        self.assertEqual(self.row('new1'), ('paid', 'done', 8))
        self.assertTrue(await self.run_payment('new1', self.payload('new1'), vpn))
        self.assertEqual(vpn.create_count, 1)
        self.assertEqual(len(self.messages), 1)
        self.assertIn('<b>Ваш VPN-ключ!</b>', self.messages[0][1])
        self.assertIn('Имя ключа: <code>panel-key-8</code>', self.messages[0][1])
        for platform in ('iOS (Incy Connect, аналог для РФ)', 'iOS (оригинальный Incy)', 'Android', 'Windows', 'macOS'):
            self.assertIn(f'>{platform}</a>', self.messages[0][1])
        self.assertIn('«Вставить»', self.messages[0][1])
        self.assertIn('📦 Тариф: 120 руб', self.messages[0][1])
        self.assertIn('Действует до: 24.12.2026', self.messages[0][1])
        self.assertIn('<code>https://example.invalid/sub/test</code>', self.messages[0][1])

    async def test_paid_card_uses_verified_moscow_expiry(self):
        from datetime import datetime,timezone
        from subscription_expiry_evidence import record
        end="2027-01-09T21:22:33.376377"
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO subscriptions VALUES (8,1001,1,?,'panel-key-8')",(end,))
            record(db,8,end,int(datetime.fromisoformat(end).replace(tzinfo=timezone.utc).timestamp()*1000),"issue")
        class MoscowVpn(FakeVpn):
            async def create_subscription(self,**kwargs):
                result=await super().create_subscription(**kwargs)
                result["end_date"]=end
                return result
        vpn=MoscowVpn(existing_id=8)
        self.assertTrue(await self.run_payment("new1",self.payload("new1"),vpn))
        self.assertIn("10.01.2027",self.messages[0][1])
        self.assertNotIn("00:22",self.messages[0][1])
        self.assertEqual(vpn.create_count,1)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT end_date FROM subscriptions WHERE id=8").fetchone()[0],end)

    async def test_admin_purchase_notice_is_queued_once_after_card(self):
        from purchase_admin_notifications import drain
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            db.execute("INSERT INTO settings VALUES('admin_id','42')")
            db.execute("CREATE TABLE users(telegram_id INTEGER PRIMARY KEY,username TEXT,first_name TEXT)")
            db.execute("INSERT INTO users VALUES(1001,'customer','<Test>')")
        vpn=FakeVpn()
        self.assertTrue(await self.run_payment('new1',self.payload('new1'),vpn))
        self.assertTrue(await self.run_payment('new1',self.payload('new1'),vpn))
        notices=[]
        async def send(owner,text):
            notices.append((owner,text))
        await drain(self.path,sender=send)
        await drain(self.path,sender=send)
        self.assertEqual(len(notices),1)
        self.assertEqual(notices[0][0],42)
        self.assertIn("120,00 ₽",notices[0][1])
        self.assertIn("&lt;Test&gt;",notices[0][1])
        self.assertIn("Ключ выдан",notices[0][1])
        self.assertIn("Ключ: <code>key&lt;&amp;&gt;7</code>",notices[0][1])
        self.assertNotIn("Ключ: №7",notices[0][1])
        self.assertIn("Карточка отправлена",notices[0][1])
        self.assertNotIn("https://example.invalid",notices[0][1])

    async def test_admin_renewal_notice_uses_exact_owned_panel_email(self):
        from purchase_admin_notifications import drain,message
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            db.execute("INSERT INTO settings VALUES('admin_id','42')")
            db.execute("INSERT INTO subscriptions VALUES (8,1001,1,'2099-12-31','other-key')")
        self.assertTrue(await self.run_payment('renew1',self.payload('renew1','renew',7),FakeVpn()))
        notices=[]
        async def send(owner,text):
            notices.append(text)
        await drain(self.path,sender=send)
        self.assertEqual(len(notices),1)
        self.assertIn("Продление подписки",notices[0])
        self.assertIn("Ключ: <code>key&lt;&amp;&gt;7</code>",notices[0])
        self.assertNotIn("other-key",notices[0])
        with sqlite3.connect(self.path) as db:
            row=('renew1',1001,5,12000,7,'renew',30,'sent')
            db.execute("UPDATE subscriptions SET telegram_id=2002 WHERE id=7")
            self.assertIn("Ключ: не найдено в записи подписки",message(db,row))
            self.assertNotIn("other-key",message(db,row))
            db.execute("DELETE FROM subscriptions WHERE id=7")
            self.assertIn("Ключ: не найдено в записи подписки",message(db,row))

    async def test_failed_card_reported_but_failed_vpn_never_queued(self):
        from purchase_admin_notifications import drain
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            db.execute("INSERT INTO settings VALUES('admin_id','42')")
        async def bad(*args):
            raise RuntimeError("No confirmation")
        self.assertTrue(await self.run_payment('notify1',self.payload('notify1'),FakeVpn(),bad))
        self.assertFalse(await self.run_payment('fail1',self.payload('fail1'),FakeVpn(fail=True)))
        notices=[]
        async def send(owner,text):
            notices.append(text)
        await drain(self.path,sender=send)
        self.assertEqual(len(notices),1)
        self.assertIn("Ключ выдан",notices[0])
        self.assertIn("не подтверждена",notices[0])

    async def test_custom_key_message_uses_real_data_after_payment(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO subscriptions VALUES (8,1001,1,'2026-12-24','panel-key-8')")
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            db.executemany("INSERT INTO settings VALUES(?,?)",[
                ("text_paid_key","<b>Готово!</b>{key_name_line}{connection_block}\\n{tariff} · {end_date}".replace("\\n","\n")),
                ("text_paid_connection","Скопируйте <code>{subscription_url}</code>"),
            ])
        vpn = FakeVpn(existing_id=8)
        self.assertTrue(await self.run_payment('new1', self.payload('new1'), vpn))
        self.assertEqual(self.row('new1'), ('paid', 'done', 8))
        self.assertIn("<b>Готово!</b>",self.messages[0][1])
        self.assertIn("<code>https://example.invalid/sub/test</code>",self.messages[0][1])
        self.assertIn("120 руб · 24.12.2026",self.messages[0][1])
        self.assertIn("panel-key-8",self.messages[0][1])

    async def test_renewal_with_known_subscription(self):
        vpn = FakeVpn()
        self.assertTrue(await self.run_payment('renew1', self.payload('renew1','renew',7), vpn))
        self.assertEqual(vpn.extend_count, 1)
        self.assertEqual(vpn.extend_args['payment_id'],'renew1')
        self.assertEqual(vpn.create_count, 0)
        self.assertEqual(self.row('renew1'), ('paid', 'done', 7))
        self.assertIn('<b>Подписка продлена!</b>', self.messages[0][1])
        self.assertIn('Имя ключа: <code>key&lt;&amp;&gt;7</code>', self.messages[0][1])
        self.assertIn('Новая дата окончания: 24.12.2026', self.messages[0][1])
        self.assertIn('+30 дней', self.messages[0][1])

    async def test_renewal_without_explicit_sub_uses_active(self):
        vpn = FakeVpn()
        self.assertTrue(await self.run_payment('renew1', self.payload('renew1','renew'), vpn))
        self.assertEqual(vpn.extend_count, 1)

    async def test_deleted_key_never_receives_late_payment(self):
        from admin_key_removal import ensure_removal_schema
        with sqlite3.connect(self.path) as db:
            ensure_removal_schema(db)
            db.execute("INSERT INTO admin_key_removals(subscription_id,telegram_id,server_id,state) VALUES(7,1001,1,'done')")
            db.execute("UPDATE subscriptions SET is_active=0 WHERE id=7")
            db.execute("INSERT INTO subscriptions VALUES(8,1001,1,'2099-12-31','other-key')")
        vpn=FakeVpn()
        self.assertFalse(await self.run_payment('renew1',self.payload('renew1','renew',7),vpn))
        self.assertEqual(self.row('renew1')[1],'needs_review')
        self.assertFalse(await self.run_payment('fail1',self.payload('fail1','renew'),vpn))
        self.assertEqual(self.row('fail1')[1],'needs_review')
        self.assertEqual((vpn.extend_count,vpn.create_count),(0,0))
        # A new independent purchase is still allowed.
        self.assertTrue(await self.run_payment('new1',self.payload('new1'),FakeVpn(existing_id=8)))

    async def test_verified_renewal_deferred_and_resumed_once(self):
        import os
        from types import SimpleNamespace
        from unittest.mock import patch
        class DeferredVpn(FakeVpn):
            ready=False
            async def extend_subscription(self,**kwargs):
                if not self.ready:
                    return {"success":False,"deferred":"no_visible_routes"}
                return await super().extend_subscription(**kwargs)
        vpn=DeferredVpn()
        payload=self.payload("renew1","renew",7)
        payload["object"]["refunded_amount"]=SimpleNamespace(currency="RUB",value="0.00")
        self.assertFalse(await self.run_payment("renew1",payload,vpn))
        self.assertEqual(self.row("renew1"),("pending","not_started",None))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT last_error FROM payment_processing WHERE payment_id='renew1'").fetchone()[0],
                             "waiting_visible_routes:7")
            db.execute("UPDATE payment_processing SET updated_at=datetime('now','-6 minutes')")
        vpn.ready=True
        async def verify(pid):
            self.assertEqual(pid,"renew1")
            return payload,None
        with patch.dict(os.environ,{"VPN4US_DYNAMIC_INBOUNDS_ACTIVATED":"1"}):
            await drain_deferred_renewals(self.path,verify,vpn_api=vpn,notifier=self.notify)
            await drain_deferred_renewals(self.path,verify,vpn_api=vpn,notifier=self.notify)
        self.assertEqual(self.row("renew1"),("paid","done",7))
        self.assertEqual(vpn.extend_count,1)
        self.assertEqual(vpn.create_count,0)

    async def test_deferred_receipt_and_admin_notice_are_once_per_payment(self):
        from types import SimpleNamespace
        from purchase_admin_notifications import drain
        class DeferredVpn(FakeVpn):
            async def extend_subscription(self,**kwargs):
                return {"success":False,"deferred":"no_visible_routes"}
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            db.execute("INSERT INTO settings VALUES('admin_id','42')")
        payload=self.payload("renew1","renew",7)
        payload["object"]["refunded_amount"]=SimpleNamespace(currency="RUB",value="0.00")
        self.assertFalse(await self.run_payment("renew1",payload,DeferredVpn()))
        await drain(self.path,sender=self.notify)
        self.assertEqual([u for u,_ in self.messages],[1001,42])
        self.assertIn("Оплата получена",self.messages[0][1])
        self.assertIn("120,00 ₽",self.messages[0][1])
        self.assertIn("Повторная оплата не требуется",self.messages[0][1])
        self.assertIn("Продление ожидает исполнения",self.messages[1][1])
        self.assertFalse(await self.run_payment("renew1",payload,DeferredVpn()))
        await drain(self.path,sender=self.notify)
        self.assertEqual(len(self.messages),2)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT customer_state,admin_state FROM deferred_payment_outbox").fetchall(),
                             [("sent","sent")])
        self.assertTrue(await self.run_payment("renew1",payload,FakeVpn()))
        self.assertEqual(self.row("renew1"),("paid","done",7))
        self.assertIn("Подписка продлена",self.messages[2][1])

    async def test_deferred_notice_send_failure_does_not_repeat_or_lose_order(self):
        from purchase_admin_notifications import drain
        class DeferredVpn(FakeVpn):
            async def extend_subscription(self,**kwargs):
                return {"success":False,"deferred":"no_visible_routes"}
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            db.execute("INSERT INTO settings VALUES('admin_id','42')")
        self.assertFalse(await self.run_payment("renew1",self.payload("renew1","renew",7),DeferredVpn()))
        calls=[]
        async def sender(owner,text):
            calls.append(owner)
            if owner==1001:
                raise TimeoutError("ambiguous")
            self.assertIn("не подтверждено",text)
        await drain(self.path,sender=sender)
        await drain(self.path,sender=sender)
        self.assertEqual(calls,[1001,42])
        self.assertEqual(self.row("renew1"),("pending","not_started",None))

    async def test_completed_deferred_order_does_not_send_stale_waiting_notice(self):
        from types import SimpleNamespace
        from purchase_admin_notifications import drain
        class DeferredVpn(FakeVpn):
            async def extend_subscription(self,**kwargs):
                return {"success":False,"deferred":"no_visible_routes"}
        payload=self.payload("renew1","renew",7)
        payload["object"]["refunded_amount"]=SimpleNamespace(currency="RUB",value="0.00")
        self.assertFalse(await self.run_payment("renew1",payload,DeferredVpn()))
        self.assertTrue(await self.run_payment("renew1",payload,FakeVpn()))
        await drain(self.path,sender=self.notify)
        self.assertEqual(len(self.messages),1)
        self.assertIn("Подписка продлена",self.messages[0][1])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT customer_state,admin_state FROM deferred_payment_outbox").fetchall(),
                             [("skipped","skipped")])

    async def test_deferred_refund_or_wrong_target_cannot_resume(self):
        from types import SimpleNamespace
        class DeferredVpn(FakeVpn):
            async def extend_subscription(self,**kwargs):
                return {"success":False,"deferred":"no_visible_routes"}
        original=self.payload("renew1","renew",7)
        self.assertFalse(await self.run_payment("renew1",original,DeferredVpn()))
        vpn=FakeVpn()
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO subscriptions VALUES (8,1001,1,'2099-12-01','other')")
        for target,amount in ((7,"120.00"),(8,"0.00")):
            payload=self.payload("renew1","renew",target)
            payload["object"]["refunded_amount"]=SimpleNamespace(currency="RUB",value=amount)
            self.assertFalse(await self.run_payment("renew1",payload,vpn))
        self.assertEqual(vpn.extend_count,0)
        self.assertEqual(self.row("renew1"),("pending","not_started",None))

    async def test_error_marks_review_and_never_retries(self):
        vpn = FakeVpn(raise_error=True)
        self.assertFalse(await self.run_payment('fail1', self.payload('fail1'), vpn))
        self.assertEqual(self.row('fail1'), ('pending', 'needs_review', None))
        self.assertFalse(await self.run_payment('fail1', self.payload('fail1'), vpn))
        self.assertEqual(vpn.create_count, 1)

    async def test_failure_result_marks_review(self):
        vpn = FakeVpn(fail=True)
        self.assertFalse(await self.run_payment('fail1', self.payload('fail1'), vpn))
        self.assertEqual(self.row('fail1')[1], 'needs_review')

    async def test_notification_failure_does_not_repeat_vpn(self):
        async def bad_notify(*args):
            raise RuntimeError('Telegram unavailable')
        vpn = FakeVpn()
        self.assertTrue(await self.run_payment('notify1', self.payload('notify1'), vpn, bad_notify))
        self.assertEqual(self.row('notify1'), ('paid','done',7))
        self.assertTrue(await self.run_payment('notify1', self.payload('notify1'), vpn))
        self.assertEqual(vpn.create_count, 1)

    async def test_metadata_mismatch_rejected_before_claim(self):
        vpn = FakeVpn()
        payload = self.payload('bad1')
        payload['object']['metadata']['telegram_id'] = '123'
        self.assertFalse(await self.run_payment('bad1', payload, vpn))
        self.assertEqual(vpn.create_count, 0)
        self.assertEqual(self.row('bad1'), ('pending', None, None))

    async def test_other_users_subscription_rejected(self):
        vpn = FakeVpn()
        self.assertFalse(await self.run_payment('renew1', self.payload('renew1','renew',9), vpn))
        self.assertEqual(self.row('renew1')[1], 'needs_review')
        self.assertEqual(vpn.extend_count, 0)


if __name__ == '__main__':
    unittest.main()
