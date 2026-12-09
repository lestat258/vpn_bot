"""Shared administration of synchronization. No batch panel mutation endpoint."""
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime,timezone

from lifecycle_sync import setting,table_exists,tx,repairs_enabled
from expired_key_archive import activated,grace_days

DEFAULTS={"lifecycle_sync_enabled":"true","lifecycle_repair_enabled":"false",
          "expired_archive_enabled":"false","sync_interval_minutes":"5",
          "repair_interval_minutes":"30","archive_interval_hours":"24",
          "expired_archive_delay_days":"7"}
RANGES={"sync_interval_minutes":(5,1440),"repair_interval_minutes":(30,10080),
        "archive_interval_hours":(1,168),"expired_archive_delay_days":(1,365)}
LABELS={"REFUND_HELD":"Возврат: восстановление и продление заблокированы","MATCH":"Совпадает","UNLIMITED_OK":"Бессрочный: совпадает",
        "LEGACY_EXPIRY_MATCH":"Срок совпадает, часовой пояс старой записи не подтверждён",
        "EXPIRY_TIME_UNVERIFIED":"Часовой пояс не подтверждён — изменение запрещено",
        "EXPIRY_DIFFERS":"Разница срока","EXPIRY_REPAIRED":"Срок исправлен",
        "TERMS_DIFFER":"Расхождение параметров","TERMS_REPAIRED":"Параметры восстановлены из БД",
        "LIMITS_DIFFER":"Разница лимитов","UNLIMITED_CONFLICT":"Конфликт бессрочного ключа",
        "EXPIRED":"Истёк","EXPIRED_CONFLICT":"Расхождение истёкшего ключа",
        "EXPIRED_ARCHIVED":"В архиве","ARCHIVE_IN_PROGRESS":"Архивирование",
        "RESTORE_IN_PROGRESS":"Восстановление","ARCHIVE_REVIEW":"Архив: требуется сверка",
        "MEMBERSHIP_REVIEW":"Подключения: требуется сверка","REPAIR_REVIEW":"Исправление: требуется сверка","HELD_OR_UNVERIFIED":"Не подтверждён",
        "HISTORICAL_EXPIRY_REVIEW":"Исторический ключ: срок требует проверки",
        "MATCH_HISTORICAL":"Неуправляемый ключ (старый отчёт)","MATCH_UNMANAGED":"Неуправляемый ключ","MATCH_MANAGED":"Управляемый ключ",
        "SERVER_UNVERIFIED":"Панель не проверена","IDENTITY_INCOMPLETE":"Неполная идентификация",
        "IDENTITY_CONFLICT":"Конфликт идентификации","ABSENT_ON_CHECKED_PANELS":"Нет на проверенных панелях",
        "UNLINKED_USER_PREFIX_REVIEW":"Неопознанный user/site","UNLINKED_OTHER_PREFIX_PROTECT":"Личный/неопознанный: защищён",
        "TRAFFIC_UNAVAILABLE":"Трафик не получен","TRAFFIC_COUNTER_DECREASED":"Счётчик трафика уменьшился","EXPIRY_UNSUPPORTED":"Неподдерживаемый срок",
        "WOULD_ARCHIVE":"Можно архивировать","ARCHIVED":"Архивирован","DEFERRED":"Отложен",
        "OK":"Выполнено","PARTIAL":"Частичная проверка","BUSY":"Уже выполняется","DISABLED":"Выключено",
        "PREVIEW":"Предпросмотр","APPLY":"Применение",
        "RESTORE_QUOTA_REVIEW":"Восстановление требует проверки расхода трафика",
        "MISSING_RESTORED":"Ключ восстановлен из БД",
        "MISSING_RESTORE_DISABLED":"Восстановление не разрешено на сервере",
        "MISSING_RESTORE_REVIEW":"Восстановление не подтверждено — требуется сверка",
        "ORPHAN_REMOVED":"Неопознанный ключ удалён",
        "ORPHAN_REMOVE_DISABLED":"Ручное удаление не разрешено на сервере",
        "ORPHAN_REMOVE_REVIEW":"Удаление не подтверждено — требуется сверка"}


def label(value):
    return LABELS.get(value,value)


def config(db):
    return {k:setting(db,k) if setting(db,k) is not None else v for k,v in DEFAULTS.items()}


