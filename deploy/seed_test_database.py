"""Offline synthetic data for node1 TEST V20. Never calls any external API."""
import argparse
import os
import pwd
import socket
import sqlite3
import uuid
from collections import Counter
from contextlib import closing
from datetime import datetime,timedelta,timezone
from pathlib import Path

DB=Path("/var/lib/vpn4us-test/data/data.db")
APP=Path("/opt/vpn4us-test")
REV=Path("/var/lib/vpn4us-updater/installed-revision")
BASE=9000000000000000000
BATCH="vpn4us-qa-v1"
NAMES=("Регистрация","Пробный активный","Пробный истёк","Платный активный",
       "Несколько ключей","Платный истёк","Заблокирован","Ожидает оплаты",
       "Отменён","Полный возврат","Частичный возврат","Баланс")
COUNT=96

def require(ok,msg):
    if not ok:raise RuntimeError(msg)

def stamp(now,days=0):
    return (now+timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")

def seed(db,now):
    db.execute("BEGIN IMMEDIATE")
    require(db.execute("PRAGMA quick_check").fetchone()[0]=="ok","Database integrity failure")
    require(db.execute("SELECT id,url,sub_url FROM servers WHERE is_active=1").fetchall()==[
        (1,"http://127.0.0.1:18253/vpn4us-lab","https://bot-test.vpn4us.ru:8443/vpn4us-lab-sub/")],
        "Expected only isolated lab server")
    require("origin" in {r[1] for r in db.execute("PRAGMA table_info(payments)")},
            "Payment origin migration missing")
    db.execute("""CREATE TABLE IF NOT EXISTS qa_fixture_batches (
        batch TEXT PRIMARY KEY, created_at TEXT NOT NULL, user_count INTEGER NOT NULL,
        subscription_count INTEGER NOT NULL, payment_count INTEGER NOT NULL)""")
    existing=db.execute("SELECT user_count,subscription_count,payment_count FROM qa_fixture_batches WHERE batch=?",(BATCH,)).fetchone()
    if existing:
        db.rollback()
        return dict(zip(("users","subscriptions","payments"),existing)),False
    require(not db.execute("SELECT 1 FROM users WHERE telegram_id BETWEEN ? AND ? OR username LIKE 'qa_v20_%' LIMIT 1",(BASE+1,BASE+COUNT)).fetchone(),"Fixture user collision")
    require(not db.execute("SELECT 1 FROM payments WHERE telegram_id BETWEEN ? AND ? OR payment_id LIKE 'qa-v20:%' LIMIT 1",(BASE+1,BASE+COUNT)).fetchone(),"Fixture payment collision")
    require(not db.execute("SELECT 1 FROM subscriptions WHERE telegram_id BETWEEN ? AND ? OR xui_email LIKE 'qa_v20_%' LIMIT 1",(BASE+1,BASE+COUNT)).fetchone(),"Fixture subscription collision")
    trial=db.execute("""SELECT t.id,t.price_rub,t.duration_days FROM tariffs t JOIN settings s
        ON s.key='trial_tariff_id' AND CAST(s.value AS INTEGER)=t.id WHERE t.is_active=1""").fetchone()
    require(trial is not None and trial[1:]==(0,3),"Expected active trial tariff")
    paid=db.execute("""SELECT id,price_rub,duration_days FROM tariffs
        WHERE is_active=1 AND price_rub>0 AND duration_days>0
        ORDER BY CASE WHEN duration_days=30 THEN 0 ELSE 1 END,id""").fetchall()
    require(paid,"No active paid tariff")
    # Keep one ordinary monthly tariff for the active/expired scenarios.
    monthly=paid[0]
    stats=Counter(users=0,subscriptions=0,payments=0)
    def sub(owner,num,tariff,begin,end,active,traffic):
        email=f"qa_v20_{owner-BASE:03d}_{num}"
        uid=str(uuid.uuid5(uuid.NAMESPACE_URL,"vpn4us-qa.invalid/"+email))
        cur=db.execute("""INSERT INTO subscriptions(telegram_id,tariff_id,xui_client_uid,xui_email,
            start_date,end_date,traffic_used_gb,is_active,auto_renew,sub_url,server_id,managed_by_vpn4us,xui_subid)
            VALUES(?,?,?,?,?,?,?,?,0,NULL,NULL,0,NULL)""",
            (owner,tariff[0],uid,email,stamp(now,begin),stamp(now,end),traffic,active))
        stats["subscriptions"]+=1
        return cur.lastrowid
    def pay(owner,num,tariff,when,*,state="paid",sid=None,refund="none",trial_payment=False):
        pid=f"trial:{owner}" if trial_payment else f"qa-v20:{owner-BASE:03d}:{num}"
        price=tariff[1]
        db.execute("""INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status,created_at,origin)
            VALUES(?,?,?,?,?,?,'historical')""",(pid,owner,tariff[0],price,state,stamp(now,when)))
        db.execute("""INSERT INTO payment_processing(payment_id,is_legacy,payment_state,vpn_state,tax_state,
            refund_state,subscription_id,created_at,updated_at) VALUES(?,1,?,?,?,?,?,?,?)""",
            (pid,{"paid":"verified","pending":"pending","canceled":"canceled"}[state],
             "done" if sid else "not_started","skipped",refund,sid,stamp(now,when),stamp(now,when)))
        stats["payments"]+=1
    # Insert all owners first; referrals are only between synthetic users.
    for i in range(1,COUNT+1):
        g,j=divmod(i-1,8)
        owner=BASE+i
        parent=0 if i<=8 else BASE+1+((i-9)//3)%8
        age=100-((i*7)%86)
        db.execute("""INSERT INTO users(telegram_id,username,first_name,referrer_id,balance,is_blocked,created_at)
            VALUES(?,?,?,?,?,?,?)""",(owner,f"qa_v20_{i:03d}",f"[TEST] {NAMES[g]} {j+1:02d}",parent,
               (j+1)*75 if g==11 else 0,int(g==6),stamp(now,-age)))
        stats["users"]+=1
    for i in range(1,COUNT+1):
        g,j=divmod(i-1,8)
        owner=BASE+i
        age=100-((i*7)%86)
        dur=monthly[2]
        if g in (1,2):
            end=(1+j%2) if g==1 else -(4+j)
            begin=end-3
            sid=sub(owner,1,trial,begin,end,int(g==1),round(j*1.35,2))
            pay(owner,1,trial,begin,sid=sid,trial_payment=True)
            db.execute("INSERT INTO trial_claims(telegram_id,tariff_id,state,subscription_id,created_at) VALUES(?,?,'historical',?,?)",
                       (owner,trial[0],sid,stamp(now,begin)))
        elif g in (3,4,5,6,9,10):
            count=2+j%3 if g==4 else 1
            for k in range(1,count+1):
                tariff=monthly if k==1 else paid[(k-1)%len(paid)]
                days=tariff[2]
                # Expired cases stay historical even when short test tariffs are installed.
                if g in (5,9):
                    end=-(2+j);begin=max(-age,end-days)
                    active=0
                else:
                    begin=-min(age,max(0,min(days-1,1+j+k)))
                    end=begin+days
                    active=1
                sid=sub(owner,k,tariff,begin,end,active,round((j+k)*2.17,2))
                pay(owner,k,tariff,begin,sid=sid,
                    refund="full_done" if g==9 else "partial_review" if g==10 else "none")
                # Additional historical purchases populate multiple calendar months.
                if g in (3,4,5) and k==1 and age>=35:
                    pay(owner,99,tariff,-min(age,35+j*6))
        elif g in (7,8):
            pay(owner,1,monthly,-(j%5),state="pending" if g==7 else "canceled")
        elif g==11:
            # Historical display-only deposit; no fake balance-operation/provider journal.
            pay(owner,1,(0,(j+1)*75,0),-min(age,10+j*5))
    require(stats["users"]==COUNT,"Unexpected user count")
    db.execute("INSERT INTO qa_fixture_batches VALUES(?,?,?,?,?)",
               (BATCH,stamp(now),stats["users"],stats["subscriptions"],stats["payments"]))
    require(not db.execute("""SELECT 1 FROM payments WHERE telegram_id BETWEEN ? AND ? AND origin<>'historical'""",
                           (BASE+1,BASE+COUNT)).fetchone(),"Nonhistorical fixture payment")
    require(not db.execute("""SELECT 1 FROM subscriptions WHERE telegram_id BETWEEN ? AND ?
                 AND (managed_by_vpn4us<>0 OR auto_renew<>0 OR server_id IS NOT NULL)""",
                           (BASE+1,BASE+COUNT)).fetchone(),"Unsafe fixture subscription")
    return dict(stats),True

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--apply",action="store_true")
    args=parser.parse_args()
    require(socket.gethostname().split(".")[0]=="node1","Test node1 only")
    require(pwd.getpwuid(os.geteuid()).pw_name=="vpn4us-test","Run as vpn4us-test")
    require(os.environ.get("VPN4US_PAYMENT_MODE")=="test","Test mode required")
    require(os.environ.get("VPN4US_DATA_DIR")==str(DB.parent),"Wrong data directory")
    require(DB.is_file() and DB.resolve()==DB,"Unexpected database location")
    require(APP.is_dir() and APP.resolve()==APP,"Unexpected app")
    now=datetime.now(timezone.utc).replace(tzinfo=None)
    with closing(sqlite3.connect(DB.as_uri()+"?mode=rw",uri=True,timeout=20)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        stats,changed=seed(db,now)
        print("Fixture counts:",stats)
        if not changed:
            print("Already seeded; no changes made.")
            return
        if not args.apply:
            db.rollback()
            print("DRY RUN OK; rolled back all fixture changes.")
            return
        # The write lock keeps other writers out while copying the committed pre-seed snapshot.
        backup_dir=DB.parent/"qa-fixture-backups"
        backup_dir.mkdir(mode=0o700,exist_ok=True)
        require(backup_dir.resolve()==backup_dir and backup_dir.stat().st_uid==os.geteuid()
                and backup_dir.stat().st_mode & 0o077==0,"Unsafe backup directory")
        backup=backup_dir/(now.strftime("%Y%m%dT%H%M%SZ")+"-"+uuid.uuid4().hex[:8]+".db")
        fd=os.open(backup,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        os.close(fd)
        with closing(sqlite3.connect(DB.as_uri()+"?mode=ro",uri=True,timeout=20)) as old,closing(sqlite3.connect(backup)) as copy:
            old.backup(copy)
            require(copy.execute("PRAGMA quick_check").fetchone()[0]=="ok","Backup failed")
        print("Backup:",backup)
        db.commit()
        print("=== TEST FIXTURES INSTALLED ===")

if __name__=="__main__":
    os.umask(0o077)
    main()
