import unittest
from marketing_campaigns import clean


class CampaignTextValidationTests(unittest.TestCase):
    def test_browser_newlines(self):
        for newline in ("\r\n", "\r", "\n"):
            with self.subTest(newline=repr(newline)):
                self.assertEqual(clean(" 🎄 Акция"+newline+"90 дней за 240 ₽ ",100),
                                 "🎄 Акция\n90 дней за 240 ₽")
        self.assertEqual(clean("30+30=90", 80), "30+30=90")
        self.assertEqual(clean("", 80, False), "")

    def test_invalid_controls_and_length(self):
        for value in ("a\x00b", "a\x1bb", "a\x7fb", "a\u200bb"):
            with self.subTest(value=repr(value)):
                with self.assertRaisesRegex(ValueError, "Недопустимый символ"):
                    clean(value, 80)
        with self.assertRaisesRegex(ValueError, "Превышен лимит"):
            clean("123456", 5)
        with self.assertRaisesRegex(ValueError, "не заполнено"):
            clean("  ", 80)
