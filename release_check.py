"""Read-only release discovery. No installation, shell or user-supplied refs."""
import asyncio
import json
import os
import re
import subprocess
from pathlib import Path

CHANNELS = {"test": "refs/heads/releases/test", "stable": "refs/heads/releases/stable"}
SOCKET = "/run/vpn4us-updater/check.sock"
SHA = re.compile(r"[0-9a-f]{40}")
MAX_REPLY = 1024


def revision(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("Invalid revision")
    return value


def discover(repo, installed_file, channel):
    """Run only inside the independent checker with root-controlled configuration."""
    if channel not in CHANNELS:
        raise ValueError("Invalid channel")
    installed = revision(Path(installed_file).read_text().strip())
    ref = CHANNELS[channel]
    try:
        result = subprocess.run(
            ["/usr/bin/git", "-C", str(repo), "ls-remote", "--exit-code", "origin", ref],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Release lookup timed out") from exc
    if result.returncode == 2 and not result.stdout.strip():
        return {"channel": channel, "installed": installed, "candidate": None}
    if result.returncode != 0:
        raise RuntimeError("Release lookup failed")
    fields = result.stdout.strip().split("\t")
    if len(fields) != 2 or fields[1] != ref:
        raise ValueError("Unexpected release reference")
    return {"channel": channel, "installed": installed, "candidate": revision(fields[0])}


def validate(payload):
    if not isinstance(payload, dict) or set(payload) != {"channel", "installed", "candidate"}:
        raise ValueError("Invalid response")
    if not isinstance(payload["channel"], str) or payload["channel"] not in CHANNELS:
        raise ValueError("Invalid channel")
    revision(payload["installed"])
    if payload["candidate"] is not None:
        revision(payload["candidate"])
    return payload


async def query(socket_path=None):
    """Only a fixed CHECK request may be sent from the bot."""
    if socket_path is None:
        socket_path = os.environ.get("VPN4US_RELEASE_CHECK_SOCKET", SOCKET)

    async def exchange():
        reader, writer = await asyncio.open_unix_connection(socket_path, limit=MAX_REPLY)
        try:
            writer.write(b"CHECK\n")
            await writer.drain()
            line = await reader.readline()
            if not line.endswith(b"\n") or len(line) > MAX_REPLY:
                raise ValueError("Invalid checker response")
            return validate(json.loads(line))
        finally:
            writer.close()
            await writer.wait_closed()

    return await asyncio.wait_for(exchange(), timeout=20)


def describe(payload):
    data = validate(payload)
    installed, candidate = data["installed"], data["candidate"]
    lines = ["📦 Обновления VPN4US", "", "Канал: " + data["channel"],
             "Установленная версия: " + installed[:12]]
    if candidate is None:
        lines.append("Релиз в канале ещё не опубликован.")
    elif candidate == installed:
        lines.append("Установлена опубликованная версия.")
    else:
        lines.extend(["Версия в канале: " + candidate[:12],
                      "Обнаружена другая версия. Допуск к установке пока не проверен."])
    return "\n".join(lines)
