"""Upgrade the exact previously installed V3 subscription theme, without panel restart.

Retain the QR/import/traffic functionality. Fetch only fixed public branding
assets (never a subscription URL), verify their digests, embed them locally.
No new third-party requests from the user's subscription page.
"""
import argparse
import base64
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import urllib.request

THEME=Path("/etc/3x-ui/sub_templates/vpn4us/index.html")
BASE_SHA="2407ca8754e2da20db559af818e0286fe25cacd4107e5fd19c7cfc98930dfec8"
ASSETS={
    "wide-light.svg":"6df70162885cb375719de2201011be88951faa59b14bce2c641a652ab7e912f4",
    "wide-dark.svg":"db973141e6cdb614b04bf31876164c4f109a40fe8b5bbeffcdb30014e4f9473e",
}
CSS="""
:root{--bg:#f2f6ff;--surface:#fff;--line:#d8e3f7;--fg:#101d39;--muted:#506383;--primary:#004bff;--accent:#0044df;--on:#fff;--soft:#e6eeff;--shadow:0 6px 22px #101d3907;--gradient:var(--surface)}
:root[data-theme=dark]{--bg:#02021f;--surface:#101b39;--line:#23355a;--fg:#fff;--muted:#afc1dc;--accent:#16d9f9;--primary:#16d9f9;--on:#02021f;--soft:#153253;--shadow:none;--gradient:var(--surface)}
@media(prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#02021f;--surface:#101b39;--line:#23355a;--fg:#fff;--muted:#afc1dc;--accent:#16d9f9;--primary:#16d9f9;--on:#02021f;--soft:#153253;--shadow:none;--gradient:var(--surface)}}
.top{border:0;min-height:96px}.top .brand img{width:172px;height:44px;border-radius:0}.top .brand .night{display:none}[data-theme=dark] .top .brand .day{display:none}[data-theme=dark] .top .brand .night{display:block}
nav a,.button{font-weight:700}.button,.theme{border-radius:12px}.card{border-radius:18px}.access-card{background:#02021f;color:#fff;border:1px solid #20365a;border-radius:24px;padding:26px;--fg:#fff;--muted:#c0d0e9;--line:#334461;--accent:#16d9f9;--primary:#16d9f9;--soft:#0b3250;--on:#02021f;--good:#8ce4bb;--warning:#ffd29b}
[data-theme=dark] .access-card{background:#101b39}.slot-info{margin-top:16px}.slot-info .row{align-items:baseline}.slot-info p{margin-top:6px;font-size:.83rem}.slot-info strong{font-size:1.13rem}.slot-info a{font-size:.84rem;text-decoration:underline}.app-row{border-radius:16px}.intro h1{letter-spacing:-.05em}
@media(max-width:760px){.top{padding-block:16px;min-height:0}.top .brand img{width:150px;height:38px}.access-card{padding:22px}}
@media(max-width:360px){.access-card{padding:16px}}
"""
SLOTS="""<div class="rule"></div><section class="slot-info" aria-label="Устройства"><div class="row"><span class="muted">Устройства</span><strong id="slots-count" aria-live="polite">Загрузка…</strong></div><p id="slots-free" class="muted"></p><p id="slots-rule" class="muted"></p><p><a href="https://t.me/vpn258_bot" rel="noreferrer">Мои устройства в Telegram</a></p></section>"""
JS="""
(()=>{'use strict';
const count=document.getElementById('slots-count'),free=document.getElementById('slots-free'),rule=document.getElementById('slots-rule');
let busy=false;
async function refreshSlots(){
 if(busy||document.hidden)return;busy=true;
 const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),8000);
 try{
  const u=new URL(location.href);u.search='';u.hash='';u.pathname=u.pathname.replace(/\\/$/,'')+'/hwid-status';
  const r=await fetch(u,{cache:'no-store',credentials:'same-origin',referrerPolicy:'no-referrer',redirect:'error',signal:controller.signal});
  if(!r.ok||!r.headers.get('content-type')?.includes('application/json'))throw Error();
  const v=await r.json(),integer=x=>Number.isSafeInteger(x)&&x>=0;
  if(typeof v.active!=='boolean'||typeof v.full!=='boolean'||![v.limit,v.registered,v.remaining].every(integer))throw Error();
  if(!v.active&&v.limit===0){count.textContent='Без ограничения';free.textContent='';rule.textContent='Не передавайте персональную подписку другим людям.';return}
  if(!v.active||v.limit<1||v.remaining!==Math.max(0,v.limit-v.registered)||v.full!==(v.registered>=v.limit))throw Error();
  count.textContent='Занято: '+v.registered+' из '+v.limit;
  free.textContent='Свободно: '+v.remaining;
  rule.textContent='Используйте одно VPN-приложение на устройстве. Для замены удалите подписку из приложения на старом устройстве и освободите место в боте.';
 }catch{count.textContent='Недоступно';free.textContent='';rule.textContent='Проверьте список устройств в Telegram.'}
 finally{clearTimeout(timer);busy=false}
}
refreshSlots();setInterval(refreshSlots,60000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refreshSlots()});
})();
"""