def validate(values):
    if set(values)!=set(DEFAULTS):
        raise ValueError("Неполные настройки")
    for k,v in values.items():
        if not isinstance(v,str):
            raise ValueError("Неверное значение")
        if k in RANGES:
            lo,hi=RANGES[k]
            if not v.isascii() or not v.isdigit() or len(v)>5 or not lo<=int(v)<=hi:
                raise ValueError("Параметр вне допустимого диапазона")
        elif v not in ("true","false"):
            raise ValueError("Неверный переключатель")
    if int(values["repair_interval_minutes"])<int(values["sync_interval_minutes"]):
        raise ValueError("Интервал исправления не может быть меньше интервала сверки")
    return dict(values)


def intervals(path):
    try:
        with closing(sqlite3.connect(path)) as db:
            v=validate(config(db))
        return tuple(int(v[k]) for k in ("sync_interval_minutes","repair_interval_minutes","archive_interval_hours"))
    except (ValueError,sqlite3.Error):
        return 5,30,24


def current(path):
    with closing(sqlite3.connect(path)) as db:
        return config(db)


def change(path,values,expected):
    values=validate(values)
    with tx(path) as db:
        if config(db)!=expected:
            raise ValueError("Настройки изменились, откройте форму заново")
        for key,value in values.items():
            db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(key,value))
    return "SETTINGS_SAVED"


