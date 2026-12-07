"""Advisory release notes from the exact published source revision.
No credentials, shell, installation, or dynamic code execution. The updater
alone decides whether a candidate is admissible.
"""
import json
import re
import unicodedata
import aiohttp

ROOT = "https://raw.githubusercontent.com/lestat258/vpn_bot/"
SHA = re.compile(r"[a-f0-9]{40}")
VERSION = re.compile(r"V[1-9][0-9]{0,5}")
MAX_BYTES = 8192
FALLBACK = "ℹ️ Описание изменений недоступно для этой версии."

def parse(raw, installed):
    if not isinstance(raw,bytes) or len(raw)>MAX_BYTES:
        raise ValueError("Invalid notes size")
    data=json.loads(raw)
    if not isinstance(data,dict) or set(data)!={"base","version","changes"}:
        raise ValueError("Invalid notes fields")
    if not isinstance(data["base"],str) or not SHA.fullmatch(data["base"]) or data["base"]!=installed:
        raise ValueError("Wrong notes base")
    if not isinstance(data["version"],str) or not VERSION.fullmatch(data["version"]):
        raise ValueError("Invalid version")
    changes=data["changes"]
    if not isinstance(changes,list) or not 1<=len(changes)<=12:
        raise ValueError("Invalid change count")
    for item in changes:
        if (not isinstance(item,str) or not 1<=len(item)<=180 or item!=item.strip()
                or any(unicodedata.category(c).startswith("C") or c in "<>" or c in "\u2028\u2029" for c in item)):
            raise ValueError("Invalid change description")
    return data


def validate(raw, installed):
    data=parse(raw,installed)
    return "🆕 Что нового в "+data["version"]+":\n"+"\n".join("• "+item for item in data["changes"])

async def lookup(installed,target):
    """Advisory metadata only; the updater still owns release approval."""
    if not isinstance(installed,str) or not SHA.fullmatch(installed) or not isinstance(target,str) or not SHA.fullmatch(target) or installed==target:
        return None
    try:
        timeout=aiohttp.ClientTimeout(total=6)
        async with aiohttp.ClientSession(timeout=timeout,trust_env=False) as session:
            async with session.get(ROOT+target+"/release_notes_data.py",allow_redirects=False) as response:
                if response.status!=200:
                    return None
                raw=bytearray()
                async for chunk in response.content.iter_chunked(1024):
                    raw.extend(chunk)
                    if len(raw)>MAX_BYTES:
                        return None
                return parse(bytes(raw),installed)
    except (aiohttp.ClientError,OSError,TimeoutError,ValueError,TypeError):
        return None


async def describe(installed,target):
    data=await lookup(installed,target)
    if data is None:
        return FALLBACK
    return "🆕 Что нового в "+data["version"]+":\n"+"\n".join("• "+item for item in data["changes"])
