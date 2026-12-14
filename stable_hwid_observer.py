"""STABLE passive nginx rejection observer.

The HTTP path remains nginx -> loopback TLS panel. A conditional nginx
syslog datagram is an optional notification, not part of response handling.
Subscription identifiers are transient in a permission-restricted AF_UNIX
socket; no raw identifiers, URLs, request headers, or payloads are logged.
Only the nginx worker UID may send. Only explicit native HTTP 404 denials
are supported here; the 200 dummy response format is deliberately excluded.
"""
import json
import logging
import os
import pwd
import re
import socket
import sqlite3
import stat
import struct
import time
from contextlib import closing
from pathlib import Path

from sub_gateway_setup import BOT_DB, HOST, PUBLIC, valid_path, origin_matches
from urllib.parse import urlsplit
from device_limit_notices import record_rejection,rejected

LOG=logging.getLogger(__name__)
SOCKET=Path("/run/vpn4us-hwid/events.sock")
TAG=b"vpn4us_hwid_stable: "
FIELDS={"uri","status","active","max","blocked","unsupported"}
def route_pattern(path):
    if not valid_path(path):
        raise ValueError("Invalid subscription route")
    return re.compile(re.escape(path)+r"([A-Za-z0-9_-]{1,250})\Z")
CRED=struct.Struct("3i")
MAX_PACKET=2048


def parse(packet,path):
    if not isinstance(packet,bytes) or not 1<=len(packet)<=MAX_PACKET:
        return None
    prefix,sep,raw=packet.partition(TAG)
    # nginx syslog: <PRI>Mon DD HH:MM:SS tag: JSON (nohostname).
    if not sep or not re.fullmatch(rb"<[0-9]{1,3}>[A-Z][a-z]{2} [ 0-9][0-9] [0-9]{2}:[0-9]{2}:[0-9]{2} ",prefix):
        return None
    def pairs(items):
        result={}
        for k,v in items:
            if k in result:
                raise ValueError("Duplicate field")
            result[k]=v
        return result
    try:
        row=json.loads(raw,object_pairs_hook=pairs)
    except (ValueError,UnicodeError,RecursionError):
        return None
    if not isinstance(row,dict) or set(row)!=FIELDS or any(type(v) is not str for v in row.values()):
        return None
    match=route_pattern(path).fullmatch(row["uri"])
    if not match or row["status"]!="404" or any(row[k] not in ("true","false","-","") for k in ("active","max","blocked","unsupported")):
        return None
    headers={"x-hwid-active":row["active"],"x-hwid-max-devices-reached":row["max"],
             "x-hwid-blocked":row["blocked"],"x-hwid-not-supported":row["unsupported"]}
    if not rejected(404,headers):
        return None
    return match[1],headers


def trusted(ancillary,flags,expected_uid):
    if flags & (socket.MSG_TRUNC|socket.MSG_CTRUNC):
        return False
    rows=[v for level,kind,v in ancillary if level==socket.SOL_SOCKET and kind==socket.SCM_CREDENTIALS]
    if len(rows)!=1 or len(rows[0])!=CRED.size:
        return False
    pid,uid,gid=CRED.unpack(rows[0])
    return pid>0 and uid==expected_uid


def assigned_server(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
        rows=db.execute("SELECT id,url,sub_url FROM servers WHERE is_active=1").fetchall()
    if len(rows)!=1:
        raise ValueError("Ambiguous active panel")
    sid,api,base=rows[0]
    u=urlsplit(api or "")
    prefix=urlsplit(base or "").path.rstrip("/")+"/"
    if (type(sid) is not int or sid<=0 or u.scheme!="https" or u.hostname!=HOST
            or u.username is not None or u.password is not None or u.query or u.fragment
            or not valid_path(prefix) or not origin_matches(base,prefix,base=True)):
        raise ValueError("STABLE panel mapping unavailable")
    return sid,prefix


def process(path,packet,ancillary,flags,expected_uid):
    if not trusted(ancillary,flags,expected_uid):
        return "untrusted"
    server,prefix=assigned_server(path)
    event=parse(packet,prefix)
    if event is None:
        return "ignored"
    subid,headers=event
    return "queued" if record_rejection(path,server,subid,404,headers) else "held"


def bind_socket(path,group):
    parent=path.parent.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid!=os.geteuid()
            or parent.st_gid!=group or parent.st_mode & 0o027):
        raise ValueError("Unsafe socket directory")
    try:
        old=path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISSOCK(old.st_mode) or old.st_uid!=os.geteuid():
            raise ValueError("Unsafe socket entry")
        path.unlink()
    sock=socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET,socket.SO_PASSCRED,1)
        sock.setsockopt(socket.SOL_SOCKET,socket.SO_RCVBUF,128*1024)
        sock.bind(str(path))
        os.chmod(path,0o660)
        if path.stat().st_gid!=group:
            raise ValueError("Socket group mismatch")
        sock.settimeout(5)
        return sock
    except Exception:
        sock.close()
        raise


def main():
    if os.environ.get("VPN4US_PAYMENT_MODE")!="live" or Path(os.environ.get("VPN4US_DATA_DIR","")).resolve()/ "data.db"!=BOT_DB:
        raise ValueError("Installed STABLE only")
    nginx=pwd.getpwnam("www-data")
    if os.geteuid()!=pwd.getpwnam("vpn4us").pw_uid or os.getegid()!=nginx.pw_gid:
        raise ValueError("Incorrect STABLE service identity")
    assigned_server(BOT_DB)
    logging.basicConfig(level=logging.INFO,format="%(levelname)s %(message)s")
    counts={k:0 for k in ("queued","held","ignored","untrusted","error")}
    with bind_socket(SOCKET,nginx.pw_gid) as sock:
        LOG.info("STABLE rejection observer ready")
        since=time.monotonic()
        while True:
            try:
                packet,ancillary,flags,_=sock.recvmsg(MAX_PACKET,socket.CMSG_SPACE(CRED.size))
            except TimeoutError:
                pass
            else:
                try:
                    state=process(BOT_DB,packet,ancillary,flags,nginx.pw_uid)
                except Exception:
                    counts["error"]+=1
                else:
                    counts[state]+=1
            if time.monotonic()-since>=60:
                if any(counts.values()):
                    LOG.info("STABLE event counts: %s", " ".join(f"{k}={v}" for k,v in counts.items()))
                    counts=dict.fromkeys(counts,0)
                since=time.monotonic()


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        # Never log exception values: library exceptions can include input.
        print("STABLE observer stopped:",type(exc).__name__,flush=True)
        raise SystemExit(1) from None
