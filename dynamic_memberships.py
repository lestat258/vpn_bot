"""Reconcile one verified native client against the live 3X-UI inventory.

Caller holds the existing per-subscription renewal lock. This service is
used by the existing lifecycle cycle and renewal, not a second scheduler.
Only attach is a remote mutation; deleted inbound IDs are local metadata.
"""
import json
import sqlite3
from contextlib import closing
from urllib.parse import quote

from inbound_policy import dynamic_routes, RenewalDeferred
from panel_transport import inbound_snapshot
from subscription_renewal import client_state
from admin_key_removal import target as native_target, configured_servers, verify_memberships
from historical_key_attestation import confirmed_target, identity_digest, already_confirmed, traffic_only
from admin_key_edit import assert_supported
from key_inventory import identity, overlaps, index_snapshot


class MembershipReview(ValueError):
    pass


def _facts(db, sid, owner, *, renewing=False):
    from lifecycle_sync import membership_held
    from admin_key_removal import blocked as removed, pending
    from admin_key_edit import blocked as edited
    from refund_access import blocks_renewal
    key, tracked = confirmed_target(db,sid,owner,allow_traffic_only=not renewing)
    if (key["is_active"] != 1 or membership_held(db,sid)
            or removed(db,sid) or edited(db,sid) or blocks_renewal(db,sid)
            or not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",
                              (owner,)).fetchone()):
        raise MembershipReview("Key is held or unavailable")
    if not renewing:
        pending(db,key)
    if db.execute("""SELECT 1 FROM subscriptions WHERE id<>? AND
       (lower(xui_email)=lower(?) OR xui_client_uid=? OR xui_subid=?) LIMIT 1""",
       (sid,key["xui_email"],key["xui_client_uid"],key["xui_subid"])).fetchone():
        raise MembershipReview("Duplicate local identity")
    traffic,link=db.execute("SELECT traffic_used_gb,sub_url FROM subscriptions WHERE id=?",
                            (sid,)).fetchone()
    if not isinstance(link,str) or not link.startswith("https://"):
        raise MembershipReview("Subscription URL unavailable")
    restricted=traffic_only(db,sid)
    limits=None
    if restricted:
        from lifecycle_sync import eligible_terms
        _,_,limits,_=eligible_terms(db,key,tracked,owner)
    return key,tracked,configured_servers(db),traffic,link,restricted,limits


def _read_facts(path,sid,owner,renewing):
    with closing(sqlite3.connect(path,timeout=10)) as db:
        db.row_factory=sqlite3.Row
        return _facts(db,sid,owner,renewing=renewing)


def _inventory(api):
    rows=inbound_snapshot(api._request("GET","/panel/api/inbounds/list",retries=1),
                          require_success=True)
    if rows is None:
        raise MembershipReview("Panel inventory unverified")
    visible=set(dynamic_routes(rows))
    return rows,visible


def _observe(api,key):
    client,actual,used=client_state(api,key["xui_email"],key["xui_client_uid"],key["xui_subid"],allow_unattached=True)
    if type(used) is not int or used<0 or type(client.get("limitIp")) is not int:
        raise MembershipReview("Terms or traffic unconfirmed")
    rows,visible=_inventory(api)
    if rows:
        verify_memberships(rows,key,actual)
    elif actual:
        raise MembershipReview('Empty catalog contradicts client memberships')
    for row in rows:
        if row["id"] not in actual:
            continue
        settings=row["settings"]
        if isinstance(settings,str):
            settings=json.loads(settings)
        item=next(c for c in settings["clients"] if c.get("email")==key["xui_email"])
        for field in ("expiryTime","totalGB","limitIp","enable"):
            if type(item.get(field)) is not type(client[field]) or item[field]!=client[field]:
                raise MembershipReview("Per-inbound client terms disagree")
    return client,actual,used,rows,visible


def _signature(client):
    return {k:v for k,v in client.items() if k not in ("updatedAt","updated_at")}


def _member_records(rows,key,ids):
    records={}
    for row in rows:
        if row["id"] not in ids:
            continue
        settings=row["settings"]
        if isinstance(settings,str):
            settings=json.loads(settings)
        item=next(c for c in settings["clients"] if c.get("email")==key["xui_email"])
        records[row["id"]]=_signature(item)
    return records


def _legacy_options_match(item,global_options):
    """3X-UI stores group on the shared record; old inbound JSON can omit it.

    Only absent/empty local group is tolerated. An explicit different group,
    or any auth/password mismatch, remains a conflict. The shared record and
    original inbound records must still be unchanged after attachment.
    """
    from expired_key_archive import legacy_options
    options=legacy_options(item)
    expected=dict(global_options)
    if "group" not in options:
        expected.pop("group",None)
    return options==expected


