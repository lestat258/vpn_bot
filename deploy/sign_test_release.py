"""Protected TEST signing job. Never import or execute candidate source."""
import json
import os
import subprocess
import tempfile
from pathlib import Path
from release_build import build
from release_bundle import pack
from release_manifest import SHA40, require, source_path, verify_signature

ROOT=Path(__file__).resolve().parents[1]
PUBLIC=b"""-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAYd59o2avWdMYIcrEz5x2cxGaXWkOvFykSn97lxLCYas=
-----END PUBLIC KEY-----
"""
def git(*args, data=None, env=None):
    return subprocess.run(["git","-C",str(ROOT),*args],input=data,
                          stdout=subprocess.PIPE,check=True,env=env,timeout=180).stdout

def revision(value):
    require(isinstance(value,str) and SHA40.fullmatch(value),"Invalid revision")
    return value

def tree_file(ref, path, dest, required=True):
    line=git("ls-tree",ref,"--",path).decode().strip()
    if not line and not required:
        return
    require(line and "\t" in line,"Missing source")
    meta,name=line.split("\t",1)
    mode,kind,oid=meta.split()
    require(name==path and mode in ("100644","100755") and kind=="blob","Nonregular source")
    require(int(git("cat-file","-s",oid))<=4*1024*1024,"Oversized source")
    out=dest/path
    out.parent.mkdir(parents=True,exist_ok=True)
    out.write_bytes(git("cat-file","blob",oid))

def main():
    require(os.environ.get("GITHUB_REF")=="refs/heads/automation/release-signing","Wrong signing branch")
    request=json.loads((ROOT/"deploy/release-request-test.json").read_text())
    require(set(request)=={"base","target"},"Invalid request")
    base,target=map(revision,(request["base"],request["target"]))
    require(base!=target,"Unchanged target")
    git("fetch","--no-tags","origin",base,target,
        "refs/heads/releases/test:refs/signing/source",
        "refs/heads/packages/test:refs/signing/package")
    previous=revision(git("rev-parse","refs/signing/source").decode().strip())
    parent=revision(git("rev-parse","refs/signing/package").decode().strip())
    git("merge-base","--is-ancestor",previous,base)
    git("merge-base","--is-ancestor",base,target)
    files=[]
    entries=git("diff","--name-status","--no-renames","-z",base,target).split(b"\0")
    require(entries[-1]==b"" and (len(entries)-1)%2==0,"Invalid diff")
    for i in range(0,len(entries)-1,2):
        change,path=entries[i].decode("ascii"),entries[i+1].decode("ascii")
        if "/" not in path and path.startswith("test_") and path.endswith(".py"):
            continue
        require(change in ("A","M"),"Unsupported change: "+path)
        source_path(path)
        files.append(path)
    require(0<len(files)<=128,"No eligible source changes")
    with tempfile.TemporaryDirectory(prefix="vpn4us-sign-") as tmp:
        tmp=Path(tmp)
        old,new=tmp/"base",tmp/"target"
        old.mkdir();new.mkdir()
        for path in files:
            tree_file(base,path,old,False)
            tree_file(target,path,new)
            if path.endswith(".py"):
                compile((new/path).read_bytes(),path,"exec")
        secret=os.environ.pop("RELEASE_SIGNING_KEY","")
        require(secret.startswith("-----BEGIN PRIVATE KEY-----"),"Missing signing secret")
        key=tmp/"private.pem"
        key.write_text(secret.rstrip()+"\n")
        key.chmod(0o600)
        del secret
        try:
            package=build(old,new,tmp/"package",channel="test",base=base,target=target,
                          files=files,private_key=key)
        finally:
            key.unlink(missing_ok=True)
        pub=tmp/"public.pem";pub.write_bytes(PUBLIC)
        verify_signature(package,pub)
        blob=revision(git("hash-object","-w","--stdin",data=pack(package)).decode().strip())
        tree=revision(git("mktree",data=f"100644 blob {blob}\trelease-bundle.json\n".encode()).decode().strip())
        commit=revision(git("-c","user.name=VPN4US Release Signing","-c","user.email=41898282+github-actions[bot]@users.noreply.github.com",
                            "commit-tree",tree,"-p",parent,"-m","Signed TEST package "+target).decode().strip())
        # Both remote refs advance together; explicit leases forbid racing releases.
        git("push","--atomic",
            "--force-with-lease=refs/heads/packages/test:"+parent,
            "--force-with-lease=refs/heads/releases/test:"+previous,
            "origin",commit+":refs/heads/packages/test",target+":refs/heads/releases/test")
    print("Published signed TEST release:",target)

if __name__=="__main__":
    os.umask(0o077)
    main()
