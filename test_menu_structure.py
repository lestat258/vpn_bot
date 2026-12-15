import unittest
from unittest.mock import patch,Mock,AsyncMock
from types import SimpleNamespace
from html import escape
from aiogram import types
from test_renewal_checkout import load_functions
from bot_icons import decorate_html,ICONS


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


class MenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_root_and_group_routes(self):
        env=load_functions("keyboards/keyboards.py",{"get_admin_keyboard"},dict(
            InlineKeyboardButton=types.InlineKeyboardButton,InlineKeyboardMarkup=types.InlineKeyboardMarkup))
        self.assertEqual(callbacks(env["get_admin_keyboard"]()),[
            "admin_users","admin_section_keys","admin_broadcast_promo","bc23_start","admin_section_service",
            "admin_settings_menu","back_to_main"])
        render=AsyncMock()
        env=load_functions("handlers/admin.py",{"admin_group_menu"},dict(types=types,ADMIN_ID=42,
            private_admin=lambda c,a:c.from_user.id==a,callback_is_current=lambda c:True,render_screen=render))
        cb=SimpleNamespace(data="admin_section_keys",from_user=SimpleNamespace(id=42),message=object(),answer=AsyncMock())
        for data,expected in (
            ("admin_section_keys",["admin_sync_menu","admin_servers_menu","admin_back_to_menu"]),
            ("admin_section_service",["admin_check_updates","admin_backup_menu","admin_stats","admin_back_to_menu"])):
            cb.data=data
            await env["admin_group_menu"](cb)
            self.assertEqual(callbacks(render.await_args.kwargs["reply_markup"]),expected)
        render.reset_mock()
        cb.from_user.id=43
        await env["admin_group_menu"](cb)
        render.assert_not_awaited()

    def test_promo_order_and_conditional_invoice(self):
        env=load_functions("handlers/profile.py",{"promo_menu_content"},dict(types=types,DB_PATH="unused",escape=escape))
        fake=Mock()
        fake.get_user_promocodes.return_value=[]
        with patch("trigger_manager.trigger_manager",fake),patch("promo_reservations.manual_discount_status",return_value=None),\
             patch("customer_texts.render",return_value="test"),patch("promo_reservations.open_reservation") as pending,\
             patch("promo_reservations.archive_info") as archived,\
             patch("marketing_checkout.open_claim") as campaign:
            for p,a,expected in ((None,None,False),({"id":1},None,True),({"id":1},{"archived":True},True)):
                pending.return_value=p
                archived.return_value=a
                campaign.return_value=None
                _,kb=env["promo_menu_content"](42)
                wanted=["my_promocodes","profile_promocode"]+(["promo_pending"] if expected else [])+["back_to_profile"]
                self.assertEqual(callbacks(kb),wanted)
                if a:
                    self.assertIn("Отложенный",kb.inline_keyboard[2][0].text)
            pending.return_value=None
            campaign.return_value={"id":1}
            _,kb=env["promo_menu_content"](42)
            self.assertEqual(callbacks(kb),["my_promocodes","profile_promocode","campaign_check","back_to_profile"])

    def test_old_color_glyphs_use_same_pack(self):
        for glyph,kind in (("📭","archive"),("💡","info"),("🟢","check"),("🔴","cancel")):
            out=decorate_html(glyph+" <b>Тест</b>")
            self.assertIn(ICONS[kind],out)
            self.assertEqual(decorate_html(out),out)
