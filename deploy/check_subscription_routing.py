"""Read-only subscription routing verification. No URL, credentials or body in output."""
import base64
import getpass
import json
import re
import sys
import urllib.request
from urllib.parse import urlsplit

LIMIT=1024*1024
ROOT="https://raw.githubusercontent.com/hydraponique/roscomvpn-routing/"
def source(app):
    return ROOT+"refs/heads/main/"+app+"/DEFAULT.JSON"

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

def fetch(url,agent):
    request=urllib.request.Request(url,headers={"User-Agent":agent,"Accept-Encoding":"identity"})
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    with opener.open(request,timeout=12) as response:
        if response.status!=200:
            raise ValueError("Unexpected status")
        body=response.read(LIMIT+1)
        if len(body)>LIMIT:
            raise ValueError("Response too large")
        return {k.lower():v for k,v in response.headers.items()},body

def decode64(value):
    return base64.b64decode(value+"="*((-len(value))%4),altchars=b"-_",validate=True)

def lines(body):
    text=body.decode("utf-8-sig")
    compact="".join(text.split())
    if compact and re.fullmatch(r"[A-Za-z0-9_+/=-]+",compact):
        try:
            text=decode64(compact).decode("utf-8-sig")
        except (ValueError,UnicodeError):
            pass
    return text.splitlines()

def routing_values(headers,body):
    out=dict(headers)
    body_lines=lines(body)
    for line in body_lines:
        if line.startswith("#") and ":" in line:
            key,value=line[1:].split(":",1)
            out.setdefault(key.lower().strip(),value.strip())
    return out,body_lines

def interval(value):
    return str(int(value)) if isinstance(value,str) and re.fullmatch(r"[0-9]{1,4}",value) else "missing/invalid"

def inspect_incy(headers,body):
    values,body_lines=routing_values(headers,body)
    candidates=[values.get("autorouting",""),*body_lines]
    expected={source("INCY"),ROOT+"main/INCY/DEFAULT.JSON"}
    matched=any(item.strip().split("://autorouting/",1)[-1] in
                {mode+"/"+url for mode in ("add","onadd") for url in expected}
                and "://autorouting/" in item for item in candidates)
    return {"default_autorouting":matched,
            "subscription_hours":interval(values.get("profile-update-interval")),
            "geo_hours":interval(values.get("routing-geo-update-interval"))}

def inspect_happ(headers,body,upstream):
    values,body_lines=routing_values(headers,body)
    candidates=[values.get("routing",""),*body_lines]
    profile=None
    for item in candidates:
        match=re.fullmatch(r"happ://routing/(?:onadd|add)/([A-Za-z0-9_+/=-]+)",item.strip(),re.I)
        if match:
            try:
                profile=json.loads(decode64(match[1]))
                if not isinstance(profile,dict):
                    profile=None
            except (ValueError,UnicodeError):
                continue
            if profile is not None:
                break
    return {"profile_received":profile is not None,
            "routing_enabled":values.get("routing-enable","").lower() in ("true","1"),
            "matches_current_default":profile is not None and profile==upstream,
            "subscription_hours":interval(values.get("profile-update-interval"))}

def main():
    url=getpass.getpass("Paste your own test subscription URL (hidden): ").strip()
    try:
        p=urlsplit(url)
        if p.scheme!="https" or not p.hostname or p.username is not None or p.password is not None or p.fragment:
            raise ValueError("Invalid HTTPS URL")
        for app,agent in (("INCY","INCY/1.0"),("HAPP","Happ/1.0")):
            try:
                headers,body=fetch(url,agent)
                if app=="INCY":
                    result=inspect_incy(headers,body)
                else:
                    _,raw=fetch(source("HAPP"),"VPN4US-routing-check/1.0")
                    upstream=json.loads(raw)
                    if not isinstance(upstream,dict):
                        raise ValueError("Invalid remote profile")
                    result=inspect_happ(headers,body,upstream)
                print(app+": "+json.dumps(result,ensure_ascii=True))
            except Exception as exc:
                print(app+": check unavailable ("+type(exc).__name__+")")
                return 1
        return 0
    except Exception as exc:
        print("Check unavailable ("+type(exc).__name__+")")
        return 1

if __name__=="__main__":
    sys.exit(main())
