"""Hourly release discovery and advisory notices; never installs anything."""
import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import release_check
import release_control_client as control
from release_history import load as load_history
from update_notice_ui import update_keyboard

LOG=logging.getLogger(__name__)


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS watch_state(
        channel TEXT PRIMARY KEY, candidate TEXT, checked_at TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS watch_notices(
        channel TEXT NOT NULL, revision TEXT NOT NULL, kind TEXT NOT NULL,
        state TEXT NOT NULL, attempted_at TEXT NOT NULL,
        PRIMARY KEY(channel,revision,kind))""")


def plan(discovery, status, previous, installed_before):
    """Baseline the existing remote ref; distinguish discovery from admission."""
    channel=discovery["channel"]
    remote=discovery["candidate"]
    if status.get("state")!="ready" or status["recovery_required"]:
        return []
    # The independent worker is authoritative about the installed revision.
    if discovery["installed"]!=status["installed"]:
        return []
    installed=status["installed"]
    approved=status["candidate"] if status["installable"] else None
    notices=[]
    if approved and approved!=installed and approved not in installed_before:
        notices.append((approved,"ready",
            f"📦 Доступно обновление VPN4US · {channel.upper()}\n\n"
            f"Установленная версия: {installed[:12]}\n"
            f"Новая версия: {approved[:12]}\n"
            "✅ Подпись и исходники проверены.\n\n"
            "Нажмите «Обновить», чтобы подтвердить установку."))
    if (previous is not None and remote and remote!=previous[0] and remote!=installed
            and remote!=approved and remote not in installed_before):
        notices.append((remote,"discovered",
            f"📦 Новый коммит в канале VPN4US · {channel.upper()}\n\n"
            f"Версия в GitHub: {remote[:12]}\n"
            "Подписанный пакет ещё не допущен к установке. "
            "Автоматическая установка не выполнялась."))
    return notices


async def refresh_pending(discovery, status, *, installed_before=(), refresh=None):
    """Ask the existing bounded downloader to stage a missing package.

    No installation, arbitrary revision request, privilege or retry loop.
    Preserve an admitted package and never reoffer a deliberately rolled-back
    version. Acknowledgment means requested, not downloaded or verified.
    """
    release_check.validate(discovery)
    status=control.validate(status,"status",None)
    remote=discovery["candidate"]
    if (status["state"]!="ready" or status["recovery_required"] or
            discovery["installed"]!=status["installed"] or status["installable"] or
            not remote or remote==status["installed"] or remote in installed_before):
        return "not_needed"
    if refresh is None:
        async def refresh():
            return await control.query("refresh")
    try:
        outcome=control.validate(await asyncio.wait_for(refresh(),10),"refresh",None)
    except Exception as exc:
        LOG.warning("Release refresh not confirmed: %s",type(exc).__name__)
        return "unconfirmed"
    return outcome["state"]


async def cycle(journal, discovery, status, sender, *, installed_before=(), notes_loader=None):
    counts={"sent":0,"unconfirmed":0}
    release_check.validate(discovery)
    status=control.validate(status,"status",None)
    if status["state"]!="ready" or status["recovery_required"] or discovery["installed"]!=status["installed"]:
        return counts
    channel=discovery["channel"]
    now=datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(journal,timeout=10)) as db:
        with db:
            initialize(db)
            db.execute("BEGIN IMMEDIATE")
            previous=db.execute("SELECT candidate FROM watch_state WHERE channel=?",(channel,)).fetchone()
            notices=plan(discovery,status,previous,set(installed_before))
            # Claim events and checkpoint discovery together. A lost response
            # is ambiguous and never retried automatically.
            claimed=[]
            for revision,kind,message in notices:
                changed=db.execute("INSERT OR IGNORE INTO watch_notices VALUES(?,?,?,'attempted',?)",
                                   (channel,revision,kind,now)).rowcount
                if changed:
                    claimed.append((revision,kind,message))
            db.execute("""INSERT INTO watch_state VALUES(?,?,?)
                ON CONFLICT(channel) DO UPDATE SET candidate=excluded.candidate,checked_at=excluded.checked_at""",
                (channel,discovery["candidate"],now))
        for revision,kind,message in claimed:
            try:
                if kind=="ready" and notes_loader is not None:
                    from release_notes import FALLBACK
                    try:
                        details=await notes_loader(status["installed"],revision)
                    except Exception:
                        details=FALLBACK
                    message=message.replace("Нажмите «Обновить», чтобы подтвердить установку.",details+"\n\nНажмите «Обновить», чтобы подтвердить установку.")
                await asyncio.wait_for(sender(message, revision if kind=="ready" else None),timeout=30)
            except Exception:
                LOG.warning("Release watch delivery unconfirmed")
                outcome="unconfirmed"
            else:
                outcome="sent"
            with db:
                db.execute("UPDATE watch_notices SET state=? WHERE channel=? AND revision=? AND kind=?",
                           (outcome,channel,revision,kind))
            counts[outcome]+=1
    return counts


def watcher_channel(data_dir, mode, *, uid=None):
    """Bind the unprivileged watcher to exactly one deployed environment."""
    import os
    import pwd
    environments = {
        "live": ("vpn4us", Path("/var/lib/vpn4us/data"), "stable"),
        "test": ("vpn4us-test", Path("/var/lib/vpn4us-test/data"), "test"),
    }
    if mode not in environments:
        raise RuntimeError("Unsupported watcher environment")
    account, directory, channel = environments[mode]
    try:
        account_uid = pwd.getpwnam(account).pw_uid
    except KeyError as exc:
        raise RuntimeError("Watcher account unavailable") from exc
    if account_uid == 0 or (os.getuid() if uid is None else uid) != account_uid or data_dir != directory:
        raise RuntimeError("Watcher identity mismatch")
    return channel


async def main():
    import os
    from runtime_config import DATA_DIR
    from aiogram import Bot
    from database import get_setting
    from encryption import decrypt
    channel=watcher_channel(DATA_DIR, os.environ.get("VPN4US_PAYMENT_MODE"))
    discovery=await release_check.query()
    if discovery["channel"]!=channel:
        raise RuntimeError("Unexpected release channel")
    status=await control.query()
    previous={e["installed"] for e in load_history() if e["action"]=="install" and e["outcome"]=="succeeded"}
    refresh_state=await refresh_pending(discovery,status,installed_before=previous)
    print("Release staging:",refresh_state)
    admin=int(get_setting("admin_id"))
    if admin<=0:
        raise RuntimeError("Invalid administrator")
    from bot_icons import attach_icon_skin
    bot=attach_icon_skin(Bot(token=decrypt(get_setting("bot_token"))))
    try:
        async def send(message, revision):
            from html import escape
            await bot.send_message(admin,escape(message),parse_mode="HTML",reply_markup=update_keyboard(revision))
        from release_notes import describe
        counts=await cycle(DATA_DIR/"updater-watch.db",discovery,status,send,installed_before=previous,notes_loader=describe)
        print("Release watch:",counts)
        if counts["unconfirmed"]:
            raise RuntimeError("Unconfirmed release notice")
    finally:
        await bot.session.close()


if __name__=="__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
