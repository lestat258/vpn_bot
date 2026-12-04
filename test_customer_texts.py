"""Offline coverage for message editing, storage, safe rendering and notification navigation."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock
from bot_text_defaults import DEFAULT_TEXTS,CUSTOM_TEXTS
from customer_texts import (render,validate,variables,editor_groups,Fragment,FRAGMENTS,html_length)

class Templates(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"data.db"
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")

    def store(self,key,value):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)",(key,value))

    def test_all_defaults_are_valid_and_registry_covers_all_fields(self):
        self.assertEqual(set(DEFAULT_TEXTS),{i["key"] for group in editor_groups().values() for i in group})
        for key,value in DEFAULT_TEXTS.items():
            with self.subTest(key=key):
                self.assertEqual(validate(key,value),value)
                values={name:Fragment("<b>DEMO</b>") if name in FRAGMENTS else "<&>" for name in variables(key)}
                output=render(self.path,key,**values)
                self.assertGreater(html_length(output),0)
                self.assertFalse(any("{"+name+"}" in output for name in variables(key)))

    def test_escaped_runtime_values_and_immediate_changes(self):
        key="text_profile"
        fields=dict(name="<A&B>",created_date="01.12.2026",invited=4,balance="120,00",active_keys=1,total_keys=1)
        self.store(key,DEFAULT_TEXTS[key].replace("Ваш профиль","Моя страница"))
        self.assertIn("Моя страница",render(self.path,key,**fields))
        self.assertIn("&lt;A&amp;B&gt;",render(self.path,key,**fields))
        self.store(key,DEFAULT_TEXTS[key].replace("Ваш профиль","Новый профиль"))
        self.assertIn("Новый профиль",render(self.path,key,**fields))
        self.assertIn("Ваш профиль",render(self.path,key,use_default=True,**fields))

    def test_missing_unknown_duplicate_and_html_injection_are_rejected(self):
        key="text_paid_connection"
        for value in ("Привет","{subscription_url} {unknown}","{subscription_url} {subscription_url}",
                      "<script>{subscription_url}</script>","<b>{subscription_url}",
                      '<a href="{subscription_url}">Ключ</a>',
                      '<a href="javascript:alert(1)">Нажмите</a>{subscription_url}',
                      "<code><b>{subscription_url}</b></code>",
                      "{subscription_url} & broken"):
            with self.subTest(value=value),self.assertRaises(ValueError):
                validate(key,value)
        self.assertEqual(validate(key,"<code>{subscription_url}</code>"),"<code>{subscription_url}</code>")

    def test_system_fragment_cannot_be_wrapped(self):
        key="text_paid_key"
        for text in ("<code>Ключ: {connection_block}</code>","<b>Ссылка: {connection_block}</b>"):
            with self.assertRaises(ValueError):
                validate(key,DEFAULT_TEXTS[key].replace("{connection_block}",text))

    def test_invalid_stored_text_falls_back_and_never_uses_unknown_link(self):
        self.store("text_paid_connection","<script>{subscription_url}</script>")
        result=render(self.path,"text_paid_connection",subscription_url="https://example.invalid/sub?a=1&b=2")
        self.assertIn("<code>https://example.invalid/sub?a=1&amp;b=2</code>",result)
        self.assertNotIn("<script>",result)

    def test_referral_notification_reads_same_transaction(self):
        from referral_notifications import message
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("INSERT INTO settings VALUES(?,?)",("text_referral_promotion","Новый статус: {level} / {rate}%"))
            output=message("Партнёр",20,300,"renew",True,1893456000000,db=db)
            self.assertIn("Новый статус: Партнёр / 20%",output)
            self.assertIn("+3 бонусных",output)

    def test_legacy_renew_template_uses_compact_name_without_tariff(self):
        self.store("text_renew_tariff","🔑 Ключ №{key_id}: {key_name} ({status} {end_date})")
        self.assertIn("Ключ: example · до 04.03.2027",render(self.path,"text_renew_tariff",key_id="example",status="до",end_date="04.03.2027"))

    def test_expiry_custom_body_retains_navigation_prefix_and_data(self):
        from expiry_reminders import message,renewal_keyboard
        from callback_navigation import notice_button
        self.store("text_expiry_2","Ключ {key_id}: {tariff}. До {end_date}. Продли доступ!")
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("CREATE TABLE subscriptions(id INTEGER,telegram_id INTEGER,xui_email TEXT)")
            db.execute("INSERT INTO subscriptions VALUES(7,42,'user<&>'),(8,43,'other')")
        body=message((7,42,"2026-12-03T00:00:00","Тариф<&>"),2,self.path)
        self.assertTrue(body.startswith("🔔 <b>До окончания подписки 2 дня</b>"))
        self.assertIn("Ключ user&lt;&amp;&gt;: Тариф&lt;&amp;&gt;",body)
        self.assertNotIn("other",message((8,42,"2026-12-03T00:00:00","Тариф"),2,self.path))
        self.assertIn("03.12.2026",body)
        msg=SimpleNamespace(text="🔔 До окончания подписки 2 дня\n\nКлюч 7",reply_markup=renewal_keyboard())
        self.assertTrue(notice_button(msg,"expiry_renew_select"))

    def test_editor_shows_each_key_and_escapes_stored_html(self):
        from jinja2 import Environment,FileSystemLoader,select_autoescape
        from admin_number_format import register_number_filters
        from date_display import display_date
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        register_number_filters(env)
        env.filters["display_date"]=display_date
        settings=dict(DEFAULT_TEXTS)
        settings["text_paid_key"]="<script>alert(1)</script>"
        page=env.get_template("bot_texts.html").render(settings=settings,defaults=DEFAULT_TEXTS,
            groups=editor_groups(),csrf="demo",request=SimpleNamespace(query_params={},url=SimpleNamespace(path='/bot-texts')))
        for key in DEFAULT_TEXTS:
            self.assertIn('name="'+key+'"',page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;",page)
        self.assertIn("{subscription_url}",page)
        self.assertIn("Заголовок добавляется автоматически",page)

    def test_atomic_save_rejects_all_if_one_template_invalid(self):
        from test_renewal_checkout import load_functions
        import asyncio
        import hmac
        from fastapi import Request
        from fastapi.responses import HTMLResponse,RedirectResponse
        template=Mock()
        req=SimpleNamespace(form=AsyncMock(return_value={"csrf":"token",
             "text_faq":"<b>Новый FAQ</b>","text_paid_key":"Нет ссылки"}))
        def stored():
            with closing(sqlite3.connect(self.path)) as db:
                return dict(db.execute("SELECT key,value FROM settings"))
        env=load_functions("admin_modules/settings.py",{"save_bot_texts"},dict(Request=Request,
            check_auth=lambda r:True,hmac=hmac,activation_token=lambda r:"token",
            HTMLResponse=HTMLResponse,RedirectResponse=RedirectResponse,templates=template,
            DB_PATH=self.path,sqlite3=sqlite3,get_all_settings=stored,log_admin_action=Mock()))
        asyncio.run(env["save_bot_texts"](req))
        self.assertEqual(stored(),{})
        self.assertEqual(template.TemplateResponse.call_args.kwargs["status_code"],400)
        req.form.return_value["text_paid_key"]=DEFAULT_TEXTS["text_paid_key"].replace("Ваш VPN-ключ!","Готово!")
        response=asyncio.run(env["save_bot_texts"](req))
        self.assertEqual(response.status_code,302)
        self.assertEqual(set(stored()),{"text_faq","text_paid_key"})

class EmojiStyleTests(unittest.TestCase):
    def test_normalizes_known_labels_without_changing_markup_variables_or_code(self):
        from bot_emoji_style import normalize_template
        raw='💳 <b>Баланс:</b> {balance} ₽\n🔙 Назад\n🍏 iOS\n<a href="https://example.org/🍏%20">🍏 iOS</a>\n<code>🔙 Назад</code>'
        out=normalize_template(raw)
        self.assertIn('💰 <b>Баланс:</b> {balance}',out)
        self.assertIn('⬅️ Назад',out)
        self.assertIn('🍎 iOS',out)
        self.assertIn('href="https://example.org/🍏%20"',out)
        self.assertIn('<code>🔙 Назад</code>',out)
        self.assertEqual(normalize_template(out),out)
    def test_main_menu_legacy_aliases(self):
        from screen_navigation import MENU_COMMANDS
        for label in ('💳 Купить ключ','📋 Купить ключ','⚙️ Админ-панель','🔧 Админ-панель'):
            self.assertIn(label,MENU_COMMANDS)

if __name__=="__main__":
    unittest.main()
