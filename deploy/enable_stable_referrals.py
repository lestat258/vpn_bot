"""Activate prospective referral awards and automatic application on panel2 only."""
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from contextlib import closing

sys.path.insert(0,"/usr/local/lib/vpn4us-updater")
from release_panel2 import make_engine, prop, systemctl, UNITS
from release_engine import locked, backup_database
from release_manifest import require

TARGET="7b997b2d67a1b79a2f85b7c7a978ef8006344c83"
KEYS=("referral_accrual_enabled","referral_redeem_enabled")
GATES=(b"VPN4US_SAFE_REFERRAL_ACCRUAL=1",b"VPN4US_SAFE_REFERRAL_REDEEM=1")
DROP=b"[Service]\nEnvironment=VPN4US_SAFE_REFERRAL_ACCRUAL=1 VPN4US_SAFE_REFERRAL_REDEEM=1\n"


def exists(db,name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def check_pending(db):
    n=db.execute("""SELECT count(*) FROM payments p
        JOIN users u ON u.telegram_id=p.telegram_id
        LEFT JOIN payment_processing j ON j.payment_id=p.payment_id
        WHERE u.referrer_id>0 AND p.origin='native' AND p.tariff_id>0 AND p.amount_rub>0
        AND (p.status='pending' OR j.vpn_state IN ('processing','needs_review'))""").fetchone()[0]
    require(n==0,"Open or uncertain referred payments: "+str(n))
    if exists(db,"auto_renewal_operations"):
        clause=""
        if exists(db,"auto_renewal_resolutions"):
            clause=" AND NOT EXISTS(SELECT 1 FROM auto_renewal_resolutions r WHERE r.operation_id=a.operation_id)"
        n=db.execute("""SELECT count(*) FROM auto_renewal_operations a
          JOIN users u ON u.telegram_id=a.telegram_id
          WHERE u.referrer_id>0 AND a.state IN ('reserved','needs_review')"""+clause).fetchone()[0]
        require(n==0,"Open referred auto-renewals: "+str(n))
    # No retrospective application of any old award in this first activation.
    for table in ("referral_purchase_awards","referral_redemptions","referral_accrual_failures","referral_accrual_reviews"):
        if exists(db,table):
            require(db.execute("SELECT count(*) FROM "+table).fetchone()[0]==0,
                    "Existing referral operations require review: "+table)


def settings(db):
    return dict(db.execute("SELECT key,value FROM settings WHERE key IN (?,?)",KEYS))


def env(unit):
    pid=int(prop(unit,"MainPID"))
    require(pid>0,"No running process: "+unit)
    return Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")


def connect(engine):
    return sqlite3.connect(engine.db.as_uri()+"?mode=rw",uri=True,timeout=10)


def main():
    os.umask(0o077)
    engine=make_engine()
    services=engine.services
    with locked(engine.lock_path):
        engine.refuse_pending()
        require(engine.revision()==TARGET,"Unexpected installed STABLE revision")
        services.preflight()
        before={unit:env(unit) for unit in UNITS}
        require(all(b"VPN4US_REFUND_DISABLE_ACCESS=1" in e for e in before.values()),
                "Existing refund protection not enabled in all units")
        paths=[Path("/etc/systemd/system")/(unit+".d")/"95-referral-live.conf" for unit in UNITS]
        with closing(connect(engine)) as db:
            prior=settings(db)
            if all(prior.get(k)=="true" for k in KEYS) and all(all(g in e for g in GATES) for e in before.values()):
                print("=== REFERRAL PROGRAM ALREADY ACTIVE ===")
                return
            require(all(prior.get(k) in (None,"false") for k in KEYS),"Partial activation; review settings")
            require(all(not any(g in e for g in GATES) for e in before.values()),"Partial runtime activation")
            check_pending(db)
        for p in paths:
            require(not p.exists() and not p.is_symlink() and not p.parent.is_symlink(),"Unexpected drop-in: "+str(p))
        backup=Path(tempfile.mkdtemp(prefix="referral-activation-",dir="/root/vpn4us-backups"))
        backup_database(engine.db,backup/"database.before.db")
        print("Backup:",backup,flush=True)
        changed=False
        created=[]
        try:
            services.stop()
            # Check again with application services and their triggers stopped.
            with closing(connect(engine)) as db,db:
                db.execute("BEGIN IMMEDIATE")
                require(settings(db)==prior,"Settings changed during preflight")
                check_pending(db)
                db.executemany("INSERT INTO settings(key,value) VALUES(?,'true') ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                               [(k,) for k in KEYS])
            changed=True
            for p in paths:
                p.parent.mkdir(mode=0o755,exist_ok=True)
                require(not p.parent.is_symlink(),"Unexpected drop-in directory")
                with p.open("xb") as out:
                    created.append(p)
                    out.write(DROP)
            systemctl("daemon-reload")
            services.start()
            services.health()
            for unit in UNITS:
                e=env(unit)
                require(all(g in e for g in GATES),"Referral gate not active: "+unit)
                require(b"VPN4US_REFUND_DISABLE_ACCESS=1" in e,"Refund protection lost: "+unit)
                print(unit+": referral gates ON",flush=True)
            with closing(connect(engine)) as db:
                require(all(settings(db).get(k)=="true" for k in KEYS),"Referral settings not active")
                print("Activated at UTC:",db.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0],flush=True)
            print("Historical awards replay: none")
            print("=== REFERRAL PROGRAM ACTIVE ===",flush=True)
        except Exception:
            # Never restore the whole payment DB: new completed orders must survive.
            print("Activation failed; restoring prior flags and service configuration",flush=True)
            services.stop()
            with closing(connect(engine)) as db,db:
                db.execute("BEGIN IMMEDIATE")
                if changed:
                    for k in KEYS:
                        if k in prior:
                            db.execute("UPDATE settings SET value=? WHERE key=?",(prior[k],k))
                        else:
                            db.execute("DELETE FROM settings WHERE key=?",(k,))
            for p in created:
                p.unlink()
            systemctl("daemon-reload")
            services.start()
            services.health()
            print("Prior service configuration restored; payment database not rolled back",flush=True)
            raise


if __name__=="__main__":
    main()
