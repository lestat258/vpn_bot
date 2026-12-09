"""One-time adoption of existing identity-proven keys into the shared registry.

Old proof tables are read solely as migration evidence; no new proof is issued.
Existing rows remain intact for rollback. Never import an unknown panel client.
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


def attest(*args,**kwargs):
    """Retired operator entry point; no new legacy proofs may be created."""
    raise ValueError("Legacy attestation retired; use explicit batch adoption")


def adoption_preview(path, subscription_ids, api_factory, *, _evidence=None):
    """One-time migration preflight. No panel or database writes.

    Existing ownership evidence is checked anew against every configured panel.
    Non-managed rows, deleted subscriptions and prefix-only panel clients
    cannot be enrolled. Returned receipts contain no connection credentials.
    """
    from admin_key_removal import blocked as removed
    from lifecycle_sync import eligible_terms
    from admin_key_edit import assert_supported, verified_state
    from expired_key_archive import read_snapshot
    from expired_key_restore import client_options, options_match
    from subscription_expiry_evidence import matches
    if not subscription_ids or any(type(sid) is not int or sid<=0 for sid in subscription_ids):
        raise ValueError("Invalid migration selection")
    if len(set(subscription_ids))!=len(subscription_ids):
        raise ValueError("Duplicate migration selection")
    results=[]
    for sid in sorted(subscription_ids):
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
            db.row_factory=sqlite3.Row
            row=db.execute("SELECT telegram_id FROM subscriptions WHERE id=? AND is_active=1 AND managed_by_vpn4us=1",(sid,)).fetchone()
            if not row or removed(db,sid):
                raise ValueError("Migration target is not active and managed")
            owner=row[0]
            key,ids=candidate(db,sid,owner)
            if confirmed_target(db,sid,owner,allow_traffic_only=True)!=(key,ids):
                raise ValueError("Existing identity proof mismatch")
            bound=identity_digest(db,key,ids)
            _,_,limits,previous=eligible_terms(db,key,ids,owner)
            servers=configured_servers(db)
            known=reference(db,sid,key["end_date"])
        api=api_factory(url=key["url"],api_token=key["api_token"])
        try:
            assert_supported(api)
            before,used=verified_state(api,key,ids)
            expiry=before["expiryTime"]
            if known is None or expiry<0 or (expiry and expiry<=time.time_ns()//1000000):
                raise ValueError("Active expiry evidence missing")
            with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
                if not matches(db,sid,key["end_date"],expiry):
                    raise ValueError("Expiry differs")
            if (before["totalGB"],before["limitIp"])!=limits:
                raise ValueError("Limits differ")
            if previous is None or used+1<round(previous*1024**3):
                raise ValueError("Traffic evidence differs")
            ident=identity(key["xui_email"],key["xui_client_uid"],key["xui_subid"])
            for server_id,url,token,_ in servers:
                if not url or not token:
                    raise ValueError("Panel unavailable")
                if server_id==key["server_id"]:
                    continue
                other=api_factory(url=url,api_token=token)
                try:
                    if any(overlaps(ident,peer) or peer[0].casefold()==ident[0].casefold()
                           for peer in index_snapshot(other.get_inbounds(use_cache=False))):
                        raise ValueError("Conflicting identity on another panel")
                finally:
                    other.session.close()
            snapshot=read_snapshot(api,key,ids,limits,max(previous,used/1024**3),expiry,
                                   enabled=True)
            after,after_used=verified_state(api,key,ids)
            if ({k:v for k,v in before.items() if k not in ("updatedAt","updated_at")}
                !={k:v for k,v in after.items() if k not in ("updatedAt","updated_at")}
                or after_used<snapshot["used_bytes"]):
                raise ValueError("Panel changed during migration preview")
            options=client_options(after)
            rows=api.get_inbounds(use_cache=False)
            from admin_key_removal import verify_memberships
            verify_memberships(rows,key,ids)
            per_inbound={}
            option_matches={}
            for inbound in rows:
                if inbound["id"] not in ids:
                    continue
                settings=inbound["settings"]
                if isinstance(settings,str):
                    settings=json.loads(settings)
                item=next(c for c in settings["clients"] if c.get("email")==key["xui_email"])
                local_options=client_options(item)
                per_inbound[str(inbound["id"])]=sorted(local_options)
                expected=dict(options)
                if "group" not in local_options:
                    expected.pop("group",None)
                option_matches[str(inbound["id"])]=local_options==expected
            with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
                db.row_factory=sqlite3.Row
                if (candidate(db,sid,owner)!=(key,ids)
                    or identity_digest(db,key,ids)!=bound
                    or confirmed_target(db,sid,owner,allow_traffic_only=True)!=(key,ids)
                    or eligible_terms(db,key,ids,owner)[2]!=limits
                    or configured_servers(db)!=servers
                    or reference(db,sid,key["end_date"])!=known
                    or removed(db,sid)):
                    raise ValueError("Local migration target changed")
            if not all(option_matches.values()) or "client_json" not in snapshot:
                raise ValueError("Restorable client settings not confirmed")
            if _evidence is not None:
                snapshot["used_bytes"]=after_used
                _evidence.append((key,ids,bound,limits,servers,known,snapshot))
            results.append({"subscription_id":sid,"expiry_ms":expiry,"inbounds":list(ids),
                            "options":sorted(options),"group_global_only":options.get("group")=="GLOBAL_ONLY",
                            "per_inbound_options":per_inbound,"options_match":option_matches,
                            "snapshot_restorable":True})
        finally:
            api.session.close()
    return results


def adopt_batch(path, subscription_ids, api_factory):
    """Explicit one-time registration, not a new remote issuance.

    All selected identities are verified before a single local transaction.
    Caller must quiesce bot services for live use and coordinate code rollback.
    Existing migration evidence is retained as audit/rollback material.
    """
    from contextlib import ExitStack
    from lifecycle_sync import eligible_terms, tx, save_traffic
    from admin_key_removal import blocked as removed
    from missing_key_restore import store_backup
    from inbound_policy import select_for_restore
    from subscription_expiry_evidence import matches
    from expired_key_restore import snapshot_payload

    selected=tuple(sorted(subscription_ids))
    if not selected or len(set(selected))!=len(selected):
        raise ValueError("Invalid adoption selection")
    with ExitStack() as locks:
        for sid in selected:
            locks.enter_context(renewal_lock(path,sid))
        evidence=[]
        receipts=adoption_preview(path,selected,api_factory,_evidence=evidence)
        for key,ids,bound,limits,servers,known,snapshot in evidence:
            api=api_factory(url=key["url"],api_token=key["api_token"])
            try:
                if tuple(sorted(select_for_restore(path,key["server_id"],api.get_inbounds(use_cache=False),ids)))!=ids:
                    raise ValueError("Restoration policy differs")
                # Reconfirm saved parameters on fresh reads without issuing a client.
                from expired_key_archive import read_snapshot
                fresh=read_snapshot(api,key,ids,limits,snapshot["used_bytes"]/1024**3,known,enabled=True)
                if (fresh["client_json"]!=snapshot["client_json"] or
                    fresh["inbound_ids_json"]!=snapshot["inbound_ids_json"] or
                    fresh["used_bytes"]<snapshot["used_bytes"]):
                    raise ValueError("Client settings changed before adoption")
                snapshot.update(fresh)
            finally:
                api.session.close()
        with tx(path) as db:
            outstanding={row[0] for row in db.execute("""SELECT s.id FROM subscriptions s
                WHERE s.managed_by_vpn4us=1 AND s.is_active=1
                  AND NOT EXISTS(SELECT 1 FROM vpn4us_issue_journal j
                    WHERE j.subscription_id=s.id AND j.state='verified')""")}
            if outstanding!=set(selected):
                raise ValueError("Migration selection does not cover all unmanaged registry entries")
            now=time.time_ns()//1000000
            for key,ids,bound,limits,servers,known,snapshot in evidence:
                sid,owner=key["id"],key["telegram_id"]
                if (removed(db,sid) or key["is_active"]!=1
                    or confirmed_target(db,sid,owner,allow_traffic_only=True)!=(key,ids)
                    or identity_digest(db,key,ids)!=bound
                    or configured_servers(db)!=servers
                    or reference(db,sid,key["end_date"])!=known
                    or (known and known<=now)):
                    raise ValueError("Adoption evidence changed")
                _,_,current_limits,previous=eligible_terms(db,key,ids,owner)
                if limits!=current_limits:
                    raise ValueError("Subscription terms changed")
                if table(db,"restricted_paid_renewal_ops") and db.execute("""SELECT 1
                    FROM restricted_paid_renewal_ops r LEFT JOIN payment_processing p
                    ON p.payment_id=r.payment_id WHERE r.subscription_id=?
                    AND (r.state<>'local_done' OR COALESCE(p.vpn_state,'')<>'done') LIMIT 1""",(sid,)).fetchone():
                    raise ValueError("Prior renewal needs reconciliation")
                snapshot_payload(key,snapshot,ids,known,enabled=True)
                if not save_traffic(db,sid,snapshot["used_bytes"],previous):
                    raise ValueError("Traffic evidence changed")
                if not store_backup(db,key,ids,limits,known,now,snapshot):
                    raise ValueError("Common recovery snapshot not saved")
                db.execute("""INSERT INTO vpn4us_issue_journal
                    (telegram_id,server_id,email,tariff_id,state,subscription_id,client_uuid,subid,issue_code)
                    VALUES(?,?,?,?,'verified',?,?,?,'adopted_yadrenovpn')""",
                    (owner,key["server_id"],key["xui_email"],key["tariff_id"],sid,
                     key["xui_client_uid"],key["xui_subid"]))
                if native_target(db,sid,owner)!=(key,ids):
                    raise ValueError("Unified ownership registration failed")
        return receipts


if __name__=="__main__":
    raise SystemExit("Legacy attestation retired. Use the verified V34.4 migration procedure.")
