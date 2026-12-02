"""Preview and confirmation of administrative grants; no automatic replay."""
from contextlib import closing
import sqlite3
from manual_key_terms import admin_tariff, parse_term
from admin_broadcast import Previews


def prepare(path, owner, tariff_id, days, traffic, ip):
    with closing(sqlite3.connect(path)) as db:
        if not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",
                          (owner,)).fetchone():
            raise ValueError("Пользователь не найден или заблокирован")
        tariff = admin_tariff(db, tariff_id)
        if not tariff:
            raise ValueError("Тариф недоступен для ручной выдачи")
        values = (parse_term(days, tariff[3], "days"),
                  parse_term(traffic, tariff[4], "traffic"),
                  parse_term(ip, tariff[5], "ip"))
        return owner, tuple(tariff), values


class IssuePreviews:
    def __init__(self, *, store=None):
        self.store = store if store is not None else Previews()

    def csrf(self, session):
        return self.store.csrf(session)

    def check(self, session, token):
        return self.store.check(session, token)

    def create(self, session, plan):
        return self.store.create(session, plan, None, None, None)

    def take(self, session, token, owner):
        plan, _, _, _ = self.store.take(session, token)
        if plan[0] != owner:
            raise ValueError("Получатель изменился. Создайте новый предпросмотр.")
        return plan


def revalidate(path, plan):
    owner, tariff, values = plan
    if prepare(path, owner, tariff[0], *values) != plan:
        raise ValueError("Тариф или получатель изменился. Повторите выдачу.")
    return owner, tariff[0], values


async def issue(path, plan, vpn):
    owner, tariff_id, (days, traffic, ip) = revalidate(path, plan)
    return await vpn.create_subscription(telegram_id=owner, tariff_id=tariff_id,
        days=days, traffic_gb=traffic, ip_limit=ip,
        allow_additional_key=True, manual_issue=True)
