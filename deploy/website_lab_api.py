"""One-mailbox, isolated website trial API. Never uses the production panel or bot DB for writes."""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import pwd
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from aiohttp import web
import requests

PANEL = 'http://127.0.0.1:18253/vpn4us-lab'
BASE = 'https://bot-test.vpn4us.ru:8443/vpn4us-lab-sub/'
DB = Path('/var/lib/vpn4us-test/data/data.db')
JOURNAL = DB.parent / 'web-lab' / 'trials.sqlite3'
ROUTE = '/web-trial-v22/issue'
HEX32 = re.compile(r'[0-9a-f]{32}\Z')
HEX64 = re.compile(r'[0-9a-f]{64}\Z')
SUB = re.compile(r'[A-Za-z0-9_-]{3,128}\Z')
LOG = logging.getLogger('website_lab')

class Rejected(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status

@contextmanager
def tx(path):
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN IMMEDIATE')
        db.execute('''CREATE TABLE IF NOT EXISTS web_claims(
            email_hash TEXT PRIMARY KEY, client_label TEXT NOT NULL UNIQUE,
            state TEXT NOT NULL CHECK(state IN ('reserved','issued','review')),
            expires_at INTEGER NOT NULL, subid TEXT,
            created_at INTEGER NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS web_nonces(nonce TEXT PRIMARY KEY, stamp INTEGER NOT NULL)''')
        yield db

def auth(raw, stamp, nonce, signature, cfg, now):
    if (len(raw)>1024 or not isinstance(stamp,str) or not re.fullmatch(r'[0-9]{10}',stamp)
            or abs(int(stamp)-now)>120 or not HEX32.fullmatch(nonce or '')
            or not HEX64.fullmatch(signature or '')):
        raise Rejected(403,'Unauthorized')
    msg=stamp.encode()+b'\n'+nonce.encode()+b'\n'+raw
    expected=hmac.new(bytes.fromhex(cfg['secret']),msg,hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected,signature):
        raise Rejected(403,'Unauthorized')
    try:
        body=json.loads(raw)
        if set(body)!={'email','operation'} or body['operation'] not in ('probe','issue'):
            raise ValueError()
        email=body['email']
        if not isinstance(email,str) or len(email)>254 or email!=email.strip().lower() or '@' not in email:
            raise ValueError()
        digest=hashlib.sha256(email.encode()).hexdigest()
    except (ValueError,TypeError,KeyError):
        raise Rejected(400,'Invalid request') from None
    if not hmac.compare_digest(digest,cfg['recipient_sha256']):
        raise Rejected(403,'Unauthorized')
    return digest,body['operation']

def admit(path,nonce,now):
    with tx(path) as db:
        db.execute('DELETE FROM web_nonces WHERE stamp<?',(now-300,))
        if db.execute('SELECT COUNT(*) FROM web_nonces').fetchone()[0]>=40:
            raise Rejected(429,'Too many requests')
        if db.execute('INSERT OR IGNORE INTO web_nonces VALUES(?,?)',(nonce,now)).rowcount!=1:
            raise Rejected(403,'Unauthorized')

def reserve(path,digest,now):
    with tx(path) as db:
        row=db.execute('SELECT * FROM web_claims WHERE email_hash=?',(digest,)).fetchone()
        if row:
            if row['state']!='issued':
                raise Rejected(409,'Previous request requires review')
            if row['expires_at']<=now:
                raise Rejected(409,'Trial already used')
            return dict(row),False
        if db.execute('SELECT COUNT(*) FROM web_claims').fetchone()[0]:
            raise Rejected(409,'Lab issuance limit reached')
        label='web_lab_'+secrets.token_hex(12)
        expiry=now+3*86400
        db.execute('INSERT INTO web_claims(email_hash,client_label,state,expires_at,created_at) VALUES(?,?,\'reserved\',?,?)',
                   (digest,label,expiry,now))
        return {'email_hash':digest,'client_label':label,'expires_at':expiry},True

def issue(path,digest,now,provision):
    row,fresh=reserve(path,digest,now)
    if fresh:
        try:
            subid=provision(row['client_label'],row['expires_at'])
            if not isinstance(subid,str) or not SUB.fullmatch(subid):
                raise ValueError('Invalid subid')
            with tx(path) as db:
                changed=db.execute("UPDATE web_claims SET state='issued',subid=? WHERE email_hash=? AND state='reserved'",(subid,digest)).rowcount
                if changed!=1:
                    raise RuntimeError('Invalid journal state')
            row['subid']=subid
        except Exception as exc:
            LOG.warning('Lab issuance requires review: %s',type(exc).__name__)
            with tx(path) as db:
                db.execute("UPDATE web_claims SET state='review' WHERE email_hash=? AND state='reserved'",(digest,))
            raise Rejected(409,'Previous request requires review') from None
    if not isinstance(row.get('subid'),str) or not SUB.fullmatch(row['subid']):
        raise Rejected(409,'Previous request requires review')
    return {'success':True,'link':BASE+row['subid'],'expires_at':row['expires_at'],'is_new':fresh}

def panel_token():
    from encryption import cipher_from_stored_key,unwrap_token
    from inbound_policy import get_policy
    with closing(sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        servers=db.execute('SELECT id,url,api_token,sub_url,is_active FROM servers').fetchall()
        if len(servers)!=1 or servers[0][:2]!=(1,PANEL) or servers[0][3:]!=(BASE,1):
            raise RuntimeError('Unexpected server configuration')
        key=db.execute("SELECT value FROM settings WHERE key='encryption_key'").fetchone()
        trial=db.execute("""SELECT name,price_rub,duration_days,traffic_gb,ip_limit,is_active FROM tariffs
                    WHERE id=(SELECT CAST(value AS INTEGER) FROM settings WHERE key='trial_tariff_id')""").fetchone()
        if trial!=('Пробный доступ',0,3,20,10,1) or not key:
            raise RuntimeError('Unexpected trial configuration')
    policy=get_policy(str(DB),1)
    if policy!={'mode':'manual','group_number':None,'inbound_ids':[1],'minimum_count':1,'allow_all':False}:
        raise RuntimeError('Unexpected inbound policy')
    wrapped=unwrap_token(servers[0][2])
    if not wrapped:
        raise RuntimeError('Missing encrypted lab token')
    return cipher_from_stored_key(key[0]).decrypt(wrapped).decode('utf-8')

def panel_request(session,method,path,**kwargs):
    r=session.request(method,PANEL+path,timeout=10,allow_redirects=False,**kwargs)
    if r.status_code!=200:
        raise RuntimeError('Lab API HTTP error')
    d=r.json()
    if not isinstance(d,dict) or d.get('success') is not True:
        raise RuntimeError('Lab API rejected request')
    return d.get('obj')

def isolated(rows):
    if not isinstance(rows,list) or len(rows)!=1:
        raise RuntimeError('Unexpected inbounds')
    row=rows[0]
    if (row.get('id')!=1 or row.get('remark')!='VPN4US lab local' or row.get('listen')!='127.0.0.1'
        or row.get('port')!=18444 or row.get('protocol')!='vless' or row.get('enable') is not True):
        raise RuntimeError('Lab inbound changed')
    return row

def provision(label,expiry):
    from vpn_creation_guard import gb_to_bytes,assert_absent_on_all_inbounds
    from vpn_client_verify import inspect_vless_client
    with requests.Session() as session:
        session.trust_env=False
        session.headers.update({'Authorization':'Bearer '+panel_token()})
        before=panel_request(session,'GET','/panel/api/inbounds/list')
        isolated(before)
        assert_absent_on_all_inbounds(before,label)
        # Exactly one POST. No automatic replay, no whole-inbound write.
        panel_request(session,'POST','/panel/api/clients/add',json={'client':{
            'email':label,'totalGB':gb_to_bytes(20),'expiryTime':expiry*1000,
            'limitIp':10,'enable':True},'inboundIds':[1]})
        after=panel_request(session,'GET','/panel/api/inbounds/list')
        row=isolated(after)
        verified=inspect_vless_client(after,[1],label,minimum_expiry_ms=expiry*1000)
        settings=row['settings']
        if isinstance(settings,str): settings=json.loads(settings)
        client=next(c for c in settings['clients'] if c['email']==label)
        if (int(client['totalGB'])!=gb_to_bytes(20) or int(client['limitIp'])!=10
                or abs(int(client['expiryTime'])-expiry*1000)>1000):
            raise RuntimeError('Client terms mismatch')
        return verified['subid']

def probe():
    with requests.Session() as session:
        session.trust_env=False
        session.headers.update({'Authorization':'Bearer '+panel_token()})
        isolated(panel_request(session,'GET','/panel/api/inbounds/list'))
    return {'success':True,'lab':True,'inbound':1,'mode':'test'}

def make_app(cfg,path=JOURNAL,provisioner=provision,probe_fn=probe):
    if set(cfg)!={'secret','recipient_sha256'} or not all(isinstance(v,str) and HEX64.fullmatch(v) for v in cfg.values()):
        raise ValueError('Invalid credentials')
    def reply(data,status=200):
        return web.json_response(data,status=status,headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})
    async def health(request):
        return reply({'status':'ok','mode':'test'})
    async def handler(request):
        try:
            if request.content_type!='application/json':
                raise Rejected(415,'JSON required')
            raw=await request.read()
            now=int(time.time())
            nonce=request.headers.get('X-VPN4US-Nonce','')
            digest,operation=auth(raw,request.headers.get('X-VPN4US-Time',''),nonce,request.headers.get('X-VPN4US-Signature',''),cfg,now)
            await asyncio.to_thread(admit,path,nonce,now)
            if operation=='probe':
                return reply(await asyncio.to_thread(probe_fn))
            return reply(await asyncio.to_thread(issue,path,digest,now,provisioner))
        except Rejected as exc:
            return reply({'success':False,'error':str(exc)},exc.status)
        except web.HTTPRequestEntityTooLarge:
            return reply({'success':False,'error':'Invalid request'},413)
        except Exception as exc:
            LOG.warning('Lab request failed: %s',type(exc).__name__)
            return reply({'success':False,'error':'Lab request failed'},503)
    app=web.Application(client_max_size=1024)
    app.router.add_get('/health',health)
    app.router.add_post(ROUTE,handler)
    return app

def main():
    if (os.geteuid()!=pwd.getpwnam('vpn4us-test').pw_uid or os.environ.get('VPN4US_DATA_DIR')!=str(DB.parent)
        or os.environ.get('VPN4US_PAYMENT_MODE')!='test'):
        raise RuntimeError('Isolated test identity required')
    cred=Path(os.environ['CREDENTIALS_DIRECTORY'])/'web-lab.json'
    cfg=json.loads(cred.read_text())
    web.run_app(make_app(cfg),host='127.0.0.1',port=18082,access_log=None,print=None)

if __name__=='__main__':
    logging.basicConfig(level=logging.INFO)
    main()