def sha(data):
    return hashlib.sha256(data).hexdigest()


def asset(name):
    expected=ASSETS[name]
    url="https://vpn4us.ru/assets/brand14/"+name
    with urllib.request.urlopen(url,timeout=12) as response:
        if response.geturl()!=url:
            raise ValueError("Brand asset redirect")
        data=response.read(16000)
    if sha(data)!=expected:
        raise ValueError("Brand asset digest differs")
    return "data:image/svg+xml;base64,"+base64.b64encode(data).decode("ascii")


def replace_once(text,old,new):
    if text.count(old)!=1:
        raise ValueError("Expected template anchor missing or ambiguous")
    return text.replace(old,new,1)


def transform(original,logos):
    if sha(original)!=BASE_SHA:
        raise ValueError("Existing template differs from verified V3")
    text=original.decode("utf-8")
    pattern=r'(<a class="brand" href="https://vpn4us.ru/" rel="noreferrer" aria-label="VPN4US — главная">).*?(</a>)'
    text,n=re.subn(pattern,lambda m:m[1]+
        '<img class="day" src="'+logos["wide-light.svg"]+'" width="172" height="44" alt="VPN4US">'+
        '<img class="night" src="'+logos["wide-dark.svg"]+'" width="172" height="44" alt="VPN4US">'+m[2],text,count=1,flags=re.S)
    if n!=1:
        raise ValueError("Brand anchor missing")
    text=replace_once(text,"</style></head>",CSS+"\n</style></head>")
    text=replace_once(text,'<div class="muted" id="left"></div>','<div class="muted" id="left"></div>'+SLOTS)
    text=replace_once(text,"Продление подписки и тарифы — в Telegram.","Продление, тарифы и управление устройствами — в Telegram.")
    text=replace_once(text,"Выберите приложение для импорта подписки.","Выберите одно VPN-приложение для этого устройства.")
    text=replace_once(text,"</body></html>","<script>"+JS+"</script></body></html>")
    if re.findall(r"{{.*?}}",original.decode(),re.S)!=re.findall(r"{{.*?}}",text,re.S):
        raise ValueError("Go template expressions changed")
    return text.encode("utf-8")


def atomic(path,data,mode):
    fd,name=tempfile.mkstemp(prefix=".vpn4us-theme-",dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            os.fchmod(file.fileno(),mode)
        os.replace(name,path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--apply",action="store_true")
    args=parser.parse_args()
    original=THEME.read_bytes()
    updated=transform(original,{name:asset(name) for name in ASSETS})
    print("V3 source verified; original Go variables, QR and import scripts retained")
    print("Template bytes:",len(original),"->",len(updated))
    print("New SHA256:",sha(updated))
    if not args.apply:
        print("CHECK ONLY; no changes")
        return
    if os.geteuid()!=0 or Path(__file__).resolve().parent!=Path("/opt/vpn4us"):
        raise ValueError("Installed STABLE root only")
    for path in (THEME,THEME.parent,THEME.parent.parent):
        st=path.lstat()
        if st.st_uid!=0 or st.st_mode&0o022 or stat.S_ISLNK(st.st_mode):
            raise ValueError("Unexpected theme ownership")
    backup=THEME.with_name("index.html.v3-before-brand14.bak")
    with backup.open("xb") as file:
        os.fchmod(file.fileno(),0o600)
        file.write(original)
        file.flush()
        os.fsync(file.fileno())
    if THEME.read_bytes()!=original:
        raise ValueError("Template changed during preparation")
    atomic(THEME,updated,0o644)
    print("Backup:",backup)
    print("BRAND14 THEME INSTALLED; no panel restart")


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print("Theme update held:",type(exc).__name__)
        raise SystemExit(1) from None
