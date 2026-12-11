"""Opt-in HTTPS check through operator-provisioned, dedicated local SOCKS listeners.

No client credentials, route creation, fallback to direct, or network mutation.
Direct reference is only used to qualify failures, not to assert tunnel success.
"""
import asyncio
import hashlib
import json
import math
import os
import re
from urllib.parse import urlsplit

MAX_ROUTES=8
TIMEOUT=8
CURL="/usr/bin/curl"


def configuration(env=None):
    env=os.environ if env is None else env
    raw=env.get("VPN4US_CANARY_ROUTES","")
    url=env.get("VPN4US_CANARY_URL","")
    if not raw and not url:
        return None,[]
    if not raw or len(raw)>4096 or not url or len(url)>512 or any(ord(c)<33 or ord(c)>126 or c=="\\" for c in url):
        raise ValueError("Invalid canary configuration")
    p=urlsplit(url)
    if (p.scheme!="https" or not p.hostname or p.username is not None or p.password is not None
            or p.query or p.fragment or p.port not in (None,443)):
        raise ValueError("Canary URL must be a fixed HTTPS endpoint")
    rows=json.loads(raw)
    if not isinstance(rows,list) or not 1<=len(rows)<=MAX_ROUTES:
        raise ValueError("Invalid canary count")
    result=[]
    names=set()
    ports=set()
    for row in rows:
        if not isinstance(row,dict) or not {"name","port"}<=set(row)<= {"name","port","max_ms"}:
            raise ValueError("Invalid canary entry")
        name,port=row["name"],row["port"]
        max_ms=row.get("max_ms")
        if max_ms is not None and (type(max_ms) is not int or not 100<=max_ms<=6000):
            raise ValueError("Invalid canary latency threshold")
        if (not isinstance(name,str) or not re.fullmatch(r"[\w .-]{1,48}",name) or name in names
                or type(port) is not int or not 1024<=port<=65535 or port in ports):
            raise ValueError("Invalid canary listener")
        names.add(name)
        ports.add(port)
        identity=hashlib.sha256(json.dumps([name,port,url,max_ms],ensure_ascii=True).encode()).hexdigest()[:24]
        result.append((identity,name,port,max_ms))
    return url,result


async def request(url,port=None):
    # Disable ~/.curlrc and all environment-controlled proxy/CA overrides.
    proxy="" if port is None else f"socks5h://127.0.0.1:{port}"
    args=[CURL,"--disable","--globoff","--silent","--show-error","--proxy",proxy,"--noproxy","",
          "--proto","=https","--connect-timeout","4","--max-time","6",
          "--max-filesize","65536","--output","/dev/null",
          "--write-out","%{http_code} %{time_total}","--url",url]
    proc=None
    try:
        proc=await asyncio.create_subprocess_exec(*args,stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,env={"PATH":"/usr/bin:/bin","LANG":"C"})
        output,_=await asyncio.wait_for(proc.communicate(),TIMEOUT)
        if proc.returncode!=0:
            return ("unknown",None) if proc.returncode in (2,3,4,43,48,77) else ("failed",None)
        status,seconds=output.decode("ascii").split()
        seconds=float(seconds)
        if status!="204" or not math.isfinite(seconds) or not 0<=seconds<=TIMEOUT:
            return "failed",None
        return "ok",round(seconds*1000)
    except (OSError,ValueError,UnicodeError,TimeoutError):
        return "unknown",None
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()


async def sample(*,env=None,probe=request):
    url,rows=configuration(env)
    if not rows:
        return {}
    # At most eight dedicated listeners and one direct reference per cycle.
    reference,*results=await asyncio.gather(probe(url),*(probe(url,port) for _,_,port,_ in rows))
    out={}
    for (identity,name,_,max_ms),(status,elapsed) in zip(rows,results):
        if status=="ok":
            if max_ms is not None and elapsed>max_ms:
                value=("Медленный контрольный запрос · "+str(elapsed)+" мс" if reference[0]=="ok" and reference[1]<=max_ms
                       else "Задержка не подтверждена · "+str(elapsed)+" мс")
            else:
                value="HTTPS 204 · "+str(elapsed)+" мс"
        else:
            value="Проверка не прошла" if status=="failed" and reference[0]=="ok" else "Не подтверждён"
        out["routecanary:"+identity]=("Контрольный туннель · "+name,value)
    return out
