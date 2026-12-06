"""Static checks for shared admin page focus policy."""
import re
import unittest
from pathlib import Path

class AdminFocusPolicyTests(unittest.TestCase):
    def test_all_current_templates_avoid_autofocus_attribute(self):
        for path in Path("templates").glob("*.html"):
            with self.subTest(template=path.name):
                self.assertIsNone(re.search(r"<(?:input|textarea|select)\b[^>]*\bautofocus(?:\s|=|/?>)", path.read_text(), re.I))

    def test_shared_policy_on_admin_pages_and_login(self):
        for name in ("base.html","login.html"):
            html=Path("templates",name).read_text()
            self.assertEqual(html.count('{% include "admin_focus_policy.html" %}'),1)
            self.assertLess(html.index('{% include "admin_focus_policy.html" %}'),html.index("</head>"))
        policy=Path("templates/admin_focus_policy.html").read_text()
        for event in ("pagehide","pageshow","pointerdown","keydown"):
            self.assertIn('"'+event+'"',policy)
        self.assertIn('document.addEventListener("focus"', policy)
        self.assertIn("el===allowed || tab || command",policy)
        self.assertIn("el.blur()",policy)
        self.assertIn("event.isTrusted",policy)
        self.assertIn("el.readOnly=true",policy)

    def test_search_fields_guarded_without_disabling_native_login(self):
        for name in ("users.html","referrals.html","payments.html"):
            with self.subTest(page=name):
                html=Path("templates",name).read_text()
                self.assertIn('data-auto-filter autocomplete="off"',html)
                self.assertRegex(html,r'data-filter-search[^>]+autocomplete="off"[^>]*><script>document\.currentScript\.previousElementSibling\.readOnly=true;</script>')
        login=Path("templates/login.html").read_text()
        self.assertIn('autocomplete="username"',login)
        self.assertIn('autocomplete="current-password"',login)
