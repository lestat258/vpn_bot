"""Portable signed release bundle. No archives, executable hooks or extra files."""
import base64
import json
from pathlib import Path

from release_manifest import (MAX_FILE, MAX_MANIFEST, digest, parse, read_regular,
                              require, unique_object)

MAX_BUNDLE=8*1024*1024


def decode(value, limit):
    require(isinstance(value,str) and len(value)<=4*((limit+2)//3),"Oversized bundle field")
    data=base64.b64decode(value,validate=True)
    require(len(data)<=limit,"Oversized decoded field")
    return data


def pack(package):
    raw=read_regular(package,"manifest.json",MAX_MANIFEST)
    manifest=parse(raw)
    sig=read_regular(package,"manifest.sig",64)
    require(len(sig)==64,"Invalid signature size")
    payload={}
    for entry in manifest["files"]:
        data=read_regular(Path(package)/"payload",entry["path"])
        require(digest(data)==entry["after"],"Payload mismatch")
        payload[entry["path"]]=base64.b64encode(data).decode("ascii")
    bundle=json.dumps({"manifest":base64.b64encode(raw).decode("ascii"),
                       "signature":base64.b64encode(sig).decode("ascii"),
                       "payload":payload},sort_keys=True,separators=(",",":")).encode()
    require(len(bundle)<=MAX_BUNDLE,"Bundle exceeds limit")
    return bundle


def unpack(bundle,directory):
    require(isinstance(bundle,bytes) and len(bundle)<=MAX_BUNDLE,"Invalid bundle size")
    data=json.loads(bundle,object_pairs_hook=unique_object)
    require(isinstance(data,dict) and set(data)=={"manifest","signature","payload"},"Invalid bundle fields")
    raw=decode(data["manifest"],MAX_MANIFEST)
    manifest=parse(raw)
    sig=decode(data["signature"],64)
    require(len(sig)==64,"Invalid signature size")
    payload=data["payload"]
    require(isinstance(payload,dict) and set(payload)=={e["path"] for e in manifest["files"]},"Payload list mismatch")
    decoded={}
    for entry in manifest["files"]:
        value=decode(payload[entry["path"]],MAX_FILE)
        require(digest(value)==entry["after"],"Payload mismatch")
        decoded[entry["path"]]=value
    directory=Path(directory)
    directory.mkdir(mode=0o700)
    (directory/"manifest.json").write_bytes(raw)
    (directory/"manifest.sig").write_bytes(sig)
    for path,value in decoded.items():
        dest=directory/"payload"/path
        dest.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        dest.write_bytes(value)
    return manifest


if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package")
    parser.add_argument("output")
    args=parser.parse_args()
    with Path(args.output).open("xb") as stream:
        stream.write(pack(args.package))