def latest(db,table):
    if not table_exists(db,table):
        return None
    row=db.execute(f"SELECT created_at,report_json FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
    return {"created_at":row[0],**json.loads(row[1])} if row else None


def overview(path):
    with closing(sqlite3.connect(path)) as db:
        db.row_factory=sqlite3.Row
        reports={k:latest(db,t) for k,t in (("sync","lifecycle_sync_reports"),("archive","expired_archive_reports"))}
        journal=[]
        for table,kind,fields in (
            ("lifecycle_sync_edits","Срок", "subscription_id,state,updated_at"),
            ("admin_key_edits","Параметры","subscription_id,state,updated_at"),
            ("expired_key_archives","Архив","subscription_id,state,updated_at"),
            ("admin_key_removals","Удаление","subscription_id,state,updated_at"),
            ("missing_key_restores","Восстановление из БД","subscription_id,state,updated_at")):
            if table_exists(db,table):
                journal.extend({"kind":kind,"subscription_id":r[0],"state":r[1],"updated_at":r[2]}
                    for r in db.execute(f"SELECT {fields} FROM {table} ORDER BY updated_at DESC LIMIT 50"))
        if table_exists(db,"orphan_key_removals"):
            journal.extend({"kind":"Лишний ключ","subscription_id":r[0],"state":r[1],"updated_at":r[2]}
                for r in db.execute("SELECT fingerprint,state,updated_at FROM orphan_key_removals ORDER BY updated_at DESC LIMIT 50"))
        journal.sort(key=lambda r:r["updated_at"],reverse=True)
        key_rows = journal[:50] + [row for report in reports.values() if report
                                   for row in report.get("subscriptions", [])]
        ids = sorted({row["subscription_id"] for row in key_rows if type(row.get("subscription_id")) is int})
        emails = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            emails.update(db.execute(f"SELECT id,xui_email FROM subscriptions WHERE id IN ({marks})", chunk))
        for row in key_rows:
            row["email"] = emails.get(row["subscription_id"]) or row.get("email") or "Имя не сохранено"
        return {"config":config(db),"repair_active":repairs_enabled(db),"archive_active":activated(db),
                "repair_gate":os.environ.get("VPN4US_LIFECYCLE_REPAIR_ACTIVATED")=="1",
                "archive_gate":os.environ.get("VPN4US_LIFECYCLE_ARCHIVE_ACTIVATED")=="1",
                "orphan_gate":os.environ.get("VPN4US_ORPHAN_REMOVE_ACTIVATED")=="1",
                "recovery_gate":os.environ.get("VPN4US_MISSING_RESTORE_ACTIVATED")=="1",
                "snapshot_count":db.execute("SELECT count(*) FROM active_key_snapshots").fetchone()[0] if table_exists(db,"active_key_snapshots") else 0,
                "reports":reports,"journal":journal[:50]}


def key_identity(path,sid):
    if type(sid) is not int or sid<=0:
        raise ValueError("Неверный номер ключа")
    with closing(sqlite3.connect(path)) as db:
        row=db.execute("SELECT telegram_id,xui_email FROM subscriptions WHERE id=?",(sid,)).fetchone()
        if not row:
            raise ValueError("Ключ не найден")
        return row


def owner_for(path,sid):
    return key_identity(path,sid)[0]


def preview(path,action,sid,api_factory=None):
    if api_factory is None:
        from xui_client import XUIClient
        api_factory=XUIClient
    owner,email=key_identity(path,sid)
    if action=="repair":
        from lifecycle_sync import reconcile_one
        receipt=reconcile_one(path,sid,owner,api_factory,preview=True)
    elif action=="archive":
        from expired_key_archive import archive_one
        receipt=archive_one(path,sid,owner,api_factory,preview=True)
    elif action=="recover":
        from missing_key_restore import recover
        receipt=recover(path,sid,owner,api_factory,preview=True)
    else:
        raise ValueError("Неизвестная операция")
    return {"action":action,"owner":owner,"email":email,"sid":sid,"receipt":receipt}


def apply(path,plan,api_factory=None):
    if api_factory is None:
        from xui_client import XUIClient
        api_factory=XUIClient
    if plan["action"]=="push":
        return push_apply(path,plan,api_factory)
    if plan["action"]=="batch_recover":
        from batch_key_recovery import apply as batch_apply
        return batch_apply(path,plan,api_factory)
    if plan["action"]=="orphan":
        from orphan_key_removal import remove
        return remove(path,plan["receipt"],api_factory)
    sid=plan["sid"]
    if owner_for(path,sid)!=plan["owner"]:
        raise ValueError("Владелец изменился")
    if plan["action"]=="repair":
        from lifecycle_sync import reconcile_one
        return reconcile_one(path,sid,plan["owner"],api_factory,allow_repair=True,expected_preview=plan["receipt"])
    if plan["action"]=="recover":
        from missing_key_restore import recover
        return recover(path,sid,plan["owner"],api_factory,expected_preview=plan["receipt"])
    if plan["action"]=="archive":
        from expired_key_archive import archive_one
        return archive_one(path,sid,plan["owner"],api_factory,apply=True,expected_preview=plan["receipt"])
    raise ValueError("Неизвестная операция")


def orphan_preview(path,fingerprint,api_factory=None):
    from orphan_key_removal import preview
    return {"action":"orphan","receipt":preview(path,fingerprint,api_factory)}


def batch_preview(path,api_factory=None):
    if api_factory is None:
        from xui_client import XUIClient
        api_factory=XUIClient
    from batch_key_recovery import preview as batch
    return batch(path,api_factory)


def describe(plan):
    if plan["action"]=="push":
        plans=plan["plans"]
        counts={kind:sum(p["action"]==kind for p in plans) for kind in ("repair","recover")}
        return (f"БД → Панель\n\nИсправить параметры: {counts['repair']}\n"
                f"Восстановить ключи: {counts['recover']}\n"
                f"Требуют проверки: {plan['excluded']}\n"
                f"Отложено: {plan['remaining']}\n\n"
                "Сохраняются исходные ссылки и параметры ключей. Личные клиенты не затрагиваются.")
    if plan["action"]=="batch_recover":
        from batch_key_recovery import describe as batch_description
        return batch_description(plan)
    r=plan["receipt"]
    if plan["action"]=="orphan":
        expiry="Бессрочно" if not r["expiry_ms"] else datetime.fromtimestamp(r["expiry_ms"]/1000,timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
        return (f"Удалить клиент {r['email'].removeprefix('user_')} из панели №{r['server_id']}? "
                f"Inbound: {', '.join(map(str,r['inbounds']))}. "
                f"Срок: {expiry}. {'Включён' if r['enabled'] else 'Отключён'}. "
                "Связь с БД не найдена. Подтверждайте только если уверены, что это лишний ключ. Доступ будет прекращён.")
    if plan["action"]=="recover":
        expiry="Бессрочно" if not r["expiry_ms"] else datetime.fromtimestamp(r["expiry_ms"]/1000,timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
        return (f"Восстановить ключ {(plan.get('email') or 'без имени').removeprefix('user_')} на сервере №{r['server_id']}? Inbound: {', '.join(map(str,r['inbounds']))}. "
                f"Срок: {expiry}. UUID, SubID и исходная ссылка сохраняются. "
                "Доступ будет включён. Подтверждайте только если ключ удалён случайно, а не отключён намеренно.")
    if plan["action"]=="repair":
        def date(ms):
            return datetime.fromtimestamp(ms/1000,timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
        return f"Ключ {(plan.get('email') or 'без имени').removeprefix('user_')}: срок в панели {date(r['before_ms'])} → {date(r['desired_ms'])} из БД."
    return f"Ключ {(plan.get('email') or 'без имени').removeprefix('user_')}: истёк {r['end']}; ожидание {r['grace_days']} дн. Удаление только из панели с сохранением подписки и трафика."


def scan(path,kind):
    if kind=="sync":
        from lifecycle_sync import run_cycle
        return run_cycle(path,repair_cycle=False,manual=True)
    if kind=="archive":
        from expired_key_archive import run_cycle
        return run_cycle(path,apply=False)
    raise ValueError("Неизвестная проверка")


MAX_PUSH=25


def push_preview(path,api_factory=None):
    """One user-facing operation, only known keys, same verified per-key receipts."""
    if api_factory is None:
        from xui_client import XUIClient
        api_factory=XUIClient
    from lifecycle_sync import run_cycle
    from missing_key_restore import facts
    import time
    report=run_cycle(path,api_factory,repair_cycle=False,manual=True)
    if report["status"]!="OK":
        raise ValueError("Not all panels verified")
    plans=[]
    excluded=remaining=0
    for row in report.get("subscriptions",[]):
        status=row["status"]
        if status not in ("EXPIRY_DIFFERS","TERMS_DIFFER","ABSENT_ON_CHECKED_PANELS"):
            if status not in ("MATCH","UNLIMITED_OK","LEGACY_EXPIRY_MATCH","EXPIRED","EXPIRED_ARCHIVED"):
                excluded+=1
            continue
        sid=row["subscription_id"]
        action="repair" if status in ("EXPIRY_DIFFERS","TERMS_DIFFER") else "recover"
        if len(plans)>=MAX_PUSH:
            remaining+=1
            continue
        try:
            if action=="recover":
                with closing(sqlite3.connect(path,timeout=10)) as db:
                    db.row_factory=sqlite3.Row
                    original=facts(db,sid,owner_for(path,sid),time.time_ns()//1000000)
                if original[2][0] and original[5]["used_bytes"]>0:
                    raise ValueError("Finite quota requires review")
            plans.append(preview(path,action,sid,api_factory))
        except (ValueError,TypeError,sqlite3.Error):
            excluded+=1
    return {"action":"push","plans":plans,"excluded":excluded,"remaining":remaining}


def push_apply(path,plan,api_factory):
    import fcntl
    from pathlib import Path
    plans=plan["plans"]
    ids=[p["sid"] for p in plans]
    if not 1<=len(ids)<=MAX_PUSH or len(ids)!=len(set(ids)) or any(p["action"] not in ("repair","recover") for p in plans):
        raise ValueError("Invalid synchronization plan")
    with Path(path).with_name(".admin-sync-push.lock").open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return "Синхронизация уже выполняется."
        if any(p["action"]=="repair" for p in plans) and os.environ.get("VPN4US_LIFECYCLE_REPAIR_ACTIVATED")!="1":
            return "Запись в панель не разрешена на сервере. Изменений нет."
        if any(p["action"]=="recover" for p in plans) and os.environ.get("VPN4US_MISSING_RESTORE_ACTIVATED")!="1":
            return "Восстановление не разрешено на сервере. Изменений нет."
        for p in plans:
            if preview(path,p["action"],p["sid"],api_factory)!=p:
                raise ValueError("Preview changed")
        done=0
        for p in plans:
            try:
                result=apply(path,p,api_factory)
            except Exception:
                result="REVIEW"
            if result not in ("EXPIRY_REPAIRED","TERMS_REPAIRED","MISSING_RESTORED"):
                return f"Выполнено: {done} из {len(plans)}. Следующий ключ требует проверки. Остальные не изменены."
            done+=1
        return f"БД → Панель: выполнено {done} из {len(plans)}. Требуют проверки: {plan['excluded']}. Отложено: {plan['remaining']}."
