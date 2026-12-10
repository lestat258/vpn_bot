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
            "/dashboard", "/analytics", "/users", "/tariffs", "/payments", "/invoices", "/refunds",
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


    def test_section_templates_preserve_actions_and_filter_paths(self):
        from payment_admin_view import load_journal
        from test_payment_admin_view import JournalTests
        JournalTests.setUp(self)
        from types import SimpleNamespace
        from jinja2 import Environment, FileSystemLoader, select_autoescape
        from admin_number_format import register_number_filters
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        register_number_filters(env)
        for section,path,title in (("payments","/payments","Оплаты"),("invoices","/invoices","Неоплаченные счета"),("refunds","/refunds","Возвраты")):
            data=load_journal(self.path,section=section)
            html=env.get_template("payments.html").render(**data,request=SimpleNamespace(url=SimpleNamespace(path=path),query_params={}),csrf="token",payment_mode="live")
            self.assertIn(title+"</h1>",html)
            self.assertIn('action="'+path+'" class="payment-filter"',html)
            self.assertIn('name="section" value="'+section+'"',html)
            self.assertIn('/export/payments?section='+section,html)
            self.assertIn('href="/payments/history"',html)
            self.assertIn('name="csrf" value="token"',html)
            self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;',html)
            self.assertNotIn('<script>alert(1)</script>',html)

    def test_key_defaults_are_explicit_and_zero_stays_distinct(self):
        from jinja2 import Environment, FileSystemLoader, select_autoescape
        from admin_number_format import register_number_filters
        env = Environment(loader=FileSystemLoader("templates"),
                          autoescape=select_autoescape())
        register_number_filters(env)
        html = env.get_template("manual_key_fields.html").render(
            csrf="test", tariffs=[(2,"Paid",120,30,50,3,1)],
            values={"days":"0", "traffic_gb":"2,5", "ip_limit":"/skip"})
        self.assertIn('value="0" required', html)
        self.assertIn('value="2,5" required', html)
        self.assertIn('value="/skip" required', html)
        self.assertEqual(html.count('data-key-term-default hidden>По тарифу'), 3)
        self.assertEqual(html.count('>Пропустить</button>'), 3)
        self.assertIn('name="tariff_id" class="form-control" required', html)
        edit = env.get_template("key_term_field.html").module.term_field(
            "days", "Срок", "0 — бессрочно", values={})
        self.assertIn('data-key-term-default hidden>Без изменений', edit)
        self.assertIn('value="/skip" required', edit)

    def test_key_enhancement_never_submits_blank_as_default(self):
        self.assertIn('const inherited=input.value==="/skip"', self.html)
        self.assertIn('input.value=inherited?"":"/skip"', self.html)
        self.assertIn('input.hidden=inherited', self.html)
        self.assertIn('status.hidden=!inherited', self.html)
        self.assertNotIn('input.disabled=inherited', self.html)



    def test_secret_status_does_not_render_saved_values(self):
        from types import SimpleNamespace
        from jinja2 import Environment, FileSystemLoader, select_autoescape
        env = Environment(loader=FileSystemLoader("templates"),
                          autoescape=select_autoescape())
        request = SimpleNamespace(url=SimpleNamespace(path="/settings"), query_params={})
        fake = "DO_NOT_RENDER_SECRET_VALUE"
        html = env.get_template("settings.html").render(
            request=request, settings={"bot_token":fake,"yookassa_secret_key":fake},
            saved_secrets={"bot_token","yookassa_secret_key"})
        self.assertNotIn(fake, html)
        self.assertEqual(html.count('class="secret-state">Сохранено'), 2)
        for key in ("bot_token","yookassa_secret_key"):
            self.assertIn(f'data-reveal-secret="secret-{key}"', html)
            self.assertIn(f'<template id="secret-{key}"><input name="{key}" type="password"', html)
        tax = env.get_template("tax_settings.html").render(
            request=request, fiscal={"legacy_flag":False}, csrf="test-csrf",
            settings={"tax_password":fake}, has_password=True)
        self.assertNotIn(fake, tax)
        self.assertIn('class="secret-state">Сохранён', tax)
        self.assertIn('name="csrf" value="test-csrf"', tax)
        self.assertIn('data-reveal-secret="secret-tax_password"', tax)

    def test_two_factor_controls_remain_conditional(self):
        from types import SimpleNamespace
        from jinja2 import Environment, FileSystemLoader, select_autoescape
        env = Environment(loader=FileSystemLoader("templates"),
                          autoescape=select_autoescape())
        request = SimpleNamespace(url=SimpleNamespace(path="/2fa"), query_params={})
        template = env.get_template("two_factor.html")
        disabled = template.render(request=request, status={"enabled":False})
        enabled = template.render(request=request, status={"enabled":True})
        self.assertIn('id="setup-section"', disabled)
        self.assertIn('id="rotate-password" type="password" autocomplete="current-password"', disabled)
        self.assertIn('id="enable-btn" onclick="enable2FA()"', disabled)
        self.assertNotIn('id="disable-section"', disabled)
        self.assertIn('id="disable-section"', enabled)
        self.assertIn('id="disable-btn" onclick="disable2FA()"', enabled)
        self.assertNotIn('id="setup-section"', enabled)
        self.assertNotIn('id="rotate-password"', enabled)
        self.assertIn('pattern="[0-9]{6}"', disabled)
        self.assertIn('pattern="[0-9]{6}"', enabled)



    def test_inbound_cards_keep_visibility_and_refresh_safety(self):
        from types import SimpleNamespace
        from jinja2 import Environment, FileSystemLoader, select_autoescape
        env = Environment(loader=FileSystemLoader("templates"),
                          autoescape=select_autoescape())
        request = SimpleNamespace(url=SimpleNamespace(path="/servers/inbounds/7"), query_params={})
        node = dict(remark="<fixture>", tag="lab", enabled=True, hidden=False,
                    clients_total=0, id=1, protocol="vless", port=443,
                    eligible=True, confirmation="Fixture confirmation", reason=None)
        hidden = dict(node, id=2, remark="Hidden", hidden=True, eligible=False,
                      clients_total=None)
        blocked = dict(node, id=3, remark="Blocked", enabled=False, eligible=False,
                       reason="Fixture reason")
        template = env.get_template("server_inbounds.html")
        args = dict(request=request, server={"id":7,"name":"Fixture panel"},
                    csrf="fixture-csrf")
        html = template.render(**args, visibility=dict(dynamic=True,revision="fixture-rev",
                              inbounds=[node,hidden,blocked]))
        self.assertIn('id="mobileMenuBar"', html)
        self.assertEqual(html.count('<details class="inbound-item">'),3)
        self.assertIn("&lt;fixture&gt;",html)
        self.assertIn("Клиентов: 0",html)
        self.assertIn("Клиентов: не подтверждено",html)
        self.assertEqual(html.count('action="/servers/inbounds/7/refresh"'),1)
        self.assertEqual(html.count('action="/servers/inbounds/7/visibility"'),2)
        self.assertEqual(html.count('name="csrf" value="fixture-csrf"'),3)
        self.assertEqual(html.count('name="revision" value="fixture-rev"'),3)
        self.assertIn('name="target" value="hide"',html)
        self.assertIn('name="target" value="show"',html)
        self.assertIn('data-confirm="Fixture confirmation"',html)
        self.assertIn("Fixture reason",html)
        inactive = template.render(**args, visibility=dict(dynamic=False,revision="fixture-rev",inbounds=[node]))
        self.assertNotIn('action="/servers/inbounds/7/refresh"',inactive)
        unavailable = template.render(**args, visibility=None)
        self.assertNotIn('action="/servers/inbounds/7/',unavailable)
        self.assertIn("Изменения заблокированы",unavailable)



    def test_desktop_styles_have_separate_breakpoints(self):
        self.assertIn("/* Desktop polish: separate from accepted phone styles. */", self.html)
        self.assertIn("@media(min-width:769px)",self.html)
        self.assertIn(".main-content .admin-form{max-width:760px}",self.html)
        self.assertIn(".sidebar .nav-link{padding-block:6px;min-height:30px}",self.html)
        self.assertIn("request.url.path.startswith('/servers/')", self.html)

    def test_sync_workspace_preserves_settings_and_reports_order(self):
        from jinja2 import Environment, FileSystemLoader, select_autoescape
        from types import SimpleNamespace
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        env.filters["sync_label"]=lambda value:value
        html=env.get_template("synchronization.html").render(
            request=SimpleNamespace(url=SimpleNamespace(path="/synchronization")),
            data=dict(config={},reports={"sync":None,"archive":None},journal=[]),
            csrf="fixture",confirmation=None)
        class Workspace(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack=[]
                self.children=[]
            def handle_starttag(self,tag,attrs):
                if tag!="div":return
                classes=dict(attrs).get("class","").split()
                if self.stack and "sync-workspace" in self.stack[-1]:
                    self.children.append(classes)
                self.stack.append(classes)
            def handle_endtag(self,tag):
                if tag=="div":self.stack.pop()
        parsed=Workspace()
        parsed.feed(html)
        self.assertEqual(len(parsed.children),3)
        self.assertIn("row",parsed.children[0])
        self.assertTrue(all("card" in c for c in parsed.children[1:]))
        self.assertIn('name="expected"',html)
        self.assertIn("Журнал операций",html)


if __name__ == "__main__":
    unittest.main()
