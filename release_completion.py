"""Root-published completion events, safe to read by a separate bot-user job."""
import json
import re
from pathlib import Path
from datetime import datetime, timezone

from release_manifest import SHA40, require
import release_transaction as tx

EVENT_ID = re.compile(r"[0-9a-f]{32}")
OUTCOMES = {"succeeded", "failed", "recovery_required"}


def validate(event):
    require(isinstance(event,dict) and set(event)=={"id","action","revision","outcome","installed","at"}, "Invalid completion event")
    require(isinstance(event["id"],str) and EVENT_ID.fullmatch(event["id"]), "Invalid event id")
    require(event["action"] in ("install","rollback") and event["outcome"] in OUTCOMES, "Invalid outcome")
    for key in ("revision","installed"):
        require(isinstance(event[key],str) and SHA40.fullmatch(event[key]), "Invalid revision")
    when=datetime.fromisoformat(event["at"])
    require(when.tzinfo is not None, "Missing timezone")
    return event


def publish(directory, gid, event_id, action, revision, outcome, installed):
    directory=tx.trusted_directory(directory)
    event=validate({"id":event_id,"action":action,"revision":revision,"outcome":outcome,
                    "installed":installed,"at":datetime.now(timezone.utc).isoformat()})
    path=directory/(event_id+".json")
    require(not path.exists() and not path.is_symlink(),"Duplicate completion id")
    tx.atomic_write(path,json.dumps(event,separators=(",",":")).encode(),0o640,
                    (directory.stat().st_uid,gid))
    return path
