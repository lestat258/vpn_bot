"""Read-only history of independent updater completion events."""
import json
import re
import stat
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

OUTBOX = Path("/var/lib/vpn4us-updater/notice-outbox")
SHA = re.compile(r"[0-9a-f]{40}")
EVENT_ID = re.compile(r"[0-9a-f]{32}")
OUTCOMES = {"succeeded", "failed", "recovery_required"}
MSK = ZoneInfo("Europe/Moscow")
PAGE_SIZE = 8


def validate(event, ident):
    if (not isinstance(event, dict) or set(event) != {"id","action","revision","outcome","installed","at"}
            or event["id"] != ident or not EVENT_ID.fullmatch(ident)
            or event["action"] not in ("install","rollback") or event["outcome"] not in OUTCOMES):
        raise ValueError("Invalid history record")
    for key in ("revision","installed"):
        if not isinstance(event[key],str) or not SHA.fullmatch(event[key]):
            raise ValueError("Invalid revision")
    when=datetime.fromisoformat(event["at"])
    if when.tzinfo is None:
        raise ValueError("Missing timezone")
    return event


def load(directory=OUTBOX, *, owner=0):
    directory=Path(directory)
    info=directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=owner or info.st_mode&0o022:
        raise ValueError("Untrusted history directory")
    events=[]
    for path in directory.glob("*.json"):
        if not EVENT_ID.fullmatch(path.stem):
            continue
        info=path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=owner
                or info.st_mode&0o022 or not 0<info.st_size<=2048):
            raise ValueError("Untrusted history record")
        events.append(validate(json.loads(path.read_bytes()),path.stem))
    return sorted(events,key=lambda e:(datetime.fromisoformat(e["at"]),e["id"]),reverse=True)


def page(events, number):
    if type(number) is not int or number<0:
        raise ValueError("Invalid page")
    total=max(1,(len(events)+PAGE_SIZE-1)//PAGE_SIZE)
    number=min(number,total-1)
    lines=["📋 История обновлений VPN4US","",
           f"Операций: {len(events)} · Страница {number+1}/{total} (МСК)",""]
    labels={"succeeded":"✅ Успешно","failed":"⚠️ Ошибка",
            "recovery_required":"❌ Требуется восстановление"}
    for e in events[number*PAGE_SIZE:(number+1)*PAGE_SIZE]:
        action="Установка" if e["action"]=="install" else "Откат"
        when=datetime.fromisoformat(e["at"]).astimezone(MSK)
        lines.extend([f"{when:%d.%m.%Y %H:%M} · {action}",
                      f"Версия: {e['revision'][:12]} → установлена {e['installed'][:12]}",
                      labels[e["outcome"]],""])
    if not events:
        lines.append("Завершённых операций в журнале пока нет.")
    lines.append("История ведётся с момента подключения уведомлений.")
    return "\n".join(lines),number,total
