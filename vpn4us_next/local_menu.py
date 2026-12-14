"""Private test console. No subscription tokens or panel credentials in buttons."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from vpn4us_next import panels
from vpn4us_next.registry import grant, rights
from vpn4us_next.setup_profile import preview_new_setup
from vpn4us_next.vault import now, require


def stamp(ms):
    if not ms:
        return "нет"
    return datetime.fromtimestamp(ms / 1000, timezone.utc).astimezone(
        ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M МСК")


def render(v, owner, action):
    d = v.data
    p = preview_new_setup(d["profile"])
    require(d["phase"] == "active" and d["backend"] == "xui-local" and owner == p.admin_id)
    buttons = []

    def button(label, data):
        buttons.append([dict(text=label, callback_data=data)])

    at = now()
    lines = ["VPN4US 2.0 · Локальная проверка", ""]
    if action.startswith("issue:"):
        tariff = next(t for t in p.tariffs if t.tariff_id == action[6:])
        require(not tariff.price_kopecks)
        sid, url = grant(v, f"free-{owner}-{tariff.tariff_id}", owner, tariff.tariff_id, 0)
        if url:
            lines.append("Тестовая подписка создана.")
            panels.sync(v)
        else:
            lines.append("Эта подписка уже выдавалась.")
        action = "mine"
    if action == "health":
        pending = sum(op["state"] != "verified" for op in d["operations"].values())
        active = [r for s, r in d["rows"].items() if rights(s, r).effective(at)]
        verified = sum(ready(r, at) for r in active)
        lines.extend([f"Подписок на стенде — {len(d['rows'])}",
                      f"Активных — {len(active)}",
                      f"Подтверждённых маршрутов — {verified} из {sum(len(r['routes']) for r in active)}",
                      f"Операций на проверке — {pending}", f"Резервная копия — {stamp(d['last_backup'])}"])
        button("Обновить", "health")
    elif action == "mine":
        mine = [(s,r) for s,r in d["rows"].items() if r["owner"] == owner]
        if not mine:
            lines.append("У вас пока нет тестовых подписок.")
        for n, (sid, row) in enumerate(mine[:10], 1):
            effective = rights(sid, row).effective(at)
            count = ready(row, at) if effective else 0
            status = "неактивна" if not effective else "готова" if count == len(row["routes"]) else "на проверке"
            lines.extend(["", f"Подписка №{n} · {status}", f"До {stamp(row['end'])}",
                          f"Маршруты — {count} из {len(row['routes'])}",
                          f"Трафик — {row['used'] / 2**20:.1f} МиБ из {row['limit'] / 2**20:g} МиБ"
                          if row["limit"] else "Трафик без ограничения"])
        button("Обновить", "mine")
    else:
        lines.extend(["Здесь можно проверить выдачу подписки и состояние панели.",
                      "Оплата отключена. Маршруты доступны только на сервере."])
        for t in p.tariffs[:8]:
            if not t.price_kopecks and f"free-{owner}-{t.tariff_id}" not in d["ledger"]:
                code = "issue:" + t.tariff_id
                if len(code.encode()) <= 64:
                    button(f"Создать подписку · {t.duration_days} дн.", code)
        button("Мои подписки", "mine")
        button("Состояние стенда", "health")
    if action in ("health", "mine"):
        button("Главное меню", "home")
    return dict(text="\n".join(lines), reply_markup={"inline_keyboard": buttons})


def ready(row, at):
    if not row["quota_known"] or (row["limit"] and row["used"] >= row["limit"]):
        return 0
    return sum(x["until"] > at and x["rev"] == row["rev"] for x in row["proof"].values())
