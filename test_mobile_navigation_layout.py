"""Mobile navigation contract: separate toolbar and scroll area."""
import re
import unittest
from pathlib import Path
from html.parser import HTMLParser


class NavParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = {}
        self.links = []
        self.in_nav = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids[attrs["id"]] = (tag, attrs)
        if tag == "nav" and attrs.get("id") == "sidebar":
            self.in_nav = True
        if self.in_nav and tag == "a":
            self.links.append(attrs.get("href"))

    def handle_endtag(self, tag):
        if tag == "nav":
            self.in_nav = False


class MobileNavigationTests(unittest.TestCase):
    def setUp(self):
        self.html = Path("templates/base.html").read_text(encoding="utf-8")
        self.css = self.html.split("/* The toolbar owns its own grid row", 1)[1].split("</style>", 1)[0]
        self.nav = NavParser()
        self.nav.feed(self.html)

    def test_toolbar_and_scrolling_content_have_separate_rows(self):
        self.assertIn("grid-template-rows: var(--mobile-bar-height) minmax(0, 1fr)", self.html)
        toolbar = re.search(r"\.mobile-menu-bar\s*\{([^}]+)\}", self.css).group(1)
        main = re.search(r"\.main-content\s*\{([^}]+)\}", self.css).group(1)
        toggle = re.search(r"\.menu-toggle\s*\{([^}]+)\}", self.css).group(1)
        self.assertIn("grid-row: 1", toolbar)
        self.assertNotIn("position: fixed", toolbar)
        self.assertIn("grid-row: 2", main)
        self.assertIn("overflow-y: auto", main)
        self.assertIn("position: static", toggle)
        self.assertIn("min-height: 44px", toggle)
        self.assertNotIn("menuPosition", self.html)

    def test_all_navigation_routes_remain_available(self):
        self.assertEqual(self.nav.links, [
            "/dashboard", "/analytics", "/users", "/tariffs", "/payments",
            "/tax-settings", "/campaigns", "/promocodes", "/referrals",
            "/broadcast", "/bot-texts", "/settings", "/servers",
            "/synchronization", "/monitoring", "/backup",
            "/change-credentials", "/2fa", "/admin-logs",
        ])
        tag, attrs = self.nav.ids["menuToggle"]
        self.assertEqual(tag, "button")
        self.assertEqual(attrs["type"], "button")
        self.assertEqual(attrs["aria-controls"], "sidebar")
        self.assertEqual(attrs["aria-expanded"], "false")
        self.assertEqual(self.nav.ids["mainContent"][0], "main")

    def test_drawer_boundaries_and_accessibility(self):
        self.assertIn("top: var(--mobile-bar-height)", self.css)
        self.assertIn("sidebar.inert = mobileMenu.matches && !open", self.html)
        self.assertIn("mainContent.inert = open", self.html)
        self.assertIn("menuToggle.setAttribute('aria-expanded', String(open))", self.html)
        self.assertIn("e.key === 'Escape'", self.html)
        self.assertIn("backdrop.addEventListener('click'", self.html)
        self.assertIn('window.addEventListener(\'pageshow\'', self.html)
        self.assertIn('{% include "admin_theme_control.html" %}', self.html)
        self.assertIn('{% include "admin_focus_policy.html" %}', self.html)


if __name__ == "__main__":
    unittest.main()