def _restricted_preflight(api,key,tracked,actual,client,rows,add,limits,previous,used):
    """Narrow attach-only permission, never a restoration or full attestation."""
    from expired_key_archive import read_snapshot,legacy_options
    from vpn_client_verify import vision_allowed,VISION_FLOW
    if not actual or actual!=tracked or (client["totalGB"],client["limitIp"])!=limits:
        raise MembershipReview("Historical membership or limits unconfirmed")
    # Validate all unsupported/custom fields through the existing strict reader.
    saved=read_snapshot(api,key,actual,limits,max(previous or 0,used/1024**3),
                        client["expiryTime"],enabled=True,allow_legacy_traffic=True)
    if not saved.get("traffic_only"):
        raise MembershipReview("Historical restriction needs renewed confirmation")
    options=legacy_options(client)
    if not options or any(v!=v.strip() for v in options.values()):
        raise MembershipReview("Historical options not canonical")
    members=_member_records(rows,key,actual)
    # Attach uses effective Flow and a shared client record. Old inbound JSON
    # may omit the global group, but explicit conflicts remain prohibited.
    flow=client.get("flow")
    if flow not in ("",VISION_FLOW):
        raise MembershipReview("Historical Flow not supported")
    for iid,item in members.items():
        if not _legacy_options_match(item,options) or item.get("flow")!=flow:
            raise MembershipReview("Historical per-inbound options differ")
    for row in rows:
        if row["id"] in add and vision_allowed(row)!=(flow==VISION_FLOW):
            raise MembershipReview("New inbound Flow differs")
    return members,options,flow


def _plan(tracked,actual,rows,visible,only_inbound=None):
    existing={r["id"] for r in rows}
    tracked=set(tracked)
    actual=set(actual)
    if not visible:
        raise MembershipReview("No visible active VLESS routes")
    if actual - (tracked | visible):
        raise MembershipReview("Unrecognized non-public membership")
    # Never detach or write to existing hidden/disabled inbounds.
    # A recorded membership missing from a still-existing non-public inbound
    # is not evidence that the inbound itself was deleted.
    if (tracked & existing) - (actual | visible):
        raise MembershipReview("Existing non-public membership changed")
    if only_inbound is not None:
        if only_inbound not in visible:
            raise MembershipReview("Selected inbound is no longer visible")
        # A targeted refresh cannot repair missing memberships elsewhere.
        if (tracked & existing) - (actual | {only_inbound}):
            raise MembershipReview("Another recorded membership is missing")
        visible={only_inbound}
    return tuple(sorted(visible-actual)),tuple(sorted(actual|visible))


def _other_panels(key,servers,api_factory):
    ident=identity(key["xui_email"],key["xui_client_uid"],key["xui_subid"])
    if not all(ident):
        raise MembershipReview("Invalid identity")
    for server_id,url,token,_ in servers:
        if not url or not token:
            raise MembershipReview("Panel unavailable")
        if server_id==key["server_id"]:
            continue
        api=api_factory(url=url,api_token=token)
        try:
            rows, _ = _inventory(api)
            if rows and any(overlaps(ident,item) or item[0].casefold()==ident[0].casefold()
                            for item in index_snapshot(rows)):
                raise MembershipReview("Identity exists on another panel")
        finally:
            api.session.close()


