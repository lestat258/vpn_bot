import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch
from html import escape
from datetime import datetime
from aiogram import types
from subscription_renewal import expiry_presentation
from test_renewal_checkout import load_functions

class BalanceScreenTests(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_expiry_formats_and_unlimited(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"db"
            with sqlite3.connect(path) as db:
                db.executescript("""
                    CREATE TABLE subscriptions(id,telegram_id,tariff_id,end_date,auto_renew,is_active);
                    CREATE TABLE tariffs(id,name,price_rub);
                    INSERT INTO tariffs VALUES(1,'Aware',150),(2,'Naive',150),(3,'Unlimited',0),(4,'Expired',150);
                    INSERT INTO subscriptions VALUES(1,42,1,'2099-01-01T10:00:00+00:00',1,1),
                    (2,42,2,'2099-01-01T10:00:00',0,1),(3,42,3,'',0,1),(4,42,4,'2000-01-01',0,1);
                """)
            renderer=AsyncMock()
            callback=SimpleNamespace(from_user=SimpleNamespace(id=42),message=object(),answer=AsyncMock())
            env=load_functions("handlers/profile.py",{"balance_auto_renew_menu"},
                dict(DB_PATH=path,sqlite3=sqlite3,types=types,datetime=datetime,escape=escape,
                     get_user_balance=lambda _:10,expiry_presentation=expiry_presentation,render_screen=renderer))
            with patch("customer_texts.render",side_effect=lambda path,key,**kw:str(kw["subscriptions"])):
                await env["balance_auto_renew_menu"](callback)
            text=renderer.await_args.args[1]
            self.assertIn("Автопродление:",text)
            for label in ("Aware","Naive","Unlimited","Expired"):
                self.assertNotIn(label,text)
            callback.answer.assert_awaited_once()
