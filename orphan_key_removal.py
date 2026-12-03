"""Explicit, single-client orphan removal. Never called by a worker.

A prefix is a discovery hint, not proof of ownership. All local history,
issue journals, and every configured panel must be checked before POST.
An uncertain result is held permanently for operator reconciliation.
"""
import fcntl
import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from admin_key_removal import configured_servers,verify_memberships,absent_on_panel,tx
from admin_key_edit import assert_supported
from key_inventory import identity,overlaps,label,index_snapshot
from subscription_renewal import client_state


def activated():
    return os.environ.get("VPN4US_ORPHAN_REMOVE_ACTIVATED")=="1"


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS orphan_key_removals(
        fingerprint TEXT PRIMARY KEY, server_id INTEGER NOT NULL,
        identity_digest TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('applying','done','review')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ux_orphan_identity
        ON orphan_key_removals(identity_digest)""")


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,default=str).encode()).hexdigest()


def validate_id(fingerprint):
    if not isinstance(fingerprint,str) or not re.fullmatch(r"[a-f0-9]{16}",fingerprint):
        raise ValueError("Invalid candidate fingerprint")


def local_refs(db):
    # Include inactive, migrated, unassigned and removed subscriptions.
    rows=list(db.execute("SELECT xui_email,xui_client_uid,xui_subid FROM subscriptions"))
    # Prepared/review issuance could be a successful write with no local subscription.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='vpn4us_issue_journal'").fetchone():
        raise ValueError("Issue history unavailable")
    if db.execute("SELECT 1 FROM vpn4us_issue_journal WHERE state IN ('prepared','review') LIMIT 1").fetchone():
        raise ValueError("Unresolved issuance; no orphan deletion")
    rows.extend(db.execute("SELECT email,client_uuid,subid FROM vpn4us_issue_journal"))
    return [identity(*r) for r in rows]


def conflicts(key,refs):
    return any(overlaps(key,r) or (key[0] and r[0] and key[0].casefold()==r[0].casefold()) for r in refs)


def check_journal(db,fingerprint,key):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='orphan_key_removals'").fetchone():
        if db.execute("SELECT 1 FROM orphan_key_removals WHERE fingerprint=? OR identity_digest=?",
                      (fingerprint,digest(key))).fetchone():
            raise ValueError("Previous removal requires review")


def panel_inventory(api):
    rows=api.get_inbounds(use_cache=False)
    groups=index_snapshot(rows)
    # Reject inconsistent UUID aliases instead of silently ignoring them.
    for row in rows:
        settings=row["settings"]
        if isinstance(settings,str):
            settings=json.loads(settings)
        for c in settings["clients"]:
            alias=c.get("uuid")
            if alias and alias!=c.get("id"):
                raise ValueError("Ambiguous panel UUID")
    return rows,groups


def collect(path,api_factory):
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN")
        refs=local_refs(db)
        servers=configured_servers(db)
    if not servers:
        raise ValueError("No configured panels")
    panels={}
    for sid,url,token,active in servers:
        if not url or not token:
            raise ValueError("Panel unavailable")
        api=api_factory(url=url,api_token=token)
        try:
            rows,groups=panel_inventory(api)
            panels[sid]=(rows,groups)
        finally:
            api.session.close()
    return refs,servers,panels


def candidate_list(path,api_factory=None):
    """Live names for authenticated admin screens only; no credentials."""
    if api_factory is None:
        from xui_client import XUIClient
        api_factory=XUIClient
    refs,servers,panels=collect(path,api_factory)
    active={s[0] for s in servers if s[3]==1}
    candidates=[]
    with closing(sqlite3.connect(path)) as db:
        if configured_servers(db)!=servers:
            raise ValueError("Panel configuration changed")
        refs=local_refs(db)
        for sid,(_,groups) in panels.items():
            if sid not in active:
                continue
            for key,ids in groups.items():
                email=key[0]
                if (not all(key) or not email.casefold().startswith(("user_","site_"))
                    or len(email)>250 or any(ord(c)<32 or ord(c)==127 for c in email)
                    or not ids or len(ids)!=len(set(ids)) or conflicts(key,refs)):
                    continue
                if sum(1 for _,other_groups in panels.values() for other in other_groups if conflicts(key,[other]))!=1:
                    continue
                fp=label(sid,key)
                try:
                    check_journal(db,fp,key)
                except ValueError:
                    continue
                candidates.append({"server_id":sid,"email":email,"fingerprint":fp,"inbounds":sorted(ids)})
    return sorted(candidates,key=lambda r:(r["server_id"],r["email"].casefold()))


def resolve(path,fingerprint,api_factory):
    validate_id(fingerprint)
    refs,servers,panels=collect(path,api_factory)
    hits=[(sid,key,tuple(sorted(ids))) for sid,(_,groups) in panels.items()
          for key,ids in groups.items() if label(sid,key)==fingerprint]
    if len(hits)!=1:
        raise ValueError("Candidate unavailable or ambiguous")
    sid,key,ids=hits[0]
    email,uid,subid=key
    if not all(key) or not email.casefold().startswith(("user_","site_")):
        raise ValueError("Protected client")
    if len(email)>250 or any(ord(c)<32 or ord(c)==127 for c in email):
        raise ValueError("Unsupported name")
    if conflicts(key,refs) or not ids or len(ids)!=len(set(ids)):
        raise ValueError("Client linked to database or ambiguous")
    if sum(1 for _,groups in panels.values() for other in groups if conflicts(key,[other]))!=1:
        raise ValueError("Conflicting identity on panels")
    server=next(s for s in servers if s[0]==sid)
    if server[3]!=1:
        raise ValueError("Server inactive")
    proof={"xui_email":email,"xui_client_uid":uid,"xui_subid":subid}
    verify_memberships(panels[sid][0],proof,ids)
    with closing(sqlite3.connect(path)) as db:
        if configured_servers(db)!=servers or conflicts(key,local_refs(db)):
            raise ValueError("Database changed")
        check_journal(db,fingerprint,key)
    api=api_factory(url=server[1],api_token=server[2])
    try:
        assert_supported(api)
        client,actual,used=client_state(api,email,uid,subid)
        if actual!=ids or type(used) is not int or used<0:
            raise ValueError("Incomplete panel record")
        if type(client["expiryTime"]) is not int or client["expiryTime"]<0:
            raise ValueError("Unsupported expiry")
        verify_memberships(api.get_inbounds(use_cache=False),proof,ids)
    finally:
        api.session.close()
    # Do not expose credentials in a receipt. A digest binds all relevant state.
    receipt={"fingerprint":fingerprint,"server_id":sid,"email":email,
             "inbounds":list(ids),"enabled":client["enable"],"expiry_ms":client["expiryTime"],
             "used_bytes":used,"digest":digest([servers,key,ids,client,used])}
    return receipt,server,key,ids


def preview(path,fingerprint,api_factory=None):
    if api_factory is None:
        from xui_client import XUIClient
        api_factory=XUIClient
    return resolve(path,fingerprint,api_factory)[0]


def remove(path,receipt,api_factory=None):
    if api_factory is None:
        from xui_client import XUIClient
        api_factory=XUIClient
    if not activated():
        return "ORPHAN_REMOVE_DISABLED"
    fingerprint=receipt["fingerprint"]
    validate_id(fingerprint)
    with Path(path).with_name(".orphan-removal.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        current,server,key,ids=resolve(path,fingerprint,api_factory)
        if current!=receipt:
            raise ValueError("Confirmation stale")
        with tx(path) as db:
            if conflicts(key,local_refs(db)) or server not in configured_servers(db):
                raise ValueError("Database changed")
            ensure_schema(db)
            check_journal(db,fingerprint,key)
            db.execute("INSERT INTO orphan_key_removals(fingerprint,server_id,identity_digest,state) VALUES(?,?,?,'applying')",
                       (fingerprint,server[0],digest(key)))
        proof={"xui_email":key[0],"xui_client_uid":key[1],"xui_subid":key[2]}
        api=api_factory(url=server[1],api_token=server[2])
        try:
            # Keep DB writers out during the final check and one POST.
            with tx(path) as db:
                if not activated() or conflicts(key,local_refs(db)) or server not in configured_servers(db):
                    raise ValueError("Removal permission changed")
                if db.execute("SELECT state FROM orphan_key_removals WHERE fingerprint=?",(fingerprint,)).fetchone()[0]!="applying":
                    raise ValueError("Journal changed")
                assert_supported(api)
                client,actual,used=client_state(api,*key)
                if actual!=ids or digest([configured_servers(db),key,ids,client,used])!=receipt["digest"]:
                    raise ValueError("Client changed")
                verify_memberships(api.get_inbounds(use_cache=False),proof,ids)
                reply=api._request("POST","/panel/api/clients/del/"+quote(key[0],safe="")+"?keepTraffic=1",retries=1)
                if not isinstance(reply,dict) or reply.get("success") is not True:
                    raise ValueError("Deletion not confirmed")
                if isinstance(reply.get("obj"),dict) and any(reply["obj"].get(k) for k in ("pendingNode","pendingNodes","pendingNodeSync")):
                    raise ValueError("Panel propagation pending")
                absent_on_panel(api,proof,ids)
                if db.execute("UPDATE orphan_key_removals SET state='done',updated_at=CURRENT_TIMESTAMP WHERE fingerprint=? AND state='applying'",(fingerprint,)).rowcount!=1:
                    raise ValueError("Journal changed")
            return "ORPHAN_REMOVED"
        except Exception:
            with tx(path) as db:
                db.execute("UPDATE orphan_key_removals SET state='review',updated_at=CURRENT_TIMESTAMP WHERE fingerprint=? AND state='applying'",(fingerprint,))
            return "ORPHAN_REMOVE_REVIEW"
        finally:
            api.session.close()
