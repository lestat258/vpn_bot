"""Offline rehearsal: actual V26 source bytes, synthetic DB, disposable signing key.
No production credentials, real services, GitHub writes, or remote API calls.
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from contextlib import closing

ROOT=Path.cwd()
BASE=os.environ["BASE_SHA"]
TARGET=os.environ["TARGET_SHA"]
TRUSTED=os.environ["TRUSTED_SHA"]
CHANNEL=os.environ["RELEASE_CHANNEL"]
sys.path.insert(0,str(ROOT/"trusted"))
from release_manifest import source_path,verify_signature
from release_build import build
from release_bundle import pack,unpack
from release_engine import Engine

def git(path,*args):
    return subprocess.check_output(["git","-C",str(path),*args])

def source_inventory(root):
    result={}
    for path in git(root,"ls-files","-z").decode().split("\0"):
        if not path: continue
        try: source_path(path)
        except ValueError: continue
        result[path]=(root/path).read_bytes()
    return result

def main():
    old,new=ROOT/"baseline",ROOT/"candidate"
    for folder,sha in ((old,BASE),(new,TARGET),(ROOT/"trusted",TRUSTED)):
        assert git(folder,"rev-parse","HEAD").decode().strip()==sha
    assert git(new,"merge-base",BASE,TARGET).decode().strip()==BASE
    before,after=source_inventory(old),source_inventory(new)
    assert not before.keys()-after.keys()
    raw=git(new,"diff","--name-status","--no-renames","-z",BASE,TARGET).decode().split("\0")
    assert raw[-1]==""
    files=[]
    for status,path in zip(raw[0:-1:2],raw[1:-1:2]):
        if "/" not in path and path.startswith("test_") and path.endswith(".py"): continue
        assert status in ("A","M"),(status,path)
        source_path(path)
        files.append(path)
    assert set(files)=={p for p in after if before.get(p)!=after[p]}
    assert 0<len(files)<=128
    # Compare all deployable source bytes against the exact accepted TEST.
    accepted=ROOT/"accepted-test"
    assert git(accepted,"rev-parse","HEAD").decode().strip()==os.environ["ACCEPTED_TEST_SHA"]
    expected=source_inventory(accepted)
    assert set(after)==set(expected), (set(after)-set(expected),set(expected)-set(after))
    for path,data in after.items():
        if path!="release_notes_data.py":
            assert expected[path]==data,path
        assert (ROOT/path).read_bytes()==data,path
    assert (old/"requirements.txt").read_bytes()==(new/"requirements.txt").read_bytes()
    with tempfile.TemporaryDirectory() as tmp:
        tmp=Path(tmp)
        app=tmp/"app"
        shutil.copytree(old,app,ignore=shutil.ignore_patterns(".git","__pycache__"))
        state=tmp/"state";state.mkdir(mode=0o700)
        data=tmp/"data";data.mkdir(mode=0o700)
        home=tmp/"home";home.mkdir(mode=0o700)
        db=data/"data.db"
        env={"PATH":os.environ["PATH"],"HOME":str(home),"VPN4US_DATA_DIR":str(data),
             "PYTHONDONTWRITEBYTECODE":"1","TZ":"UTC"}
        def initialize():
            subprocess.run([sys.executable,"-c","from database import init_db; assert init_db()"],
                           cwd=app,env=env,check=True,timeout=45)
        initialize()
        with closing(sqlite3.connect(db)) as c,c:
            c.execute("INSERT INTO users(telegram_id,username,balance) VALUES(987654321,'fixture',123.45)")
            tariff=c.execute("SELECT id FROM tariffs WHERE duration_days>0 LIMIT 1").fetchone()[0]
            c.execute("INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status) VALUES('fixture-before',987654321,?,123.45,'paid')",(tariff,))
            c.execute("INSERT INTO subscriptions(telegram_id,tariff_id,xui_client_uid,xui_email,end_date) VALUES(987654321,?,'fixture','fixture@invalid','2099-01-01')",(tariff,))
        private,public=tmp/"private.pem",tmp/"public.pem"
        subprocess.run(["openssl","genpkey","-algorithm","ED25519","-out",str(private)],check=True)
        subprocess.run(["openssl","pkey","-in",str(private),"-pubout","-out",str(public)],check=True)
        package=build(old,new,tmp/"package",channel=CHANNEL,base=BASE,target=TARGET,files=files,private_key=private)
        bundle=pack(package)
        unpack(bundle,tmp/"unpacked")
        verify_signature(tmp/"unpacked",public)
        (state/"installed-revision").write_text(BASE+"\n")
        class SimulatedServices:
            def preflight(self): pass
            def stop(self): pass
            def start(self): pass
            def invalidate_cache(self,manifest): pass
            def health(self): initialize()
        engine=Engine(app=app,state=state,db=db,public_key=public,channel=CHANNEL,
                      services=SimulatedServices(),lock_path=tmp/"lock")
        transaction=engine.install(tmp/"unpacked",TARGET)
        assert engine.revision()==TARGET
        assert all((app/path).read_bytes()==value for path,value in after.items())
        with closing(sqlite3.connect(transaction/"database.before.db")) as c:
            assert c.execute("PRAGMA integrity_check").fetchall()==[("ok",)]
            assert c.execute("SELECT count(*) FROM payments WHERE payment_id='fixture-before'").fetchone()==(1,)
        with closing(sqlite3.connect(db)) as c,c:
            assert c.execute("PRAGMA integrity_check").fetchall()==[("ok",)]
            assert c.execute("SELECT balance FROM users WHERE telegram_id=987654321").fetchone()==(123.45,)
            assert c.execute("SELECT managed_by_vpn4us FROM subscriptions WHERE xui_email='fixture@invalid'").fetchone()==(0,)
            assert c.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='idx_v24_subscriptions_server'").fetchone()
            c.execute("INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status) VALUES('fixture-after',987654321,?,10,'paid')",(tariff,))
        engine.rollback(TARGET)
        assert engine.revision()==BASE
        assert all((app/path).read_bytes()==value for path,value in before.items())
        assert all(not (app/path).exists() for path in after.keys()-before.keys())
        with closing(sqlite3.connect(db)) as c:
            assert c.execute("PRAGMA integrity_check").fetchall()==[("ok",)]
            assert c.execute("SELECT count(*) FROM payments WHERE payment_id IN ('fixture-before','fixture-after')").fetchone()==(2,)
            assert c.execute("SELECT xui_email FROM subscriptions WHERE telegram_id=987654321").fetchone()==("fixture@invalid",)
        print("EXACT V29 REHEARSAL OK:",TARGET,"source files",len(files),"bundle bytes",len(bundle),"payment/key preservation; rollback; no real service or network calls")

if __name__=="__main__":
    main()
