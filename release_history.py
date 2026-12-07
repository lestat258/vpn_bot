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


def bounds(events, number):
    if type(number) is not int or number<0:
        raise ValueError("Invalid page")
    total=max(1,(len(events)+PAGE_SIZE-1)//PAGE_SIZE)
    return min(number,total-1),total


async def page_notes(events,number,*,loader=None):
    """Resolve labels only for exact successful installations with a known base.

    No guessed historical versions; never query a mutable branch. Missing
    metadata is a normal SHA-only history entry, not a history failure.
    """
    import asyncio
    if loader is None:
        from release_notes import lookup as loader
    number,_=bounds(events,number)
    visible=events[number*PAGE_SIZE:(number+1)*PAGE_SIZE]
    wanted={e[k] for e in visible for k in ("revision","installed")}
    pairs={}
    for i,e in enumerate(events[:-1]):
        target=e["installed"]
        prior=events[i+1]["installed"]
        if (target in wanted and e["action"]=="install" and
                e["outcome"]=="succeeded" and e["revision"]==target and prior!=target):
            pairs.setdefault(target,prior)
    async def resolve(target,prior):
        try:
            result=await asyncio.wait_for(loader(prior,target),7)
            if (isinstance(result,dict) and result.get("base")==prior and
                    re.fullmatch(r"V[1-9][0-9]{0,5}",result.get("version","")) and
                    isinstance(result.get("changes"),list) and result["changes"] and
                    isinstance(result["changes"][0],str)):
                return target,(result["version"],result["changes"][0][:180],len(result["changes"]))
        except (OSError,ValueError,TypeError,TimeoutError):
            pass
        return target,None
    return {target:note for target,note in await asyncio.gather(
        *(resolve(target,prior) for target,prior in pairs.items())) if note is not None}


def page(events, number, *, notes=None):
    number,total=bounds(events,number)
    notes=notes or {}
    def revision_label(sha):
        return (notes[sha][0]+" · " if sha in notes else "")+sha[:12]
    lines=["📋 История обновлений VPN4US","",
           f"Операций: {len(events)} · Страница {number+1}/{total} (МСК)",""]
    labels={"succeeded":"✅ Успешно","failed":"⚠️ Ошибка",
            "recovery_required":"❌ Требуется восстановление"}
    for e in events[number*PAGE_SIZE:(number+1)*PAGE_SIZE]:
        action="Установка" if e["action"]=="install" else "Откат"
        when=datetime.fromisoformat(e["at"]).astimezone(MSK)
        requested,installed=e["revision"],e["installed"]
        lines.append(f"{when:%d.%m.%Y %H:%M} · {action}")
        if requested==installed:
            lines.append("Ревизия: "+revision_label(installed))
        else:
            lines.append("Ревизия: "+revision_label(requested)+" → "+revision_label(installed))
        lines.append(labels[e["outcome"]])
        if e["action"]=="install" and e["outcome"]=="succeeded" and installed==requested and installed in notes:
            _,summary,count=notes[installed]
            lines.append(summary+ (f" (+{count-1} изменений)" if count>1 else ""))
        lines.append("")
    if not events:
        lines.append("Завершённых операций в журнале пока нет.")
    lines.append("История ведётся с момента подключения уведомлений.")
    return "\n".join(lines),number,total