def reconcile_locked(path,sid,owner,api,api_factory,now,*,renewing=False,only_inbound=None):
    """Update memberships, never extend expiry or force enable.

    A single attach request is journaled before sending. Ambiguous writes
    are held by the existing lifecycle journal; no blind retries.
    """
    from lifecycle_sync import tx,ensure_schema,save_traffic
    from subscription_expiry_evidence import matches
    from missing_key_restore import invalidate
    original=_read_facts(path,sid,owner,renewing)
    key,tracked,servers,previous,_,restricted,limits=original
    assert_supported(api)
    before,actual,used,rows,visible=_observe(api,key)
    expiry=before["expiryTime"]
    with closing(sqlite3.connect(path,timeout=10)) as db:
        if not matches(db,sid,key["end_date"],expiry,allow_legacy=renewing):
            raise MembershipReview("Expiry differs")
    if expiry<0 or (not renewing and (not before["enable"] or (expiry and expiry<=now))):
        raise MembershipReview("Key inactive or expired")
    if renewing and not before["enable"] and (expiry==0 or expiry>now):
        raise MembershipReview("Disabled unexpired key")
    if before["totalGB"] and used>=before["totalGB"]:
        raise MembershipReview("Quota exhausted")
    if previous is not None and (not isinstance(previous,(int,float)) or previous<0
                                or used+1<round(previous*1024**3)):
        raise MembershipReview("Traffic decreased")
    if not visible and renewing:
        raise RenewalDeferred("No visible routes before renewal")
    add,desired=_plan(tracked,actual,rows,visible,only_inbound)
    if not add and actual==tracked:
        return actual
    restricted_evidence=_restricted_preflight(api,key,tracked,actual,before,rows,add,limits,previous,used) if restricted else None
    _other_panels(key,servers,api_factory)
    second,second_ids,second_used,second_rows,second_visible=_observe(api,key)
    if (_signature(second)!=_signature(before) or second_ids!=actual or second_used<used
            or _plan(tracked,second_ids,second_rows,second_visible,only_inbound)!=(add,desired)):
        raise MembershipReview("Panel changed before synchronization")
    if restricted and _restricted_preflight(api,key,tracked,second_ids,second,second_rows,add,limits,previous,second_used)!=restricted_evidence:
        raise MembershipReview('Historical options changed before synchronization')
    with tx(path) as db:
        if _facts(db,sid,owner,renewing=renewing)!=original:
            raise MembershipReview("Local state changed")
        ensure_schema(db)
        op=db.execute("""INSERT INTO lifecycle_sync_edits
            (subscription_id,server_id,before_ms,desired_ms,state,operation)
            VALUES(?,?,?,?,'applying','membership')""",
            (sid,key["server_id"],expiry,expiry)).lastrowid
    try:
        if add:
            reply=None
            try:
                reply=api._request("POST","/panel/api/clients/"+quote(key["xui_email"],safe="")+"/attach",
                             {"inboundIds":list(add)},retries=1)
            except Exception:
                pass  # verify even when response was lost
            if isinstance(reply,dict) and isinstance(reply.get("obj"),dict) and any(
                    reply["obj"].get(k) for k in ("pendingNode","pendingNodes","pendingNodeSync")):
                raise MembershipReview("Node propagation pending")
        after,ids,new_used,final_rows,final_visible=_observe(api,key)
        if (_signature(after)!=_signature(before) or ids!=desired or new_used<second_used
                or (not final_visible <= set(ids) if only_inbound is None else
                    only_inbound not in final_visible or only_inbound not in ids)):
            raise MembershipReview("Membership or client terms unconfirmed")
        if restricted:
            from expired_key_archive import read_snapshot
            members,options,flow=restricted_evidence
            final_members=_member_records(final_rows,key,ids)
            if any(final_members.get(i)!=record for i,record in members.items()) or any(
                    not _legacy_options_match(final_members[i],options) or final_members[i].get('flow')!=flow for i in add):
                raise MembershipReview('Historical inbound settings changed')
            saved=read_snapshot(api,key,ids,limits,new_used/1024**3,expiry,enabled=True,allow_legacy_traffic=True)
            if not saved.get('traffic_only'):
                raise MembershipReview('Historical restriction changed')
        # No missing expected membership may be removed from local metadata
        # while the original inbound still exists.
        if (set(tracked)-set(ids)) & {r["id"] for r in final_rows}:
            raise MembershipReview("Original inbound still exists")
        with tx(path) as db:
            if (confirmed_target(db,sid,owner,allow_traffic_only=not renewing)!=(key,tracked)
                    or traffic_only(db,sid)!=restricted or configured_servers(db)!=servers):
                raise MembershipReview("Local identity changed after synchronization")
            if not db.execute("SELECT 1 FROM users WHERE telegram_id=? AND is_blocked=0",(owner,)).fetchone():
                raise MembershipReview("Owner changed")
            from admin_key_removal import blocked as removed
            from admin_key_edit import blocked as edited
            from refund_access import access_refund_hold
            if removed(db,sid) or edited(db,sid) or access_refund_hold(db,sid):
                raise MembershipReview("Key became held")
            historical=already_confirmed(db,sid)
            if historical:
                try:
                    native_target(db,sid,owner)
                except ValueError:
                    pass
                else:
                    raise MembershipReview("Conflicting native and historical proof")
            db.execute("DELETE FROM subscription_inbound_memberships WHERE subscription_id=? AND server_id=?",
                       (sid,key["server_id"]))
            db.executemany("INSERT INTO subscription_inbound_memberships(subscription_id,server_id,inbound_id) VALUES(?,?,?)",
                           [(sid,key["server_id"],i) for i in ids])
            if historical:
                proof_table="historical_traffic_attestations" if restricted else "historical_key_attestations"
                if db.execute("UPDATE "+proof_table+" SET identity_digest=? WHERE subscription_id=?",
                              (identity_digest(db,key,ids),sid)).rowcount!=1:
                    raise MembershipReview("Historical proof changed")
            current=db.execute("SELECT traffic_used_gb FROM subscriptions WHERE id=?",(sid,)).fetchone()[0]
            if not save_traffic(db,sid,new_used,current):
                raise MembershipReview("Traffic history decreased")
            invalidate(db,sid)
            if db.execute("UPDATE lifecycle_sync_edits SET state='done',updated_at=CURRENT_TIMESTAMP WHERE id=? AND state='applying'",(op,)).rowcount!=1:
                raise MembershipReview("Journal changed")
        return ids
    except Exception as exc:
        with tx(path) as db:
            db.execute("UPDATE lifecycle_sync_edits SET state='review',updated_at=CURRENT_TIMESTAMP WHERE id=? AND state='applying'",(op,))
        raise MembershipReview("Membership synchronization requires review") from exc
