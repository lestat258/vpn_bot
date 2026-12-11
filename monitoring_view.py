"""Presentation-only projection of the stored monitor history; no I/O."""
import math
from datetime import datetime
from html import escape
from admin_notice_format import heading
from dashboard_metrics import MSK
from system_monitor import MAX_GAP, classify

METRICS={"cpu":"Процессор","memory":"Оперативная память","disk":"Диск"}
SERVICES={
    "vpn-bot":"Telegram-бот","vpn4us-test-bot":"Telegram-бот",
    "vpn-admin":"Веб-админка","vpn4us-test-admin":"Веб-админка",
    "vpn-webhook":"Платежи и фоновые задачи","vpn4us-test-webhook":"Платежи и фоновые задачи",
    "x-ui":"Панель 3x-ui","vpn4us-test-panel":"Панель 3x-ui",
}
EVENTS={"opened":"Проблема","recovered":"Восстановление","removed":"Исключён из мониторинга",
        "reminder":"Проблема сохраняется","restarted":"Автоматический перезапуск"}
DELIVERY={"pending":"Ожидает отправки","attempted":"Попытка, результат неизвестен",
          "sent":"Отправлено","unconfirmed":"Доставка не подтверждена","not_required":"Не требуется"}


def fmt(stamp):
    try:
        return datetime.fromtimestamp(stamp,MSK).strftime("%d.%m.%Y %H:%M:%S") if stamp is not None else "—"
    except (ValueError,TypeError,OverflowError,OSError):
        return "—"


def recent(stamp,now):
    return type(stamp) in (int,float) and math.isfinite(stamp) and 0<=now-stamp<=MAX_GAP


def identity(key,label):
    parts=key.split(":")
    if key in METRICS:
        return "local","Сервер админки",METRICS[key],0
    if key.startswith("financial:"):
        return "financial","Финансовый контроль",label,4
    if key.startswith("opsworker:"):
        return "workers","Фоновые задачи",label,4
    if key.startswith("opsbackup:"):
        return "backupcheck","Резервирование",label,4
    if key.startswith("opsqueue:"):
        return "operations","Очереди исполнения",label,4
    if key.startswith("routecanary:"):
        return "canary:"+key.split(":",1)[1],label.partition(" · ")[2] or label,"Контрольный HTTPS через туннель",4
    if key.startswith("watchdog:"):
        if len(parts)==3 and parts[1] in ("service","restart"):
            name=SERVICES.get(parts[2],parts[2])
        else:
            name={"watchdog:heartbeat":"Цикл мониторинга","watchdog:backup":"Резервное копирование"}.get(key,label)
        return "watchdog","Системные службы и наблюдатель",name,1
    if parts[0] in ("panel","node") and len(parts)>=2:
        linked=len(parts)>=4 and parts[2]=="linked"
        ident=":".join(parts[1:4] if linked else parts[1:2])
        name=label.partition(" · ")[2] or label
        metric=("Доступность ноды" if linked else "Доступность API") if parts[0]=="panel" else METRICS.get(parts[-1],label)
        return "remote:"+ident,name,metric,3 if linked else 2
    return "other","Другие проверки",label,4


def project(data,now):
    groups={}
    for row in data["states"]:
        key,label=row["key"],row["label"]
        gid,title,name,order=identity(key,label)
        group=groups.setdefault(gid,{"id":gid,"title":title,"order":order,"rows":[]})
        active=bool(row["active"])
        fresh=recent(row["checked_at"],now)
        # A stale reading cannot establish a healthy state, even without an incident.
        raw=row["value"]
        numeric=None
        if key in METRICS or key.startswith("node:"):
            try:
                value=float(raw.rstrip("%")) if raw.endswith("%") else None
                if value is not None and math.isfinite(value) and 0<=value<=100:
                    numeric=value
            except (ValueError,TypeError,AttributeError):
                pass
        status=classify(key,numeric if key in METRICS or key.startswith("node:") else raw)
        tone=("danger" if active else "warning" if not fresh or status in ("unknown","bad","neutral") else "normal")
        group["rows"].append({"name":name,"value":raw if fresh else "Нет свежих данных",
            "previous":raw,"fresh":fresh,"active":active,"status":status if fresh else "unknown",
            "tone":tone,"percent":numeric if fresh else None,"checked_at":fmt(row["checked_at"])})
    out=sorted(groups.values(),key=lambda g:(g["order"],g["title"],g["id"]))
    for g in out:
        rows=g["rows"]
        g["incidents"]=sum(r["active"] for r in rows)
        g["uncertain"]=sum(r["status"]=="unknown" for r in rows)
        g["attention"]=sum(r["status"] in ("bad","neutral") for r in rows)
        stamps={r["checked_at"] for r in rows}
        g["checked_at"]=next(iter(stamps)) if len(stamps)==1 else None
    events=[]
    for e in data["events"]:
        gid,title,name,_=identity(e["key"],e["label"])
        events.append({**e,"title":title,"name":name,"occurred_at":fmt(e["occurred_at"]),
            "kind_label":EVENTS.get(e["kind"],"Событие"),
            "delivery_label":DELIVERY.get(e["delivery"],"Неизвестно")})
    return {"heartbeat":fmt(data["heartbeat"]),"fresh":data["fresh"],"groups":out,"events":events,
            "incidents":sum(g["incidents"] for g in out),"uncertain":sum(g["uncertain"] for g in out),
            "attention":sum(g["attention"] for g in out)}


def notice_message(event):
    """Same display names and event meaning in Telegram and the web journal."""
    _,title,name,_=identity(event["key"],event["label"])
    level="success" if event["kind"]=="recovered" else "warning" if event["kind"] in ("opened","reminder","restarted") else "info"
    headline=EVENTS.get(event["kind"],"Событие")
    return (f"{heading(headline,level)}\n\n"
            f"{escape(title)} · {escape(name)}\n"
            f"Состояние: {escape(event['value'])}\n"
            f"Время: {fmt(event['occurred_at'])} МСК\n\n"
            + ("Подробности: раздел «Сверка с ЮKassa» в админке." if event["key"].startswith("financial:") else "Подробности: раздел «Мониторинг» в админке."))
