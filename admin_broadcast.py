"""Read-only audience selection and one-use broadcast confirmation."""
import hashlib
import hmac
import json
import secrets
import time
from html.parser import HTMLParser
from customer_texts import html_length
from broadcast_personalization import used_tags, render, example_values

AUDIENCES = {
    "active": "С активной подпиской",
    "all": "Все незаблокированные",
    "expired": "Истёкшая подписка, нет действующей",
    "lost": "Ранее платили, сейчас без подписки",
    "lost_no_refunds": "Ранее платили, сейчас без ключа (без известных возвратов)",
    "paid": "Ранее оплачивали подписку",
    "never": "Нет оплаченных заказов",
    "inactive": "Без действующей подписки",
    "ending": "Ключ истекает в ближайшие 3 дня",
    "referral": "Приглашённые пользователи",
    "individual": "По Telegram ID",
}
MAX_RECIPIENTS = 10000

def select_audience(db, kind, ids=""):
    if kind not in AUDIENCES:
        raise ValueError("Неизвестный фильтр")
    if kind=="lost_no_refunds":
        from business_control import customer_rows
        from itertools import islice
        result=tuple(owner for owner,_ in islice(customer_rows(db,True),MAX_RECIPIENTS+1))
        if len(result)>MAX_RECIPIENTS:
            raise ValueError("Слишком много получателей для одной рассылки")
        return result
    clauses = {
        "active": "active",
        "all": "1",
        "expired": "NOT active AND expired",
        "lost": "NOT active AND paid",
        "paid": "paid",
        "never": "NOT paid",
        "inactive": "NOT active",
        "ending": "ending",
        "referral": "referrer_id>0 AND referrer_id<>telegram_id",
        "individual": "1",
    }
    args = []
    where = clauses[kind]
    if kind == "individual":
        parts = ids.replace(",", " ").split()
        if not parts or len(parts)>100 or any(not p.isascii() or not p.isdigit() or len(p)>19 or not 0<int(p)<2**63 for p in parts):
            raise ValueError("Укажите до 100 корректных Telegram ID")
        args = sorted(set(map(int,parts)))
        where = "telegram_id IN (" + ",".join("?" for _ in args) + ")"
    query = """
    WITH keys AS (
        SELECT telegram_id,
            MAX(CASE WHEN is_active=1 AND (end_date='' OR datetime(end_date)>datetime('now')) THEN 1 ELSE 0 END) active,
            MAX(CASE WHEN datetime(end_date)<=datetime('now') THEN 1 ELSE 0 END) expired,
            MAX(CASE WHEN is_active=1 AND datetime(end_date)>datetime('now')
                 AND datetime(end_date)<=datetime('now','+3 days') THEN 1 ELSE 0 END) ending
        FROM subscriptions GROUP BY telegram_id
    ), audience AS (
        SELECT u.telegram_id,u.referrer_id,
            COALESCE(k.active,0) active,COALESCE(k.expired,0) expired,COALESCE(k.ending,0) ending,
            EXISTS(SELECT 1 FROM payments p WHERE p.telegram_id=u.telegram_id
                AND p.status='paid' AND p.tariff_id>0 AND p.amount_rub>0) paid
        FROM users u LEFT JOIN keys k USING(telegram_id)
        WHERE u.is_blocked=0
    )
    SELECT telegram_id FROM audience WHERE """ + where + " ORDER BY telegram_id LIMIT 10001"
    result = tuple(r[0] for r in db.execute(query,args))
    if len(result)>MAX_RECIPIENTS:
        raise ValueError("Слишком много получателей для одной рассылки")
    return result

class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts=[]
    def handle_data(self,value):
        self.parts.append(value)

def validate_message(message, *, photo=False):
    if photo and isinstance(message,str) and not message.strip():
        return ""
    if not isinstance(message,str) or not message.strip() or len(message)>12000:
        raise ValueError("Введите текст сообщения")
    limit=1024 if photo else 4096
    tags=used_tags(message)
    longest=render(message,None,example_values(longest=True))[0] if tags else message
    if not 1<=html_length(longest)<=limit:
        raise ValueError(f"Сообщение должно содержать от 1 до {limit} символов")
    p=PlainText()
    p.feed(render(message,None,example_values())[0] if tags else message)
    p.close()
    return "".join(p.parts)

class Previews:
    """One outstanding preview per session; not reusable after confirmation."""
    def __init__(self, clock=time.monotonic, max_entries=100):
        self.clock=clock
        self.max_entries=max_entries
        self.entries={}
        self.secret=secrets.token_bytes(32)
    def csrf(self,session):
        return hmac.digest(self.secret,session.encode(),"sha256").hex()
    def check(self,session,token):
        return hmac.compare_digest(self.csrf(session),str(token))
    def create(self,session,message,kind,ids,recipients):
        now=self.clock()
        self.entries={s:v for s,v in self.entries.items() if v[0]>now}
        if len(self.entries)>=self.max_entries and session not in self.entries:
            raise ValueError("Слишком много предпросмотров")
        token=secrets.token_urlsafe(32)
        self.entries[session]=(now+300,token,message,kind,ids,recipients)
        return token
    def peek(self,session,token):
        v=self.entries.get(session)
        if not v or v[0]<=self.clock() or not hmac.compare_digest(v[1],str(token)):
            raise ValueError("Предпросмотр устарел. Создайте новый.")
        return v[2:]
    def take(self,session,token):
        value=self.peek(session,token)
        del self.entries[session]
        return value
