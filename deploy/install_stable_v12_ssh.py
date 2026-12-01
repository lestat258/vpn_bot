"""Operator-only SSH install of the pinned STABLE V12 release.

Uses the independent, permanently pinned STABLE signing key and existing
transaction engine. Never starts an arbitrary service or changes VPN config.
"""
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

sys.path.insert(0,"/usr/local/lib/vpn4us-updater")
from release_panel2 import make_engine, STATE
from release_panel2_worker import completion
from release_control import Controller
from release_engine import locked
from release_download import fetch_bundle, git, stage, ORIGIN
from release_bundle import unpack, MAX_BUNDLE
from release_manifest import require, verify
from release_transaction import destination, trusted_directory, current

BASE="fe4483df89e09f2cc84159fea20fb7302e3aff18"
TARGET="7b997b2d67a1b79a2f85b7c7a978ef8006344c83"
OLDER="833bfe34f1aac1d2ae6f222419ac545fd09441dc"
OLD_PACKAGE="159157ca15b8046a7ea510af1c4776918a623dd0"

def old_bundle(repo):
    require(git(repo,"remote","get-url","origin").strip().decode() in (ORIGIN,ORIGIN+".git"),"Wrong package origin")
    git(repo,"fetch","--depth=1","--no-tags","--no-recurse-submodules","--no-write-fetch-head","origin",OLD_PACKAGE)
    require(git(repo,"rev-parse","--verify",OLD_PACKAGE+"^{commit}").decode().strip()==OLD_PACKAGE,"Wrong prior package")
    spec=OLD_PACKAGE+":release-bundle.json"
    require(git(repo,"cat-file","-t",spec).strip()==b"blob","Invalid bundle")
    size=int(git(repo,"cat-file","-s",spec))
    require(0<size<=MAX_BUNDLE,"Bundle exceeds limit")
    data=git(repo,"cat-file","blob",spec)
    require(len(data)==size,"Bundle size mismatch")
    return data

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

def main():
    os.umask(0o077)
    engine=make_engine()
    controller=Controller(engine,completion=completion)
    repo=trusted_directory(STATE/"download-repo.git")
    with locked(STATE/"download.lock"):
        engine.services.preflight()
        engine.refuse_pending()
        require(not controller.status()["recovery_required"],"Recovery required")
        installed=engine.revision()
        if installed==TARGET:
            print("Already installed:",TARGET)
            return
        require(installed in (OLDER,BASE),"Unexpected installed version: "+installed)
        remote,bundle=fetch_bundle(repo,"stable")
        require(remote==TARGET,"Expected signed STABLE V12 has not been published")
        if installed==OLDER:
            print("Installing previous signed STABLE release first",flush=True)
            install(controller,BASE,old_bundle(repo))
        install(controller,TARGET,bundle)
    engine.services.health()
    print("Installed:",engine.revision(),flush=True)
    for unit in ("vpn-bot.service","vpn-admin.service","vpn-webhook.service"):
        from release_panel2 import prop
        pid=int(prop(unit,"MainPID"))
        env=Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        print(unit,"active; payment live:",b"VPN4US_PAYMENT_MODE=live" in env,
              "; refund protection:",b"VPN4US_REFUND_DISABLE_ACCESS=1" in env,flush=True)
    print("=== STABLE V12 INSTALLED ===",flush=True)

if __name__=="__main__":
    main()
