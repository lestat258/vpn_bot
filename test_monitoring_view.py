import unittest
from monitoring_view import project

def state(key,label,value,checked=100,active=False):
    return dict(key=key,label=label,value=value,checked_at=checked,active=active)

def view(rows,events=(),now=110):
    return project(dict(states=rows,events=events,heartbeat=100,fresh=True),now)

class MonitorViewTests(unittest.TestCase):
    def test_group_by_identity_and_service_names(self):
        rows=[state("cpu","CPU сервера админки","5.0%"),
              state("watchdog:service:vpn-bot","Служба · vpn-bot","Работает"),
              state("panel:1","API 3x-ui · Same","API доступен"),
              state("node:1:cpu","CPU · Same","10.0%"),
              state("panel:2","API 3x-ui · Same","API доступен"),
              state("panel:1:linked:3","Статус ноды · Same · через Same","API доступен"),
              state("node:1:linked:3:memory","Память · Same · через Same","20.0%")]
        data=view(rows)
        self.assertEqual(len(data["groups"]),5)
        self.assertEqual(data["groups"][1]["rows"][0]["name"],"Telegram-бот")
        self.assertEqual(len(data["groups"][2]["rows"]),2)
        self.assertEqual(data["uncertain"],0)

    def test_stale_unknown_and_open_incident(self):
        rows=[state("cpu","CPU сервера админки","5.0%",checked=1,active=True),
              state("node:1:disk","Диск · Panel","Нет данных",checked=200),
              state("panel:1","API 3x-ui · Panel","Не подтверждён",checked=300)]
        data=view(rows,now=310)
        self.assertEqual(data["incidents"],1)
        self.assertEqual(data["uncertain"],2)
        self.assertEqual(data["attention"],1)
        local=data["groups"][0]["rows"][0]
        self.assertIsNone(local["percent"])
        self.assertEqual(local["previous"],"5.0%")
        self.assertEqual(local["value"],"Нет свежих данных")
        self.assertEqual(local["tone"],"danger")

    def test_render_without_javascript_and_escape(self):
        from jinja2 import Environment, FileSystemLoader, select_autoescape
        from admin_number_format import register_number_filters
        from date_display import display_date
        from types import SimpleNamespace
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        register_number_filters(env)
        env.filters["display_date"]=display_date
        name="<script>alert(1)</script>"
        data=view([state("panel:1","API 3x-ui · "+name,"Не проверен")],
            [dict(key="watchdog:service:vpn-webhook",label="Служба · vpn-webhook",
                kind="opened",value="Не работает",occurred_at=100,delivery="unconfirmed")])
        html=env.get_template("monitoring.html").render(request=SimpleNamespace(url=SimpleNamespace(path="/monitoring")),**data)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;",html)
        self.assertNotIn(name,html)
        self.assertIn("Платежи и фоновые задачи",html)
        self.assertIn("Доставка не подтверждена",html)
        self.assertNotIn("data-monitor-row",html)


    def test_notice_uses_same_names_and_escapes(self):
        from monitoring_view import notice_message
        message=notice_message(dict(key="watchdog:service:vpn-bot",
            label="Служба · vpn-bot",kind="opened",value="<bad>",occurred_at=100))
        self.assertIn("Telegram-бот",message)
        self.assertIn("Проблема",message)
        self.assertIn("&lt;bad&gt;",message)
        self.assertNotIn("<bad>",message)
        self.assertIn("МСК",message)
        self.assertNotIn("vpn-bot",message)

    def test_server_actions_and_translated_status(self):
        from jinja2 import Environment,FileSystemLoader,select_autoescape
        from types import SimpleNamespace
        from admin_number_format import register_number_filters
        from date_display import display_date
        from server_telemetry import time_label,metric_label,traffic_label
        env=Environment(loader=FileSystemLoader("templates"),autoescape=select_autoescape())
        register_number_filters(env)
        env.filters.update(display_date=display_date,telemetry_time=time_label,telemetry_metric=metric_label,telemetry_traffic=traffic_label)
        html=env.get_template("servers.html").render(
            request=SimpleNamespace(url=SimpleNamespace(path="/servers"),query_params={"checked":"1","status":"completed"}),
            servers=[(1,"<script>alert(1)</script>","https://example.invalid","configured",1)],
            telemetry=[],server_csrf="example-csrf")
        for path in ("/servers/check/1","/servers/delete/1","/servers/edit/1","/servers/inbounds/1"):
            self.assertIn(path,html)
        self.assertEqual(html.count('name="csrf" value="example-csrf"'),2)
        self.assertIn("Запрос телеметрии завершён",html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;",html)
        self.assertNotIn("<script>alert(1)</script>",html)
        self.assertNotIn("См. карточку выше",html)


    def test_shared_heading_keeps_telegram_html_safe(self):
        from admin_notice_format import heading
        self.assertEqual(heading("<&>", "warning"),"<b>VPN4US Admin — ⚠️ &lt;&amp;&gt;</b>")
        self.assertIn("✅",heading("Новая покупка","success"))
        self.assertIn("ℹ️",heading("Информация"))

    def test_synchronization_tables_use_mobile_records(self):
        from pathlib import Path
        html=Path("templates/synchronization.html").read_text(encoding="utf-8")
        from html.parser import HTMLParser
        class Tables(HTMLParser):
            def __init__(self):
                super().__init__()
                self.tables=[]
            def handle_starttag(self,tag,attrs):
                if tag=="table":
                    self.tables.append(set(dict(attrs).get("class","").split()))
        parsed=Tables()
        parsed.feed(html)
        self.assertEqual(len(parsed.tables),2)
        for classes in parsed.tables:
            self.assertTrue({"table","mobile-records"} <= classes)
        self.assertEqual(sum("sync-journal" in classes for classes in parsed.tables),1)
        for label in ("Ключ","Статус","Операция","Время UTC"):
            self.assertIn(f'data-label="{label}"',html)

    def test_synchronization_settings_keep_form_contract(self):
        from pathlib import Path
        html=Path("templates/synchronization.html").read_text(encoding="utf-8")
        for action in ("scan_sync","push","settings"):
            self.assertIn(f'name="action" value="{action}"',html)
        self.assertIn('action="/synchronization/confirm"',html)
        self.assertIn('name="expected"',html)
        self.assertEqual(html.count('for="sync-{{ k }}"'),2)
        self.assertIn('<select id="sync-{{ k }}" class="form-control" name="{{ k }}">',html)
        self.assertIn('<input id="sync-{{ k }}" class="form-control" type="number" name="{{ k }}"',html)
        self.assertIn('min="{{ lo }}" max="{{ hi }}"',html)
