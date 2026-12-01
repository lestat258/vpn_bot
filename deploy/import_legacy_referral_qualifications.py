"""One-time audited Yadreno paid-referrer qualification import; no bonus awards."""
import os
import socket
import sqlite3
import tempfile
from pathlib import Path
from contextlib import closing

OLD = Path("/root/YadrenoVPN/database/vpn_bot.db")
NEW = Path("/var/lib/vpn4us/data/data.db")


def import_qualifications(old, new, backup_callback):
    old.execute("BEGIN")
    rows = old.execute("""
        SELECT r.telegram_id,u.telegram_id,s.total_payments_count
        FROM referral_stats s
        JOIN users r ON r.id=s.referrer_id
        JOIN users u ON u.id=s.referral_id
        WHERE s.level=1 AND s.total_payments_count>0
          AND u.referred_by=r.id AND u.telegram_id>0 AND r.telegram_id>0
          AND u.merged_into_user_id IS NULL AND r.merged_into_user_id IS NULL
        ORDER BY r.telegram_id,u.telegram_id
    """).fetchall()
    # Require the exact audited aggregate; don't silently omit or add records.
    expected = old.execute("""
        SELECT COUNT(*),COALESCE(SUM(total_payments_count),0)
        FROM referral_stats WHERE level=1 AND total_payments_count>0
    """).fetchone()
    if expected != (3,7) or len(rows)!=3 or sum(r[2] for r in rows)!=7:
        raise ValueError("Historical statistics differ from audited 3 payers / 7 purchases")
    if len({(r,p) for r,p,c in rows})!=3 or len({r for r,p,c in rows})!=1:
        raise ValueError("Unexpected duplicate or recipient")
    new.execute("BEGIN IMMEDIATE")
    for recipient,payer,count in rows:
        if recipient==payer or type(count) is not int or count<=0:
            raise ValueError("Invalid qualification")
        if new.execute("SELECT COUNT(*) FROM users WHERE telegram_id=?",(recipient,)).fetchone()[0]!=1:
            raise ValueError("Missing or duplicate recipient")
        if new.execute("SELECT referrer_id FROM users WHERE telegram_id=?",(payer,)).fetchall()!=[(recipient,)]:
            raise ValueError("Restored relationship differs")
    backup_callback()
    new.execute("""CREATE TABLE IF NOT EXISTS referral_legacy_qualified(
        recipient_id INTEGER NOT NULL,
        payer_id INTEGER NOT NULL,
        historical_payment_count INTEGER NOT NULL CHECK(historical_payment_count>0),
        source TEXT NOT NULL CHECK(source='yadreno-cutover'),
        imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(recipient_id,payer_id),CHECK(recipient_id<>payer_id))""")
    wanted={(r,p,c,"yadreno-cutover") for r,p,c in rows}
    existing=set(new.execute("SELECT recipient_id,payer_id,historical_payment_count,source FROM referral_legacy_qualified"))
    if not existing.issubset(wanted):
        raise ValueError("Unexpected existing legacy qualifications")
    for row in sorted(wanted-existing):
        new.execute("""INSERT INTO referral_legacy_qualified
            (recipient_id,payer_id,historical_payment_count,source) VALUES(?,?,?,?)""",row)
    actual=set(new.execute("SELECT recipient_id,payer_id,historical_payment_count,source FROM referral_legacy_qualified"))
    if actual!=wanted:
        raise ValueError("Qualification verification failed")
    new.commit()
    return len(wanted-existing)


def main():
    if os.geteuid()!=0 or socket.gethostname().split(".")[0]!="panel2":
        raise RuntimeError("Panel2 root only")
    os.umask(0o077)
    def backup():
        dest=Path(tempfile.mkdtemp(prefix="referral-qualification-",dir="/root/vpn4us-backups"))/"database.before.db"
        with closing(sqlite3.connect(NEW.as_uri()+"?mode=ro",uri=True)) as src, closing(sqlite3.connect(dest)) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA integrity_check").fetchone()!=("ok",):
                raise ValueError("Backup integrity failed")
        print("Backup:",dest,flush=True)
    with closing(sqlite3.connect(OLD.as_uri()+"?mode=ro",uri=True)) as old, closing(sqlite3.connect(NEW.as_uri()+"?mode=rw",uri=True,timeout=10)) as new:
        added=import_qualifications(old,new,backup)
        print("Imported historical qualifications:",added)
        print("Historical paying referrals: 3")
        print("Historical bonus awards: unchanged")
        for key in ("referral_accrual_enabled","referral_redeem_enabled","referral_levels"):
            row=new.execute("SELECT value FROM settings WHERE key=?",(key,)).fetchone()
            print(key+":",row[0] if row else "not configured")
        for unit in ("vpn-bot.service","vpn-webhook.service"):
            import subprocess
            pid=int(subprocess.check_output(["systemctl","show",unit,"-p","MainPID","--value"]))
            env=Path(f"/proc/{pid}/environ").read_bytes().split(b"\0") if pid>0 else []
            print(unit,"accrual gate:","ON" if b"VPN4US_SAFE_REFERRAL_ACCRUAL=1" in env else "OFF")
        print("=== HISTORICAL QUALIFICATIONS STORED ===")
        print("Display and tier calculation need the new application release.")


if __name__=="__main__":
    main()
