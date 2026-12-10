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
