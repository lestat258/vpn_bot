#!/usr/bin/env python3
"""Offline full-delta package/install/rollback smoke test with disposable key.

Never publishes a package, never accepts a real app/database directory.
The supplied checkouts are copied into a temporary directory; Engine uses a
fake service adapter and a synthetic database. This is not a real deployment.
"""
import argparse
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

def git(root,*args):
    return subprocess.check_output(["git","-C",str(root),*args])

def tracked(root):
    return set(git(root,"ls-files","-z").decode().split("\0"))-{""}

class Services:
    def __init__(self):
        self.events=[]
    def preflight(self): self.events.append("preflight")
    def stop(self): self.events.append("stop")
    def start(self): self.events.append("start")
    def health(self): self.events.append("health")
    def invalidate_cache(self,manifest): self.events.append("cache")

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--base",type=Path,required=True)
    parser.add_argument("--target",type=Path,required=True)
    parser.add_argument("--updater",type=Path,required=True)
    parser.add_argument("--channel",choices=("test","stable"),required=True)
    args=parser.parse_args()
    base,target=args.base.resolve(),args.target.resolve()
    sys.path.insert(0,str(args.updater.resolve()))
    from release_manifest import source_path,read_regular,verify
    from release_build import build
    from release_bundle import pack
    from release_engine import Engine
    from release_control import Controller
    from release_download import stage
    from release_transaction import current
    def allowed(p):
        try:
            source_path(p)
            return True
        except ValueError:
            return False
    old=set(filter(allowed,tracked(base)))
    new=set(filter(allowed,tracked(target)))
    assert not old-new,("Unsupported source removals",sorted(old-new))
    for name in ("requirements.txt","runtime_config.py","config.py"):
        a,b=base/name,target/name
        assert a.exists()==b.exists(),("External configuration/dependency presence changed",name)
        if a.exists():
            assert a.read_bytes()==b.read_bytes(),("External configuration/dependency changed",name)
    delta=sorted(p for p in new if p not in old or read_regular(base,p)!=read_regular(target,p))
    assert delta
    base_sha=git(base,"rev-parse","HEAD").decode().strip()
    target_sha=git(target,"rev-parse","HEAD").decode().strip()
    with tempfile.TemporaryDirectory(prefix="vpn4us-package-smoke-") as tmp:
        root=Path(tmp)
        app=root/"app"
        state=root/"state"
        app.mkdir(mode=0o700)
        state.mkdir(mode=0o700)
        (state/"packages").mkdir(mode=0o700)
        for name in old:
            dest=app/name
            dest.parent.mkdir(parents=True,exist_ok=True)
            dest.write_bytes(read_regular(base,name))
            dest.chmod(0o644)
        # Reproduce a known legacy mode on a changed, existing file.
        legacy=next(p for p in delta if p in old)
        (app/legacy).chmod(0o664)
        (state/"installed-revision").write_text(base_sha+"\n")
        db=root/"data.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE payments(id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO payments VALUES(1)")
        private,public=root/"private.pem",root/"public.pem"
        subprocess.run(["/usr/bin/openssl","genpkey","-algorithm","ED25519","-out",str(private)],check=True,capture_output=True)
        subprocess.run(["/usr/bin/openssl","pkey","-in",str(private),"-pubout","-out",str(public)],check=True,capture_output=True)
        package=build(base,target,root/"package",channel=args.channel,base=base_sha,target=target_sha,
                      files=delta,private_key=private)
        bundle=pack(package)
        services=Services()
        engine=Engine(app=app,state=state,db=db,public_key=public,channel=args.channel,
                      services=services,lock_path=root/"lock")
        controller=Controller(engine)
        assert stage(controller,target_sha,bundle)=="staged"
        assert controller.status()["installable"]
        assert not services.events
        assert (app/legacy).stat().st_mode&0o777==0o644
        manifest,changes=verify(controller.package(target_sha),public,app,channel=args.channel,
                                installed=base_sha,candidate=target_sha)
        assert len(changes)==len(delta)
        txn=engine.install(controller.package(target_sha),target_sha)
        assert engine.revision()==target_sha
        for p in new:
            assert read_regular(app,p)==read_regular(target,p),("Installed byte mismatch",p)
        with sqlite3.connect(txn/"database.before.db") as conn:
            assert conn.execute("SELECT id FROM payments").fetchall()==[(1,)]
        with sqlite3.connect(db) as conn:
            conn.execute("INSERT INTO payments VALUES(2)")
        engine.rollback(target_sha)
        assert engine.revision()==base_sha
        for p in old:
            assert read_regular(app,p)==read_regular(base,p),("Rollback mismatch",p)
        for p in new-old:
            assert not (app/p).exists(),("New file remained after rollback",p)
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT id FROM payments ORDER BY id").fetchall()==[(1,),(2,)]
        print("PASS:",args.channel,len(delta),"files;",len(bundle),"bundle bytes; full delta staged, installed, rolled back; payments preserved",flush=True)

if __name__=="__main__":
    main()
