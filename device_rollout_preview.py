"""Operator-only read-only rollout inventory; never changes panel limits.

Only active, bot-managed subscriptions are considered. No user identifiers,
subscription links, API tokens, UUIDs, HWIDs or request URLs in output.
Unknown state is not permission to migrate. A preview is not an atomic
guarantee that the registry cannot change later.
"""
from collections import Counter
from contextlib import closing
import logging
from pathlib import Path
import sqlite3

from device_migration import preview
from manual_key_terms import is_admin_tariff
from tariff_visibility import special
from tariff_device_limits import issued_unlimited

STABLE_PATH=Path("/var/lib/vpn4us/data/data.db")


def inventory(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        flags=dict(db.execute("SELECT key,value FROM settings WHERE key IN ('hwid_new_keys','hwid_notices_enabled')"))
        rows=db.execute("""SELECT s.id,s.telegram_id,s.tariff_id,t.name FROM subscriptions s
            LEFT JOIN tariffs t ON t.id=s.tariff_id
            WHERE s.managed_by_vpn4us=1 AND s.is_active=1 ORDER BY s.id""").fetchall()
        targets=[]
        for sid,owner,tariff,name in rows:
            scope=special(db,tariff)
            if name is None:
                status="held"
            elif is_admin_tariff(name) or (scope and scope[0]=="manual") or issued_unlimited(db,sid):
                status="exempt"
            else:
                status=None
            targets.append((sid,owner,status))
    return flags,targets


def hold_reason(exc):
    """Fixed labels only; exception values can include sensitive input."""
    reasons={
        "Unverified owner":"ownership_or_server",
        "Incomplete key identity or server configuration":"identity",
        "Conflicting local key identity":"identity_conflict",
        "Conflicting local memberships":"membership",
        "Duplicate memberships":"membership",
        "Owner or membership missing":"membership",
        "Archived key must be restored before editing":"archived",
        "Key operation requires reconciliation":"pending_operation",
        "Open renewal for this key":"pending_renewal",
        "Payment fulfillment requires reconciliation":"pending_payment",
        "Inactive or pending operation":"inactive_or_pending",
        "Client unavailable or membership mismatch":"panel_membership_or_disabled",
        "Panel version unconfirmed":"panel_version",
        "Panel version does not support verified partial update":"panel_version",
        "Expiry mismatch":"expiry",
        "Expired or unlimited subscription":"expired_or_unlimited",
        "Snapshot changed":"changed_during_check",
        "Device identity unavailable":"device_identity",
        "Cannot read client":"panel_client_unavailable",
    }
    return reasons.get(str(exc),"other_verification") if isinstance(exc,ValueError) else "verification_error"


def report(path,*,read=preview,emit=print,details=False):
    flags,targets=inventory(path)
    emit("NEW KEY LIMIT:", "5" if flags.get("hwid_new_keys")=="5" else "OFF")
    emit("NOTICES:", "ON" if flags.get("hwid_notices_enabled")=="1" else "OFF")
    counts=Counter()
    for sid,owner,status in targets:
        row=None
        reason="local_tariff" if status=="held" else None
        if status is None:
            try:
                row=read(path,sid,owner)
                status=row["decision"]
                if status not in ("already","custom","candidate","no_devices","full_or_over"):
                    raise ValueError("Unrecognized decision")
            except Exception as exc:
                row=None
                status="held"
                reason=hold_reason(exc)
        counts[status]+=1
        if row is None:
            if details and status=="held":
                emit("ID",sid,status,reason)
            else:
                emit("ID",sid,status)
        else:
            emit("ID",sid,"limit",row["limit"],"registered",row["registered"],status)
    emit("TOTAL",len(targets))
    for name in ("candidate","already","custom","no_devices","full_or_over","exempt","held"):
        emit(name,counts[name])
    return counts


def main():
    # The installed stable database is the only supported CLI target.
    from runtime_config import DB_PATH
    if Path(DB_PATH).resolve()!=STABLE_PATH or not STABLE_PATH.is_file():
        raise ValueError("Run only with the installed STABLE service environment")
    for name in ("httpx","httpcore","urllib3","requests"):
        logging.getLogger(name).setLevel(logging.WARNING)
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument("--details",action="store_true")
    report(STABLE_PATH,details=parser.parse_args().details)


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print("PREVIEW HELD:",type(exc).__name__)
        raise SystemExit(1) from None
