"""Read-only local payment journal for the authenticated admin page."""
import re
from datetime import datetime, timezone, timedelta
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

from admin_list_filters import fold, normalize_month, normalize_page, normalize_search
from payment_origin import native_sql
from admin_date_range import date_range, PERIODS

PAGE_SIZE = 50
FILTERS = {
    "all": "Все", "new": "Новые", "paid": "Оплаченные до возвратов",
    "no_refund": "Оплачены без возвратов", "pending": "Ожидают", "canceled": "Отменённые",
    "returned": "Возвращённые полностью", "refund": "Все возвраты", "review": "Требуют сверки",
    "historical": "Исторические", "trial": "Пробные доступы",
}
NEW = "__NATIVE_PAYMENT_PREDICATE__"
REVIEW = """(j.vpn_state IN ('needs_review','processing')
 OR j.tax_state IN ('needs_review','processing')
 OR j.refund_state IN ('partial_review','full_review','full_processing'))"""
REFUND = "(j.refund_state IS NOT NULL AND j.refund_state <> 'none')"
WHERE = {
    "all": "1", "new": "is_new=1", "historical": "is_new=0 AND is_trial=0",
    "trial": "is_trial=1",
    "paid": "status='paid' AND amount_rub>0",
    "no_refund": "status='paid' AND amount_rub>0 AND COALESCE(refund_state,'none')='none'",
    "returned": "refund_state='full_done'", "pending": "status='pending'",
    "canceled": "status='canceled'", "refund": "has_refund=1",
    "review": "is_new=1 AND needs_review=1",
}
# Section boundaries are independent of user-supplied filters. Refunds take
# precedence; a provider-confirmed pending order belongs to payments, not debt.
SECTIONS = {
    "journal": ("Полный журнал", "/payments/history", "1", tuple(FILTERS)),
    "payments": ("Оплаты", "/payments", "has_refund=0 AND amount_rub>0 AND (status='paid' OR (status='pending' AND payment_state='verified'))", ("all","new","historical","paid","review")),
    "invoices": ("Неоплаченные счета", "/invoices", "has_refund=0 AND (status='canceled' OR (status='pending' AND COALESCE(payment_state,'')<>'verified'))", ("all","pending","canceled","new","historical","review")),
    "refunds": ("Возвраты", "/refunds", "has_refund=1", ("all","returned","review","new","historical")),
}
LABELS = {
    "payment": {"returned":"Возвращён", "paid":"Оплачен", "pending":"Ожидает", "canceled":"Отменён"},
    "provider": {"verified":"Подтверждён", "pending":"Ожидает", "canceled":"Отменён"},
    "vpn": {"done":"Выполнено","not_started":"Не начато","processing":"В обработке","needs_review":"Требует сверки"},
    "tax": {"done":"Выдан","canceled":"Аннулирован","queued":"В очереди","processing":"В обработке",
            "needs_review":"Требует сверки","not_started":"Не начато","skipped":"Пропущен"},
    "refund": {"none":"Нет в журнале","partial_review":"Частичный · сверка","full_review":"Полный · сверка",
               "full_queued":"Полный · очередь","full_processing":"Полный · обработка","full_done":"Полный · завершён"},
}

def status_display(group, state):
    if state is None:
        return {"label":"Нет записи","style":"secondary"}
    label = LABELS[group].get(state, "Неизвестный статус")
    style = ("success" if state in ("paid","verified","done","full_done") else
             "danger" if state in ("needs_review","full_review","partial_review") else
             "warning" if state in ("pending","queued","processing","full_queued","full_processing") else
             "secondary")
    return {"label":label,"style":style}


def safe_receipt_link(url, uid):
    if not isinstance(url,str) or not isinstance(uid,str):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]+", uid):
        return None
    if re.fullmatch(r"https://lknpd\.nalog\.ru/api/v1/receipt/[0-9]{12}/" + re.escape(uid) + r"/print", url):
        return url
    return None


def display_date(value, is_new):
    if not value:
        return "—"
    if not is_new:
        return str(value) + " (из базы)"
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M:%S МСК")
    except (ValueError, TypeError):
        return str(value) + " (из базы)"


