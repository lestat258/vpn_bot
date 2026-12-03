#!/usr/bin/env python3
"""Exercise actual V22/TEST source migrations on synthetic data only.

Invoked by CI, outside the application package. Never accepts a live DB path.
Each source runs in its own Python interpreter with a clean environment and
a temporary absolute data directory. No bot or provider credentials.
"""
import argparse
import collections
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

PROTECTED=("users","subscriptions","payments","payment_processing","servers",
           "promocodes","promocode_uses","trial_claims","subscription_inbound_memberships")

RUN=r"""
import sys,socket
def forbidden(*args,**kwargs):
    raise RuntimeError("Network forbidden in migration smoke test")
socket.socket.connect=forbidden
socket.socket.connect_ex=forbidden
socket.create_connection=forbidden
socket.getaddrinfo=forbidden
sys.path.insert(0,sys.argv[1])
from database import init_db
assert init_db() is True
"""

def migrate(source,data):
    subprocess.run([sys.executable,"-I","-c",RUN,str(source.resolve())],
                   cwd=source,env={"PATH":os.environ["PATH"],"HOME":str(data.parent),
                   "VPN4US_DATA_DIR":str(data.resolve()),"PYTHONDONTWRITEBYTECODE":"1"},
                   check=True,timeout=60)

def seed(db):
    tid=db.execute("SELECT id FROM tariffs WHERE price_rub>0 ORDER BY id LIMIT 1").fetchone()[0]
    db.execute("INSERT INTO users(telegram_id,username,balance) VALUES(1001,'fixture',87.5),(1002,'fixture2',0)")
    db.execute("INSERT INTO servers(id,name,url,api_token) VALUES(1,'fixture','https://invalid.example','fixture-token')")
    db.execute("""INSERT INTO subscriptions(telegram_id,tariff_id,xui_client_uid,xui_email,end_date,
        server_id,managed_by_vpn4us,sub_url) VALUES(1001,?,'fixture-uid','fixture-email','2099-12-31',1,1,'fixture-link')""",(tid,))
    db.execute("""INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status)
        VALUES('fixture-paid',1001,?,120,'paid'),('fixture-pending',1002,?,120,'pending')""",(tid,tid))
    db.execute("INSERT INTO promocodes(code,discount_percent) VALUES('FIXTURE',10)")
    db.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                   [("tax_enabled","true"),("referral_accrual_enabled","true"),
                    ("referral_redeem_enabled","false"),("auto_renew_enabled","false"),
                    ("lifecycle_sync_enabled","false"),("ios_icons_enabled","false")])

def columns(db,table):
    return [r[1] for r in db.execute('PRAGMA table_info("'+table+'")')]

def rows(db,table,cols):
    select=",".join('"'+c+'"' for c in cols)
    return collections.Counter(db.execute('SELECT '+select+' FROM "'+table+'"').fetchall())

def snapshot(db):
    return {t:(columns(db,t),rows(db,t,columns(db,t))) for t in PROTECTED if columns(db,t)}

def settings(db):
    return dict(db.execute("SELECT key,value FROM settings"))

def assert_preserved(db,before,old_settings,old_tariffs):
    assert db.execute("PRAGMA integrity_check").fetchall()==[("ok",)]
    for table,(cols,expected) in before.items():
        assert rows(db,table,cols)==expected,("Existing data differs",table)
    current=settings(db)
    for k,v in old_settings.items():
        assert current.get(k)==v,("Existing setting differs",k)
    for t in old_tariffs:
        assert db.execute("SELECT * FROM tariffs WHERE id=?",(t[0],)).fetchone()==t,("Existing tariff differs",t[0])
    admins=db.execute("""SELECT price_rub,duration_days,traffic_gb,ip_limit,is_active
        FROM tariffs WHERE lower(trim(name))='admin tariff'""").fetchall()
    assert admins==[(0,0,0,0,0)],"Missing or duplicated hidden Admin Tariff"

def check(base,target):
    with tempfile.TemporaryDirectory(prefix="vpn4us-v23-migration-") as tmp:
        data=Path(tmp)/"data"
        data.mkdir(mode=0o700)
        path=data/"data.db"
        migrate(base,data)
        with sqlite3.connect(path) as db:
            seed(db)
            db.commit()
            original=snapshot(db)
            config=settings(db)
            tariffs=db.execute("SELECT * FROM tariffs ORDER BY id").fetchall()
        migrate(target,data)
        with sqlite3.connect(path) as db:
            assert_preserved(db,original,config,tariffs)
            first=snapshot(db)
            first_settings=settings(db)
            first_tariffs=db.execute("SELECT * FROM tariffs ORDER BY id").fetchall()
        migrate(target,data)
        with sqlite3.connect(path) as db:
            assert_preserved(db,first,first_settings,first_tariffs)
        # Reinitialize the old source on the migrated DB: source rollback
        # only. This does not claim that V23-only queued work can run in V22.
        migrate(base,data)
        with sqlite3.connect(path) as db:
            assert_preserved(db,first,first_settings,first_tariffs)
        print("PASS: base → V23 → V23 → base; preserved",len(original),"core tables",flush=True)

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--base",type=Path,required=True)
    parser.add_argument("--target",type=Path,required=True)
    args=parser.parse_args()
    check(args.base,args.target)

if __name__=="__main__":
    main()
