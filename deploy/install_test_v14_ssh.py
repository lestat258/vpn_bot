"""Root SSH install of the pinned TEST V14 package; no production services."""
import grp
import json
import os
import socket
import stat
import sys
import tempfile
from pathlib import Path

sys.path.insert(0,"/usr/local/lib/vpn4us-updater")
from release_node1 import APP, STATE, DB, UNITS, systemctl
from release_control_worker import MaintenanceServices
from release_engine import Engine, locked
from release_control import Controller
from release_completion import publish
from release_download import fetch_bundle, stage
from release_bundle import unpack
from release_manifest import require, verify
from release_transaction import destination, trusted_directory, current

BASE="c7addee164beb025f93005b3ddd096379c365d95"
TARGET="60b29143c02315e2111118c25e477c800d4552db"

def repair_group_write(engine,target,bundle):
    # Verify signature, complete payload, and every base digest BEFORE chmod.
    with tempfile.TemporaryDirectory(prefix="ssh-preflight-",dir=STATE) as tmp:
        package=Path(tmp)/"bundle"
        unpack(bundle,package)
        with locked(engine.lock_path):
            engine.refuse_pending()
            manifest,changes=verify(package,engine.public_key,engine.app,channel="test",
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


def completion(event_id,action,revision,outcome,installed):
    publish(STATE/"notice-outbox",grp.getgrnam("vpn4us-test").gr_gid,event_id,action,revision,outcome,installed)
    systemctl("--no-block","start","vpn4us-test-update-notices.service")

def main():
    require(os.geteuid()==0 and socket.gethostname().split(".")[0]=="node1","TEST node1 only")
    os.umask(0o077)
    engine=Engine(app=APP,state=STATE,db=DB,public_key=STATE/"test-public.pem",channel="test",
                  services=MaintenanceServices(),lock_path="/run/vpn4us-test-release.lock")
    controller=Controller(engine,completion=completion)
    repo=trusted_directory(STATE/"download-repo.git")
    with locked(STATE/"download.lock"):
        engine.services.preflight()
        engine.refuse_pending()
        require(not controller.status()["recovery_required"],"Recovery required")
        installed=engine.revision()
        if installed==TARGET:
            print("Already installed:",TARGET)
        else:
            require(installed==BASE,"Unexpected installed version: "+installed)
            remote,bundle=fetch_bundle(repo,"test")
            require(remote==TARGET,"Expected signed TEST V14 has not been published")
            install(controller,TARGET,bundle)
    engine.services.health()
    print("Installed:",engine.revision(),flush=True)
    for unit in UNITS:
        print(unit,systemctl("is-active",unit),flush=True)
    print("=== TEST V14 INSTALLED ===",flush=True)

if __name__=="__main__":
    main()
