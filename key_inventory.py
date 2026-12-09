#!/usr/bin/env python3
"""Read-only inventory: no ownership promotion, deletion, or creation."""
import argparse
import hashlib
import json
import sqlite3
import uuid
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path


def clean(value):
    return value.strip() if isinstance(value, str) else ""


def uid(value):
    try:
        return str(uuid.UUID(clean(value)))
    except ValueError:
        return ""


def identity(email, client_uid, subid):
    return clean(email), uid(client_uid), clean(subid)


def overlaps(a, b):
    return any(x and y and x == y for x, y in zip(a, b))


def label(server, key):
    # Correlation token only: never print access credentials or client emails.
    return hashlib.sha256(json.dumps([server, key], ensure_ascii=True).encode()).hexdigest()[:16]


def index_snapshot(inbounds):
    if not isinstance(inbounds, list) or not inbounds:
        raise ValueError("empty or invalid inbound snapshot")
    groups = defaultdict(list)
    seen = set()
    for inbound in inbounds:
        iid = inbound["id"]
        if type(iid) is not int or iid <= 0 or iid in seen:
            raise ValueError("invalid or duplicate inbound ID")
        seen.add(iid)
        settings = inbound["settings"]
        if isinstance(settings, str):
            settings = json.loads(settings)
        clients = settings.get("clients")
        if not isinstance(clients, list):
            raise ValueError("missing client list; cannot certify completeness")
        for client in clients:
            if not isinstance(client, dict):
                raise ValueError("invalid client")
            key = identity(client.get("email"), client.get("id"), client.get("subId"))
            if not key[0]:
                raise ValueError("client has no email; cannot certify completeness")
            groups[key].append(iid)
    return dict(groups)


def _identity_fields(key):
    return ((i, value) for i, value in enumerate(key) if value)


def classify(subscriptions, snapshots):
    """Classify without mutating inputs. Missing/unavailable are distinct."""
    # Each nonempty identifier is indexed in its own namespace. A shared
    # email, UUID or subId still triggers the original conflict rules.
    local = defaultdict(set)
    remote = defaultdict(set)
    records = [(row, identity(row["xui_email"], row["xui_client_uid"],
                              row["xui_subid"])) for row in subscriptions]
    for row, key in records:
        for field in _identity_fields(key):
            local[field].add(row["id"])
    for server, groups in snapshots.items():
        for key in groups:
            for field in _identity_fields(key):
                remote[field].add((server, key))
    rows = []
    panels = []
    for row, key in records:
        sid = row["server_id"]
        same_server = snapshots.get(sid)
        fields = tuple(_identity_fields(key))
        hits = any(remote.get(field) for field in fields)
        peers = any(len(local[field]) > 1 for field in fields)
        # With an exact match, each populated bucket already contains it.
        # Another entry in any bucket is equivalent to multiple distinct hits.
        multiple_hits = any(len(remote.get(field, ())) > 1 for field in fields)
        exact = same_server is not None and all(key) and key in same_server
        if same_server is None:
            status = "SERVER_UNVERIFIED"
        elif not all(key):
            status = "IDENTITY_INCOMPLETE"
        elif peers or (exact and (multiple_hits or
                                  len(same_server[key]) != len(set(same_server[key])))):
            status = "IDENTITY_CONFLICT"
        elif exact:
            status = "MATCH_MANAGED" if row["managed_by_vpn4us"] == 1 else "MATCH_HISTORICAL"
        elif hits:
            status = "IDENTITY_CONFLICT"
        else:
            status = "ABSENT_ON_CHECKED_PANELS"
        rows.append({"subscription_id": row["id"], "server_id": sid,
                     "status": status, "active_flag": row["is_active"],
                     "unlimited_marker": row["end_date"] == "",
                     "fingerprint": label(sid, key),
                     "inbounds": sorted(same_server[key]) if exact else []})
    for server, groups in sorted(snapshots.items()):
        for key, inbounds in sorted(groups.items()):
            if any(local.get(field) for field in _identity_fields(key)):
                continue
            status = ("UNLINKED_USER_PREFIX_REVIEW" if key[0].casefold().startswith(("user_", "site_"))
                      else "UNLINKED_OTHER_PREFIX_PROTECT")
            panels.append({"server_id": server, "status": status,
                           "fingerprint": label(server, key), "inbounds": sorted(inbounds),
                           "complete_identity": bool(all(key))})
    return rows, panels


def fetch_snapshot(url, token):
    from xui_client import XUIClient
    client = XUIClient(url=url, api_token=token, verify_ssl=True)
    try:
        return index_snapshot(client.get_inbounds(use_cache=False))
    finally:
        client.session.close()


def main():
    from runtime_config import DB_PATH
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(DB_PATH))
    args = parser.parse_args()
    path = Path(args.db).resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        subscriptions = [dict(r) for r in db.execute(
            "SELECT id,server_id,xui_email,xui_client_uid,xui_subid,"
            "managed_by_vpn4us,is_active,end_date FROM subscriptions ORDER BY id")]
        servers = [dict(r) for r in db.execute(
            "SELECT id,url,api_token,is_active FROM servers ORDER BY id")]
    snapshots = {}
    unavailable = []
    for server in servers:
        sid = server["id"]
        if not server["is_active"]:
            unavailable.append({"server_id": sid, "reason": "DISABLED"})
            continue
        try:
            snapshots[sid] = fetch_snapshot(server["url"], server["api_token"])
        except Exception as exc:
            unavailable.append({"server_id": sid, "reason": type(exc).__name__})
    rows, panels = classify(subscriptions, snapshots)
    print(json.dumps({"mode": "READ_ONLY", "checked_servers": sorted(snapshots),
                      "unverified_servers": unavailable,
                      "subscription_counts": dict(Counter(r["status"] for r in rows)),
                      "unlinked_panel_counts": dict(Counter(r["status"] for r in panels)),
                      "subscriptions": rows, "unlinked_panel_clients": panels,
                      "warning": "Non-atomic snapshots; no deletion authorization. "
                                 "Missing identity is not proof of test ownership."},
                     ensure_ascii=False, indent=2))
    return 2 if unavailable or not snapshots else 0


if __name__ == "__main__":
    import logging
    logging.disable(logging.CRITICAL)
    raise SystemExit(main())
