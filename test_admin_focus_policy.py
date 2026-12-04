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
            self.assertIn('{% include "admin_focus_policy.html" %}', Path("templates",name).read_text())
        policy=Path("templates/admin_focus_policy.html").read_text()
        for event in ("pagehide","pageshow","pointerdown","keydown"):
            self.assertIn('"'+event+'"',policy)
        self.assertIn("if(!interacted) blurEditable()", policy)
        self.assertIn("active.blur()", policy)
