import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import parse_qs,urlsplit
from broadcast_personalization import values,render,recipient_content
from broadcast_content import validate_button,deliver_content
from admin_broadcast import validate_message
from broadcast_queue import repeat_content,ensure_schema,finish


class PersonalizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_per_recipient_button_and_message(self):
        bot=AsyncMock()
        bot.me.return_value.username="test_vpn_bot"
        for uid in (123,456):
            await deliver_content(bot,uid,"<b>{referral_link}</b>",None,("Поделиться","{referral_share}"))
            kwargs=bot.send_message.await_args.kwargs
            link=f"https://t.me/test_vpn_bot?start=ref_{uid}"
            self.assertEqual(kwargs["text"],f"<b>{link}</b>")
            url=kwargs["reply_markup"].inline_keyboard[0][0].url
            self.assertEqual(parse_qs(urlsplit(url).query)["url"],[link])
            self.assertNotIn("+",url)
            self.assertIn("%20",url)

    def test_stats_and_validation(self):
        mapping=values("test_vpn_bot",123,{"centidays":350,"current":(1,"",10),"invited":2})
        self.assertEqual(render("{referral_percent} {referral_days} {referral_count}",None,mapping)[0],"10% 3,5 2")
        self.assertEqual(validate_button("Поделиться","{referral_share}")[1],"{referral_share}")
        for url in ("{referral_percent}","https://example.com/{referral_link}","{referral_unknown}"):
            with self.assertRaises(ValueError):
                validate_button("Кнопка",url)
        with self.assertRaises(ValueError):
            validate_message("{referral_unknown}")
        with self.assertRaises(ValueError):
            validate_message("a"*1000+"{referral_link}",photo=True)

    def test_history_retained_and_legacy_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            path=str(Path(d)/"data.db")
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE broadcasts(id INTEGER PRIMARY KEY,message TEXT,filter TEXT,status TEXT,total_sent INTEGER,sent_at TEXT)")
                ensure_schema(db)
                db.execute("INSERT INTO broadcasts VALUES(1,'[Фото] hi','active','sending',0,NULL)")
                db.execute("INSERT INTO broadcast_queue_v23(broadcast_id,due_at,audience_ids,photo,button_json,message,kind,created_at) VALUES(1,1,'',?,?,'{referral_link}','active',1)",(b"image",'["Share","{referral_share}"]'))
                db.execute("INSERT INTO broadcast_delivery_stats VALUES(1,1,0)")
                db.execute("INSERT INTO broadcast_recipients_v23 VALUES(1,123,'sent',NULL,1)")
                db.execute("INSERT INTO broadcasts VALUES(2,'[Фото] old','all','sent',1,NULL)")
                db.execute("INSERT INTO broadcasts VALUES(3,'pending','all','pending',0,NULL)")
            finish(path,1,2)
            result=repeat_content(path,1)
            self.assertEqual((result["message"],result["photo"],result["button"]),("{referral_link}",b"image",("Share","{referral_share}")))
            self.assertFalse(result["legacy"])
            self.assertEqual(repeat_content(path,2)["message"],"old")
            self.assertTrue(repeat_content(path,2)["legacy"])
            with self.assertRaises(ValueError):
                repeat_content(path,3)
