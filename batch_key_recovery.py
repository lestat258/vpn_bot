"""Bounded operator batch; reuses the individual recovery and its durable journal.

No new panel mutation endpoint, no automatic retries or rollback of successful
restores. Fresh inventory, exact previews, full preflight before any write.
"""
import fcntl
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from admin_key_removal import configured_servers
from key_inventory import classify,index_snapshot
from missing_key_restore import activated,facts,recover

MAX_BATCH=10


def inventory(path,api_factory):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN")
        servers=configured_servers(db)
        rows=[dict(r) for r in db.execute("""SELECT id,telegram_id,server_id,xui_email,
            xui_client_uid,xui_subid,managed_by_vpn4us,is_active,end_date
            FROM subscriptions ORDER BY id""")]
    if not servers:
        raise ValueError("No configured panels")
    snapshots={}
    for sid,url,token,_ in servers:
        if not url or not token:
            raise ValueError("Panel unavailable")
        api=api_factory(url=url,api_token=token)
        try:
            snapshots[sid]=index_snapshot(api.get_inbounds(use_cache=False))
        finally:
            api.session.close()
    items,_=classify(rows,snapshots)
    owners={r["id"]:r["telegram_id"] for r in rows}
    return [(r["subscription_id"],owners[r["subscription_id"]]) for r in items
            if r["status"]=="ABSENT_ON_CHECKED_PANELS" and r["active_flag"]==1]


def preview(path,api_factory):
    from sync_admin import preview as single_preview
    candidates=inventory(path,api_factory)
    plans=[]
    excluded=[]
    remaining=0
    for sid,owner in candidates:
        try:
            with closing(sqlite3.connect(path,timeout=10)) as db:
                db.row_factory=sqlite3.Row
                original=facts(db,sid,owner,time.time_ns()//1000000)
            # A missing client with consumed finite quota needs explicit
            # traffic reconciliation, not unattended batch creation.
            if original[2][0] and original[5]["used_bytes"]>0:
                raise ValueError("Consumed finite quota requires individual review")
        except (ValueError,TypeError):
            excluded.append(sid)
            continue
        if len(plans)>=MAX_BATCH:
            remaining+=1
            continue
        try:
            plan=single_preview(path,"recover",sid,api_factory)
            if plan["owner"]!=owner:
                raise ValueError("Owner changed")
            plans.append(plan)
        except (ValueError,TypeError):
            excluded.append(sid)
    return {"action":"batch_recover","plans":plans,"excluded":excluded,"remaining":remaining}


def describe(plan):
    emails=[p.get("email") or "без имени" for p in plan["plans"]]
    shown=(", ".join(emails) if emails else "нет")
    return (f"Массовое восстановление\n\n"
            f"Подтверждённых ключей: {len(emails)}\nКлючи: {shown}\n"
            f"Исключено из операции: {len(plan['excluded'])}\n"
            f"Отложено до следующей партии: {plan['remaining']}\n\n"
            "Восстанавливайте только случайно удалённые ключи. "
            "Ссылки, сроки и лимиты не меняются. "
            "При ошибке следующие ключи не будут восстановлены. "
            "Уже выполненные операции не откатываются.")


def apply(path,plan,api_factory):
    from sync_admin import preview as single_preview,apply as single_apply
    plans=plan["plans"]
    ids=[p["sid"] for p in plans]
    if not 1<=len(ids)<=MAX_BATCH or len(set(ids))!=len(ids) or any(
            p.get("action")!="recover" for p in plans):
        raise ValueError("Invalid batch")
    if not activated():
        return "Восстановление не разрешено на сервере. Изменений нет."
    lockpath=Path(path).with_name(".batch-recovery.lock")
    with lockpath.open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return "Другая партия уже выполняется. Изменений нет."
        # All original receipts must still match before the first POST.
        try:
            for p in plans:
                with closing(sqlite3.connect(path,timeout=10)) as db:
                    db.row_factory=sqlite3.Row
                    original=facts(db,p["sid"],p["owner"],time.time_ns()//1000000)
                    if original[2][0] and original[5]["used_bytes"]>0:
                        raise ValueError("Finite quota requires review")
                if single_preview(path,"recover",p["sid"],api_factory)!=p:
                    raise ValueError("Preview changed")
        except Exception:
            return "Предпросмотр устарел или панель недоступна. Ни один ключ не восстановлен."
        done=[]
        for i,p in enumerate(plans):
            try:
                result=single_apply(path,p,api_factory)
            except Exception:
                result="MISSING_RESTORE_REVIEW"
            if result!="MISSING_RESTORED":
                return (f"Восстановлено: {len(done)} из {len(plans)}. "
                        f"Остановка на ключе {p.get('email') or 'без имени'}: проверьте журнал. "
                        f"Не начато: {len(plans)-i-1}. Не повторяйте неподтверждённую операцию.")
            done.append(p.get("email") or "без имени")
        return f"Восстановлено: {len(done)} из {len(plans)}. Ключи: "+", ".join(done)
