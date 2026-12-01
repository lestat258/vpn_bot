"""Pinned STABLE V13 manual SSH install; preserve live referral and refund gates."""
import json
import os
import stat
import sqlite3
import sys
import tempfile
from pathlib import Path
from contextlib import closing

sys.path.insert(0,"/usr/local/lib/vpn4us-updater")
from release_panel2 import make_engine, STATE, UNITS, prop
from release_panel2_worker import completion
from release_control import Controller
from release_engine import locked
from release_download import fetch_bundle, stage
from release_bundle import unpack
from release_manifest import require, verify
from release_transaction import destination, trusted_directory, current

BASE="7b997b2d67a1b79a2f85b7c7a978ef8006344c83"
TARGET="20699a8c384cd583a720eb7f2780853c208d0135"
GATES=(b"VPN4US_PAYMENT_MODE=live",b"VPN4US_REFUND_DISABLE_ACCESS=1",
       b"VPN4US_SAFE_REFERRAL_ACCRUAL=1",b"VPN4US_SAFE_REFERRAL_REDEEM=1")

def repair_group_write(engine,target,bundle):
    # Verify signature, complete payload, and every base digest BEFORE chmod.
    with tempfile.TemporaryDirectory(prefix="ssh-preflight-",dir=STATE) as tmp:
        package=Path(tmp)/"bundle"
        unpack(bundle,package)
        with locked(engine.lock_path):
            engine.refuse_pending()
            manifest,changes=verify(package,engine.public_key,engine.app,channel="stable",
                installed=engine.revision(),candidate=target)
            repair=[]
            for entry in manifest["files"]:
                p=destination(engine.app,entry["path"])
                if entry["before"] is None:
                    require(not p.exists(),"Unexpected existing file")
                    continue
                info=p.lstat()
                mode=stat.S_IMODE(info.st_mode)
                require(stat.S_ISREG(info.st_mode) and info.st_uid==0 and info.st_nlink==1
                    and not mode & 0o7002,"Unsafe source metadata: "+entry["path"])
                if mode & 0o020:
                    repair.append((p,mode))
            for path,_,new in changes:
                if path.endswith(".py"):
                    compile(new,path,"exec")
            for p,mode in repair:
                p.chmod(mode & ~0o020)
                print("Verified permissions:",p.relative_to(engine.app),flush=True)
            for entry in manifest["files"]:
                require(current(engine.app,entry["path"])[0]==entry["before"],"Source mismatch")
            print("Signed preflight OK:",target[:12],flush=True)

def install(controller,target,bundle):
    engine=controller.engine
    repair_group_write(engine,target,bundle)
    print("Release package:",stage(controller,target,bundle),flush=True)
    replies=[]
    controller.handle(("INSTALL "+target+"\n").encode(),replies.append)
    require(replies and replies[0].get("state")=="accepted","Installation not admitted: "+str(replies))
    result=controller.last_result()
    print("Operation:",json.dumps(result),flush=True)
    require(result=={"action":"install","revision":target,"state":"succeeded"} and
            engine.revision()==target,"Installation failed or recovery required")
    print("Rollback transaction:",(STATE/"last-transaction").read_text().strip(),flush=True)


def verify_live(engine):
    for unit in UNITS:
        pid=int(prop(unit,"MainPID"))
        require(pid>0,"No active process: "+unit)
        env=Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        require(all(g in env for g in GATES),"Missing production gates: "+unit)
        print(unit+": active; live payments, refund guard, referrals ON",flush=True)
    with closing(sqlite3.connect(engine.db.as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
        flags=dict(db.execute("SELECT key,value FROM settings WHERE key IN ('referral_accrual_enabled','referral_redeem_enabled')"))
        require(all(flags.get(k)=="true" for k in ("referral_accrual_enabled","referral_redeem_enabled")),"Referral settings not active")
        print("Referral database flags: ON",flush=True)

def main():
    os.umask(0o077)
    engine=make_engine()
    controller=Controller(engine,completion=completion)
    repo=trusted_directory(STATE/"download-repo.git")
    with locked(STATE/"download.lock"):
        engine.services.preflight()
        engine.refuse_pending()
        require(not controller.status()["recovery_required"],"Recovery required")
        verify_live(engine)
        installed=engine.revision()
        if installed==TARGET:
            print("Already installed:",TARGET)
        else:
            require(installed==BASE,"Unexpected installed version: "+installed)
            remote,bundle=fetch_bundle(repo,"stable")
            require(remote==TARGET,"Expected signed STABLE V13 has not been published")
            install(controller,TARGET,bundle)
        engine.services.health()
        verify_live(engine)
        require(engine.revision()==TARGET,"Unexpected revision")
        print("Installed:",engine.revision(),flush=True)
        print("=== STABLE V13 INSTALLED ===",flush=True)

if __name__=="__main__":
    main()
