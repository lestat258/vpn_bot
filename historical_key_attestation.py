"""Explicit local confirmation of a managed historical key, never a fake issue.

Preview and confirmation perform read-only panel requests. Only a previously
managed, currently enabled client with exact identity, terms and supported
snapshot can be enrolled. The proof authorizes traffic/snapshot collection and
operator recovery, NOT native-only deletion, archive or parameter edits.
Legacy auth/password/group options receive a separate traffic-only proof,
which never authorizes panel writes or recovery (including on rollback).
"""
import argparse
import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from admin_key_removal import target as native_target, configured_servers
from key_inventory import identity, index_snapshot, overlaps
from subscription_renewal import renewal_lock
from subscription_expiry_evidence import compatible, reference, record


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS historical_key_attestations(
        subscription_id INTEGER PRIMARY KEY,
        identity_digest TEXT NOT NULL,
        confirmed_end TEXT NOT NULL,
        confirmed_expiry_ms INTEGER NOT NULL,
        confirmed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE TABLE IF NOT EXISTS historical_traffic_attestations(
        subscription_id INTEGER PRIMARY KEY,
        identity_digest TEXT NOT NULL,
        confirmed_end TEXT NOT NULL,
        confirmed_expiry_ms INTEGER NOT NULL,
        confirmed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")


def table(db,name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,default=str).encode()).hexdigest()


def candidate(db,sid,owner):
    row=db.execute("""SELECT s.id,s.telegram_id,s.server_id,s.xui_email,s.xui_client_uid,s.xui_subid,
            s.end_date,s.tariff_id,s.is_active,s.auto_renew,v.url,v.api_token
        FROM subscriptions s JOIN servers v ON v.id=s.server_id
        WHERE s.id=? AND s.telegram_id=? AND s.managed_by_vpn4us=1 AND v.is_active=1""",(sid,owner)).fetchone()
    if not row:
        raise ValueError("Not a managed historical key")
    key=dict(row)
    ident=identity(key["xui_email"],key["xui_client_uid"],key["xui_subid"])
    if not all(ident) or tuple(key[x] for x in ("xui_email","xui_client_uid","xui_subid"))!=ident or not ident[0].casefold().startswith(("user_","site_")):
        raise ValueError("Historical identity not confirmed")
    if not key["url"] or not key["api_token"]:
        raise ValueError("Panel unavailable")
    # Never bypass a conflicting native issuance record.
    if db.execute("""SELECT 1 FROM vpn4us_issue_journal WHERE subscription_id=?
        OR lower(email)=lower(?) OR client_uuid=? OR subid=?
        OR (telegram_id=? AND state IN ('prepared','review')) LIMIT 1""",
        (sid,*ident,owner)).fetchone():
        raise ValueError("Native issuance history exists or conflicts")
    memberships=tuple(tuple(r) for r in db.execute(
        "SELECT server_id,inbound_id FROM subscription_inbound_memberships WHERE subscription_id=? ORDER BY server_id,inbound_id",(sid,)))
    ids=tuple(i for _,i in memberships)
    if not ids or len(set(ids))!=len(ids) or any(s!=key["server_id"] or type(i) is not int or i<=0 for s,i in memberships):
        raise ValueError("Memberships unconfirmed")
    if db.execute("""SELECT 1 FROM subscriptions WHERE id<>? AND
        (lower(xui_email)=lower(?) OR xui_client_uid=? OR xui_subid=?) LIMIT 1""",(sid,*ident)).fetchone():
        raise ValueError("Duplicate local identity")
    return key,ids


def identity_digest(db,key,ids):
    link=db.execute("SELECT sub_url FROM subscriptions WHERE id=?",(key["id"],)).fetchone()[0]
    if not isinstance(link,str) or not link.startswith("https://"):
        raise ValueError("Subscription link unavailable")
    return digest([key["id"],key["telegram_id"],key["server_id"],key["url"],
                   key["xui_email"],key["xui_client_uid"],key["xui_subid"],ids,link])


def confirmed_target(db,sid,owner,*,allow_traffic_only=False):
    try:
        return native_target(db,sid,owner)
    except ValueError:
        proof=None
        if table(db,"historical_key_attestations"):
            proof=db.execute("SELECT identity_digest FROM historical_key_attestations WHERE subscription_id=?",(sid,)).fetchone()
        if not proof and allow_traffic_only and table(db,"historical_traffic_attestations"):
            proof=db.execute("SELECT identity_digest FROM historical_traffic_attestations WHERE subscription_id=?",(sid,)).fetchone()
        if not proof:
            raise
    key,ids=candidate(db,sid,owner)
    if proof[0]!=identity_digest(db,key,ids):
        raise ValueError("Historical confirmation no longer matches identity")
    return key,ids


def already_confirmed(db,sid):
    return any(table(db,name) and db.execute(
        "SELECT 1 FROM "+name+" WHERE subscription_id=?",(sid,)).fetchone() is not None
        for name in ("historical_key_attestations","historical_traffic_attestations"))


def traffic_only(db,sid):
    return table(db,"historical_traffic_attestations") and db.execute(
        "SELECT 1 FROM historical_traffic_attestations WHERE subscription_id=?",(sid,)).fetchone() is not None


def local_facts(db,sid,owner):
    from lifecycle_sync import eligible_terms
    key,ids=candidate(db,sid,owner)
    if already_confirmed(db,sid):
        raise ValueError("Already confirmed")
    _,_,limits,previous=eligible_terms(db,key,ids,owner)
    if previous is None or not isinstance(previous,(int,float)) or previous<0:
        raise ValueError("Traffic not established")
    return key,ids,limits,previous,configured_servers(db),identity_digest(db,key,ids)


def attest(path,sid,owner,api_factory,*,expected=None,clock=None):
    """Without expected fingerprint: preview only. Confirmation writes only local evidence."""
    from lifecycle_sync import tx,save_traffic
    from admin_key_edit import assert_supported,verified_state
    from expired_key_archive import read_snapshot
    from inbound_policy import select_for_restore,select_for_server,dynamic_enabled
    from missing_key_restore import store_backup,invalidate,table as backup_table
    now=(clock or (lambda:time.time_ns()//1000000))()
    with renewal_lock(path,sid):
        with closing(sqlite3.connect(path,timeout=10)) as db:
            db.row_factory=sqlite3.Row
            original=local_facts(db,sid,owner)
            key,ids,limits,previous,servers,bound=original
            known=reference(db,sid,key["end_date"])
        api=api_factory(url=key["url"],api_token=key["api_token"])
        try:
            assert_supported(api)
            before,used=verified_state(api,key,ids)
            expiry=before["expiryTime"]
            if not compatible(key["end_date"],expiry) or (known is not None and abs(known-expiry)>1):
                raise ValueError("Expiry differs")
            if expiry and expiry<=now:
                raise ValueError("Expired key")
            if (before["totalGB"],before["limitIp"])!=limits:
                raise ValueError("Limits differ")
            rows=api.get_inbounds(use_cache=False)
            selected=select_for_restore(path,key["server_id"],rows,ids) if dynamic_enabled() else select_for_server(path,key["server_id"],rows)
            if tuple(sorted(selected))!=ids:
                raise ValueError("Inbound policy differs")
            ident=identity(key["xui_email"],key["xui_client_uid"],key["xui_subid"])
            # Check every configured panel, including inactive ones, for identity reuse.
            for server_id,url,token,_ in servers:
                if not url or not token:
                    raise ValueError("Panel unavailable")
                if server_id==key["server_id"]:
                    continue
                other=api_factory(url=url,api_token=token)
                try:
                    for peer in index_snapshot(other.get_inbounds(use_cache=False)):
                        if overlaps(ident,peer) or peer[0].casefold()==ident[0].casefold():
                            raise ValueError("Identity present on another panel")
                finally:
                    other.session.close()
            saved=read_snapshot(api,key,ids,limits,max(previous,used/1024**3),expiry,
                                enabled=True,allow_legacy_traffic=True)
            restricted=saved.get("traffic_only",False)
            if restricted:
                repeated=read_snapshot(api,key,ids,limits,max(previous,used/1024**3),expiry,
                                       enabled=True,allow_legacy_traffic=True)
                if (not repeated.get("traffic_only") or repeated["option_digest"]!=saved["option_digest"]
                    or repeated["used_bytes"]<saved["used_bytes"]):
                    raise ValueError("Legacy options changed during confirmation")
                saved=repeated
            after,after_used=verified_state(api,key,ids)
            if before!=after or after_used<saved["used_bytes"]:
                raise ValueError("Panel settings changed during confirmation")
            saved["used_bytes"]=after_used
            proof_material=saved["option_digest"] if restricted else saved["client_json"]
            receipt={"subscription_id":sid,"expiry_ms":expiry,"server_id":key["server_id"],
                     "inbounds":list(ids),"fingerprint":digest([bound,key["end_date"],limits,servers,proof_material])}
            if restricted:
                receipt["scope"]="traffic_only"
            if expected is None:
                return receipt
            if expected!=receipt["fingerprint"]:
                raise ValueError("Confirmation stale")
            with tx(path) as db:
                if local_facts(db,sid,owner)!=original or reference(db,sid,key["end_date"])!=known:
                    raise ValueError("Local state changed")
                proof_table="historical_traffic_attestations" if restricted else "historical_key_attestations"
                if not table(db,proof_table) or not backup_table(db,"active_key_snapshots"):
                    raise ValueError("Confirmation schema unavailable")
                if expiry and expiry<=(clock or (lambda:time.time_ns()//1000000))():
                    raise ValueError("Expiry crossed")
                if not save_traffic(db,sid,after_used,previous):
                    raise ValueError("Traffic decreased")
                record(db,sid,key["end_date"],expiry,"operator_historical_attestation")
                if restricted:
                    invalidate(db,sid)
                elif not store_backup(db,key,ids,limits,expiry,now,saved):
                    raise ValueError("Backup not saved")
                db.execute("INSERT INTO "+proof_table+
                    "(subscription_id,identity_digest,confirmed_end,confirmed_expiry_ms) VALUES(?,?,?,?)",
                    (sid,bound,key["end_date"],expiry))
            return receipt
        finally:
            api.session.close()


def main():
    from runtime_config import DB_PATH
    from xui_client import XUIClient
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key",type=int,required=True)
    parser.add_argument("--confirm",help="Exact fingerprint from a preceding preview")
    args=parser.parse_args()
    with closing(sqlite3.connect(Path(DB_PATH).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        row=db.execute("SELECT telegram_id FROM subscriptions WHERE id=?",(args.key,)).fetchone()
    if not row:
        raise SystemExit("Key not found")
    try:
        receipt=attest(DB_PATH,args.key,row[0],XUIClient,expected=args.confirm)
    except Exception as exc:
        # No client credentials, tokens or URLs in CLI output.
        raise SystemExit("Historical confirmation blocked: "+type(exc).__name__) from None
    print(json.dumps({"state":"CONFIRMED" if args.confirm else "PREVIEW",**receipt}))


if __name__=="__main__":
    main()
