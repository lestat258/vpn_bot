"""Shared user listing and administrative account operations."""

import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

from admin_list_filters import fold, normalize_month, normalize_page, normalize_search

USER_FILTERS = {
    "all": "Все",
    "active": "С активной подпиской",
    "inactive": "Без активной подписки",
    "expired": "Срок истёк",
    "blocked": "Заблокированы",
}
USER_MONTH = "strftime('%Y-%m', u.created_at)"
USER_ROWS = """
WITH keys AS (
    SELECT telegram_id,
           MAX(CASE WHEN is_active=1 AND
               (end_date='' OR datetime(end_date)>datetime('now')) THEN 1 ELSE 0 END) AS active,
           MAX(CASE WHEN datetime(end_date)<=datetime('now') THEN 1 ELSE 0 END) AS expired,
           MAX(CASE WHEN is_active=1 THEN end_date END) AS last_end
    FROM subscriptions GROUP BY telegram_id
), listing AS (
    SELECT u.id, u.telegram_id, u.username, u.first_name, u.created_at,
           COALESCE(k.active,0) AS has_active, k.last_end AS end_date,
           COALESCE(u.is_blocked,0) AS is_blocked, COALESCE(k.expired,0) AS has_expired,
           strftime('%Y-%m',u.created_at) AS month
    FROM users u LEFT JOIN keys k ON k.telegram_id=u.telegram_id
)
"""
USER_WHERE = {
    "all": "1",
    "active": "has_active=1 AND is_blocked=0",
    "inactive": "has_active=0 AND is_blocked=0",
    "expired": "has_active=0 AND has_expired=1 AND is_blocked=0",
    "blocked": "is_blocked=1",
}


def user_list_query(status="all", month="", query="", page=1):
    status = status if isinstance(status, str) and status in USER_FILTERS else "all"
    return urlencode({"status": status, "month": normalize_month(month),
                      "q": normalize_search(query), "page": normalize_page(page)})