def load_journal(path, selected="all", page=1, *, month="", query="", period="", start="", end="", all_rows=False, section="journal"):
    if not isinstance(section,str) or section not in SECTIONS:
        raise ValueError("Неизвестный раздел платежей")
    section_title, page_path, scope, allowed = SECTIONS[section]
    filters = {key:FILTERS[key] for key in allowed}
    selected = selected if isinstance(selected, str) and selected in filters else "all"
    page, month, query = normalize_page(page), normalize_month(month), normalize_search(query)
    period,month,start,end=date_range(period,month,start,end)
    cte = """WITH journal AS (
        SELECT p.id,p.amount_rub,p.status,p.created_at,p.payment_id,p.telegram_id,
          p.tariff_id,u.first_name AS customer,__CUSTOMER_USERNAME__ AS customer_username,CASE WHEN p.tariff_id=0 THEN 'Пополнение баланса' ELSE __TARIFF_NAME__ END AS tariff,
          j.payment_state,j.vpn_state,j.tax_state,j.refund_state,
          j.subscription_id,j.receipt_uuid,j.receipt_url,
          __ACCESS_STATE__ AS access_state,
          __ACTION__ AS operation_action,__KEY_NAME__ AS key_name,
          CASE WHEN """ + NEW + """ THEN 1 ELSE 0 END AS is_new,
          CASE WHEN p.amount_rub=0 AND p.status='paid' AND p.tariff_id>0
                    AND p.payment_id=('trial:' || p.telegram_id)
               THEN 1 ELSE 0 END AS is_trial,
          CASE WHEN """ + REVIEW + """ OR __ACCESS_REVIEW__ THEN 1 ELSE 0 END AS needs_review,
          CASE WHEN """ + REFUND + """ THEN 1 ELSE 0 END AS has_refund
        FROM payments p LEFT JOIN users u ON u.telegram_id=p.telegram_id
          LEFT JOIN tariffs t ON t.id=p.tariff_id
          LEFT JOIN payment_processing j ON j.payment_id=p.payment_id
          __ACCESS_JOIN__
          __TERMS_JOIN__
          __ACTION_JOIN__
          __KEY_JOIN__
    ), dated AS (
        SELECT *, CASE WHEN is_new=1 OR is_trial=1
            THEN strftime('%Y-%m', created_at, '+3 hours')
            ELSE strftime('%Y-%m', created_at) END AS month,
            CASE WHEN is_new=1 OR is_trial=1 THEN date(created_at,'+3 hours') ELSE date(created_at) END AS order_day
        FROM journal
    ) """
    predicates, args = ["("+scope+")", "("+WHERE[selected]+")"], []
    if start:
        predicates.append("order_day BETWEEN ? AND ?")
        args.extend((start,end))
    if query:
        needle = query.removeprefix("#").removeprefix("@").casefold()
        if needle:
            predicates.append("""(instr(CAST(id AS TEXT),?)>0 OR instr(CAST(telegram_id AS TEXT),?)>0
                OR instr(fold(customer),?)>0
                OR instr(fold(payment_id),?)>0
                OR instr(fold(customer_username),?)>0
                OR instr(fold(key_name),?)>0)""")
            args.extend((needle,)*6)
    predicate = " AND ".join(predicates)
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        db.row_factory=sqlite3.Row
        db.create_function("fold", 1, fold)
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        from refund_access import installed
        has_access = installed(db)
        cte=cte.replace(NEW,native_sql(db))
        cte=cte.replace("__CUSTOMER_USERNAME__", "u.username" if any(r[1]=="username" for r in db.execute("PRAGMA table_info(users)")) else "NULL")
        cte=cte.replace("__ACCESS_JOIN__", "LEFT JOIN refunded_subscription_access a ON a.payment_id=p.payment_id"
                        if has_access else "")
        cte=cte.replace("__ACCESS_STATE__", "a.state" if has_access else "NULL")
        cte=cte.replace("__ACCESS_REVIEW__", "a.state IN ('review','unconfirmed')" if has_access else "0")
        # Use the durable purchase outbox, never infer an action from a repeated key ID.
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        has_terms="checkout_terms" in tables and {"payment_id","telegram_id","tariff_id","name"}.issubset(
            {r[1] for r in db.execute("PRAGMA table_info(checkout_terms)")})
        cte=cte.replace("__TERMS_JOIN__", """LEFT JOIN checkout_terms ct ON ct.payment_id=p.payment_id
            AND ct.telegram_id=p.telegram_id AND ct.tariff_id=p.tariff_id""" if has_terms else "")
        cte=cte.replace("__TARIFF_NAME__","COALESCE(ct.name,t.name)" if has_terms else "t.name")
        has_action="purchase_admin_outbox" in tables
        cte=cte.replace("__ACTION_JOIN__", """LEFT JOIN purchase_admin_outbox n
            ON n.payment_id=p.payment_id AND n.owner=p.telegram_id AND n.tariff_id=p.tariff_id
            AND n.subscription_id=j.subscription_id""" if has_action else "")
        cte=cte.replace("__ACTION__", "n.action" if has_action else "NULL")
        has_keys="subscriptions" in tables and {"id","telegram_id","xui_email"}.issubset(
            {r[1] for r in db.execute("PRAGMA table_info(subscriptions)")})
        cte=cte.replace("__KEY_JOIN__", "LEFT JOIN subscriptions s ON s.id=j.subscription_id AND s.telegram_id=p.telegram_id" if has_keys else "")
        cte=cte.replace("__KEY_NAME__", "s.xui_email" if has_keys else "NULL")
        stats = dict(db.execute(cte+"""
            SELECT COUNT(*) AS total,
              COALESCE(SUM(CASE WHEN status='paid' AND amount_rub>0 THEN amount_rub ELSE 0 END),0) AS gross,
              COALESCE(SUM(CASE WHEN status='paid' AND amount_rub>0
                AND COALESCE(refund_state,'none')='none' THEN amount_rub ELSE 0 END),0) AS paid_without_refunds,
              COALESCE(SUM(CASE WHEN refund_state='full_done' THEN amount_rub ELSE 0 END),0) AS completed_refunds,
              COUNT(CASE WHEN status='pending' THEN 1 END) AS pending,
              COUNT(CASE WHEN status='canceled' THEN 1 END) AS canceled,
              COUNT(CASE WHEN is_new=1 AND needs_review=1 THEN 1 END) AS review
            FROM dated WHERE """ + predicate, args).fetchone())
        paid_without_refunds = stats.pop("paid_without_refunds")
        section_stats = {}
        if section == "payments":
            section_stats = dict(db.execute(cte + """SELECT
                COUNT(CASE WHEN status='paid' AND operation_action='new_key' THEN 1 END) AS purchases,
                COUNT(CASE WHEN status='paid' AND operation_action='renew' THEN 1 END) AS renewals,
                COUNT(CASE WHEN status='paid' AND tariff_id=0 THEN 1 END) AS deposits,
                COUNT(CASE WHEN status='pending' AND payment_state='verified' THEN 1 END) AS confirmed_pending
                FROM dated WHERE """ + predicate,args).fetchone())
        elif section == "refunds":
            section_stats = dict(db.execute(cte + """SELECT
                COUNT(CASE WHEN refund_state='full_done' THEN 1 END) AS completed,
                COUNT(CASE WHEN refund_state='partial_review' THEN 1 END) AS partial,
                COUNT(CASE WHEN refund_state IN ('full_queued','full_processing','full_review') THEN 1 END) AS incomplete
                FROM dated WHERE """ + predicate,args).fetchone())
        months = [row[0] for row in db.execute(cte +
            "SELECT DISTINCT month FROM dated WHERE month IS NOT NULL ORDER BY month DESC")]
        if month and month not in months:
            months = sorted([*months, month], reverse=True)
        count=stats["total"]  # Already counted in the same filtered snapshot.
        pages=max(1,(count+PAGE_SIZE-1)//PAGE_SIZE)
        page=min(page,pages)
        if all_rows and count>20000:
            raise ValueError("Слишком много записей для Excel (лимит 20 000). Уточните период.")
        rows=db.execute(cte+"SELECT * FROM dated WHERE "+predicate+
                        " ORDER BY id DESC LIMIT ? OFFSET ?",(*args,count if all_rows else PAGE_SIZE,0 if all_rows else (page-1)*PAGE_SIZE)).fetchall()
        items=[]
        for raw in rows:
            row=dict(raw)
            row["receipt_link"]=safe_receipt_link(row.pop("receipt_url"),row.pop("receipt_uuid"))
            for group,key in (("payment","status"),("provider","payment_state"),("vpn","vpn_state"),
                              ("tax","tax_state"),("refund","refund_state")):
                row[group+"_display"]=status_display(group,row[key])
            row["access_display"] = {
                "queued": {"label": "Ожидает отключения", "style": "warning"},
                "applying": {"label": "Доступ отключается", "style": "warning"},
                "done": {"label": "Доступ отключён", "style": "success"},
                "review": {"label": "Доступ требует сверки", "style": "warning"},
                "unconfirmed": {"label": "Отключение требует сверки", "style": "danger"},
            }.get(row["access_state"])
            if row["tariff_id"] == 0 and row["vpn_state"] == "done":
                row["vpn_display"] = {"label":"Зачислено","style":"success"}
            if row["refund_state"] == "full_done":
                row["payment_display"] = status_display("payment", "returned")
            elif row["status"]=="pending" and row["payment_state"]=="verified":
                row["payment_display"]={"label":"Оплата подтверждена · заказ не завершён","style":"warning"}
            if row["is_trial"]:
                row["payment_display"] = {"label":"Бесплатно","style":"secondary"}
                row["vpn_display"] = {"label":"Выдан","style":"success"}
                for field in ("provider", "tax", "refund"):
                    row[field+"_display"] = {"label":"Не применяется","style":"secondary"}
            row["operation_label"] = ("Пополнение баланса" if row["tariff_id"] == 0 else
                "Пробный доступ" if row["is_trial"] else
                {"new_key":"Покупка","renew":"Продление"}.get(row["operation_action"],"Тип не указан"))
            row["display_date"] = display_date(row["created_at"], row["is_new"] or row["is_trial"])
            items.append(row)
    navigation = {"filter": selected, "month": month, "q": query,"period":period,"start":start,"end":end}
    if section != "journal":
        navigation["section"]=section
    return {"payments":items,"stats":stats,"paid_without_refunds":paid_without_refunds,"filters":filters,"selected":selected,
            "section":section,"section_title":section_title,"page_path":page_path,"section_stats":section_stats,
            "page":page,"pages":pages,"count":count,"month":month,"months":months,"q":query,
            "period":period,"periods":PERIODS,"start":start,"end":end,"export_query":urlencode(navigation),
            "previous_query":urlencode({**navigation,"page":max(1,page-1)}),
            "next_query":urlencode({**navigation,"page":min(pages,page+1)})}
