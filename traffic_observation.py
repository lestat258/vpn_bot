"""Observed inbound counter rates, never an estimate of line capacity."""
import json
import math

MAX_COUNTERS=2048
MAX_GAP=150
MIN_GAP=30


def counters(inbounds,cards):
    if not isinstance(inbounds,list) or len(inbounds)>MAX_COUNTERS:
        return {}
    healthy={str(c["id"]) for c in cards if c["state"] in ("API доступен","Нода доступна")}
    result={nid:{} for nid in healthy}
    seen=set()
    invalid=set()
    for r in inbounds:
        if not isinstance(r,dict):
            return {}
        iid=r.get("id")
        node=r.get("nodeId")
        if node is None:
            node=0
        if type(iid) is not int or iid<=0 or iid in seen or type(node) is not int or node<0:
            return {}
        seen.add(iid)
        nid=str(node)
        if nid not in result:
            continue
        up,down=r.get("up"),r.get("down")
        if any(type(x) is not int or not 0<=x<2**63 for x in (up,down)):
            invalid.add(nid)
        else:
            result[nid][str(iid)]=[up,down]
    return {nid:values for nid,values in result.items() if nid not in invalid}


def rates(previous,current,seconds):
    if not MIN_GAP<=seconds<=MAX_GAP or set(previous)!=set(current) or not current:
        return None,None
    sums=[0,0]
    for iid,pair in current.items():
        old=previous[iid]
        if (not isinstance(old,list) or len(old)!=2 or not isinstance(pair,list) or len(pair)!=2
                or any(type(x) is not int or not 0<=x<2**63 for x in old+pair)
                or any(n<o for n,o in zip(pair,old))):
            return None,None
        for i in range(2):
            sums[i]+=pair[i]-old[i]
    return tuple(round(n*8/seconds/1_000_000,3) for n in sums)


def record(db,server_id,identity,now,values):
    db.execute("""CREATE TABLE IF NOT EXISTS node_counter_observations(
        server_id INTEGER NOT NULL,node_id INTEGER NOT NULL,identity TEXT NOT NULL,
        observed_at INTEGER NOT NULL,payload TEXT NOT NULL,up_mbps REAL,down_mbps REAL,
        interval_seconds INTEGER,PRIMARY KEY(server_id,node_id))""")
    previous={str(r[0]):r for r in db.execute("""SELECT node_id,identity,observed_at,payload
        FROM node_counter_observations WHERE server_id=?""",(server_id,))}
    for nid,payload in values.items():
        prior=previous.pop(nid,None)
        if prior and now<=prior[2]:
            continue
        up=down=seconds=None
        if prior and prior[1]==identity:
            seconds=now-prior[2]
            # Multiple workers or manual sampling must not shorten the baseline.
            if seconds<MIN_GAP:
                continue
            up,down=rates(json.loads(prior[3]),payload,seconds)
            if up is None:
                seconds=None
        db.execute("""INSERT OR REPLACE INTO node_counter_observations VALUES(?,?,?,?,?,?,?,?)""",
                   (server_id,int(nid),identity,now,json.dumps(payload,separators=(",",":")),up,down,seconds))
    # A missing or invalid observation breaks continuity, not a zero-rate sample.
    for nid,row in previous.items():
        if now>=row[2]:
            db.execute("DELETE FROM node_counter_observations WHERE server_id=? AND node_id=?",(server_id,int(nid)))
    db.execute("DELETE FROM node_counter_observations WHERE observed_at<?",(now-7*86400,))


def read(db,server_id,identity,now):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='node_counter_observations'").fetchone():
        return {}
    return {r[0]:dict(up_mbps=r[2],down_mbps=r[3],rate_interval=r[4]) for r in db.execute(
        """SELECT node_id,observed_at,up_mbps,down_mbps,interval_seconds
        FROM node_counter_observations WHERE server_id=? AND identity=?""",(server_id,identity))
        if 0<=now-r[1]<=MAX_GAP}


def label(up,down,interval):
    if up is None or down is None or not interval:
        return "Нет сопоставимого замера"
    return f"↑ {up:g} / ↓ {down:g} Мбит/с · {interval} с"