def load_users(path, status="all", page=1, *, month="", query="", page_size=25, include_keys=False, all_rows=False):
    status = status if isinstance(status, str) and status in USER_FILTERS else "all"
    month, query = normalize_month(month), normalize_search(query)
    predicates, values = [USER_WHERE[status]], []
    if month:
        predicates.append("month=?")
        values.append(month)
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.create_function("fold", 1, fold)
        db.execute("BEGIN")
        from admin_key_removal import visible_clause
        visible=visible_clause(db,"subscriptions")
        listing_sql=USER_ROWS.replace("FROM subscriptions GROUP",f"FROM subscriptions WHERE {visible} GROUP")
        visible_alias=visible_clause(db)
        if query:
            needle = query.removeprefix("@").casefold()
            if needle:
                clauses = ["instr(fold(first_name),?)>0","instr(fold(username),?)>0","instr(CAST(telegram_id AS TEXT),?)>0"]
                values.extend((needle,)*3)
                if "xui_email" in {r[1] for r in db.execute("PRAGMA table_info(subscriptions)")}:
                    clauses.append(f"EXISTS(SELECT 1 FROM subscriptions s WHERE s.telegram_id=listing.telegram_id AND {visible_alias} AND instr(fold(s.xui_email),?)>0)")
                    values.append(needle)
                predicates.append("("+" OR ".join(clauses)+")")
        where = " AND ".join(predicates)
        total, active, inactive, blocked = db.execute(listing_sql + """
            SELECT COUNT(*), COUNT(CASE WHEN has_active=1 AND is_blocked=0 THEN 1 END),
                   COUNT(CASE WHEN has_active=0 AND is_blocked=0 THEN 1 END),
                   COUNT(CASE WHEN is_blocked=1 THEN 1 END) FROM listing
        """).fetchone()
        count = db.execute(listing_sql + "SELECT count(*) FROM listing WHERE " + where, values).fetchone()[0]
        pages = max(1, (count + page_size - 1) // page_size)
        page = min(pages, normalize_page(page))
        if all_rows and count>20000:
            raise ValueError("Слишком много записей для Excel (лимит 20 000). Уточните фильтр.")
        users = db.execute(listing_sql + """
            SELECT id,telegram_id,username,first_name,has_active,end_date,is_blocked,created_at
            FROM listing WHERE """ + where + """
            ORDER BY datetime(created_at) DESC,id DESC LIMIT ? OFFSET ?
        """, (*values, count if all_rows else page_size, 0 if all_rows else (page-1)*page_size)).fetchall()
        keys_by_user = {}
        export_details = {}
        if include_keys and users:
            # One batched query in the same read-only snapshot, not one query per card.
            ids = [row[1] for row in users]
            for offset in range(0,len(ids),500):
                batch=ids[offset:offset+500]
                placeholders = ",".join("?" for _ in batch)
                if all_rows:
                    for tid,balance,referrer in db.execute(
                        f"SELECT telegram_id,balance,referrer_id FROM users WHERE telegram_id IN ({placeholders})",batch):
                        export_details[tid]=(balance,referrer)
                for tid, name, end, state in db.execute(f"""
                    SELECT telegram_id, xui_email, end_date,
                        CASE WHEN is_active=1 AND
                            (end_date='' OR datetime(end_date)>datetime('now')) THEN 'active'
                             WHEN datetime(end_date)<=datetime('now') THEN 'expired'
                             ELSE 'inactive' END AS state
                    FROM subscriptions WHERE telegram_id IN ({placeholders}) AND {visible}
                    ORDER BY CASE state WHEN 'active' THEN 0 WHEN 'expired' THEN 1 ELSE 2 END,
                             datetime(end_date) DESC, id DESC
                """, batch):
                    keys_by_user.setdefault(tid, []).append(
                        {"name": name, "end_date": end, "state": state})
        months = [r[0] for r in db.execute(f"""
            SELECT DISTINCT {USER_MONTH} AS month FROM users u
            WHERE {USER_MONTH} IS NOT NULL ORDER BY month DESC
        """)]
    if month and month not in months:
        months = sorted([*months, month], reverse=True)
    return {"users": users, "total_users": total, "active_users": active,
            "inactive_users": inactive, "blocked_users": blocked, "count": count, "pages": pages,
            "page": page, "selected": status, "filters": USER_FILTERS, "month": month,
            "months": months, "q": query, "keys_by_user": keys_by_user,"export_details":export_details}


def user_summary(db, telegram_id):
    return db.execute("""SELECT id,telegram_id,username,first_name,created_at,
        COALESCE(is_blocked,0),balance FROM users WHERE telegram_id=?""",
        (telegram_id,)).fetchone()


def user_card(path, telegram_id):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        user=user_summary(db,telegram_id)
        if user is None:
            return None
        from admin_key_removal import visible_clause
        count=db.execute(f"""SELECT COUNT(*) FROM subscriptions s
            WHERE s.telegram_id=? AND s.is_active=1 AND {visible_clause(db)}""",
            (telegram_id,)).fetchone()[0]
        return user,count


def set_user_block(path, telegram_id, blocked, *, expected):
    """Atomic compare-and-set: stale or repeated actions cannot reverse a change."""
    if type(telegram_id) is not int or telegram_id<=0 or type(blocked) is not bool or type(expected) is not bool:
        raise ValueError("Некорректный статус пользователя")
    from catalog_admin import catalog_transaction
    with catalog_transaction(path) as db:
        row=db.execute("SELECT COALESCE(is_blocked,0) FROM users WHERE telegram_id=?",
                       (telegram_id,)).fetchone()
        if row is None:
            raise ValueError("Пользователь не найден")
        if row[0]!=int(expected):
            raise ValueError("Статус изменился. Откройте карточку заново.")
        db.execute("UPDATE users SET is_blocked=? WHERE telegram_id=?",(int(blocked),telegram_id))
        return blocked
