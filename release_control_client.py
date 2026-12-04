"""Unprivileged Telegram client for the independent updater."""
import asyncio
import json
import re

SOCKET = "/run/vpn4us-updater/control.sock"
SHA = re.compile(r"[0-9a-f]{40}")
LIMIT = 1024
RESULTS = {"accepted", "succeeded", "failed", "recovery_required"}


def revision(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("Invalid revision")
    return value


def request(action, target=None):
    if action in ("status","refresh") and target is None:
        return action.upper().encode()+b"\n"
    if action not in ("install", "rollback"):
        raise ValueError("Invalid action")
    return (action.upper() + " " + revision(target) + "\n").encode()


def result(data):
    if not isinstance(data, dict):
        raise ValueError("Invalid result")
    state = data.get("state")
    if set(data) == {"state"} and state in ("busy", "rejected"):
        return data
    if set(data) != {"action", "revision", "state"} or data.get("action") not in ("install", "rollback") or state not in RESULTS:
        raise ValueError("Invalid result")
    revision(data["revision"])
    return data


def validate(data, action, target):
    if not isinstance(data, dict):
        raise ValueError("Invalid response")
    if data.get("state") in ("busy", "rejected"):
        return result(data)
    if action == "refresh":
        if data != {"state":"refresh_requested"}:
            raise ValueError("Invalid refresh acknowledgment")
        return data
    if action != "status":
        checked = result(data)
        if checked != {"action":action,"revision":target,"state":"accepted"}:
            raise ValueError("Unexpected acknowledgment")
        return checked
    if set(data) != {"state","installed","candidate","installable","rollbackable","recovery_required","last"} or data["state"] != "ready":
        raise ValueError("Invalid status")
    revision(data["installed"])
    if data["candidate"] is not None:
        revision(data["candidate"])
    for key in ("installable","rollbackable","recovery_required"):
        if type(data[key]) is not bool:
            raise ValueError("Invalid status flag")
    if data["installable"] and (data["candidate"] is None or data["candidate"] == data["installed"]):
        raise ValueError("Invalid install status")
    if data["recovery_required"] and (data["installable"] or data["rollbackable"]):
        raise ValueError("Invalid recovery status")
    if data["last"] is not None:
        if set(data["last"]) != {"action","revision","state"}:
            raise ValueError("Invalid last result")
        result(data["last"])
    return data


async def query(action="status", target=None, *, socket_path=SOCKET):
    raw = request(action,target)
    async def exchange():
        reader, writer = await asyncio.open_unix_connection(socket_path,limit=LIMIT)
        try:
            writer.write(raw)
            await writer.drain()
            line = await reader.readline()
            if not line.endswith(b"\n") or len(line)>LIMIT:
                raise ValueError("Invalid response length")
            return validate(json.loads(line),action,target)
        finally:
            writer.close()
            await writer.wait_closed()
    return await asyncio.wait_for(exchange(),timeout=30)


def describe(data):
    if data["state"] == "busy":
        return "⏳ Исполнитель занят. Проверьте обновления позже."
    if data["state"] != "ready":
        return "⚠️ Запрос отклонён."
    lines = ["📦 Обновления VPN4US", "", "Установленная версия: " + data["installed"][:12]]
    if data["candidate"]:
        lines.append("Одобренная версия: " + data["candidate"][:12])
    if data["recovery_required"]:
        lines.append("⚠️ Требуется восстановление независимого установщика. Новые операции заблокированы.")
    elif data["installable"]:
        lines.append("✅ Подпись и исходники проверены. Обновление доступно.")
    elif data["candidate"] == data["installed"]:
        lines.append("✅ Установлена актуальная одобренная версия.")
    else:
        lines.append("Нет проверенного пакета для установки.")
    if data["last"]:
        last = data["last"]
        labels = {"accepted":"принята", "succeeded":"успешна", "failed":"ошибка; проверьте состояние", "recovery_required":"требуется восстановление"}
        lines.extend(["", "Последняя операция: " + ("установка" if last["action"]=="install" else "откат"),
                      "Версия: " + last["revision"][:12], "Результат: " + labels[last["state"]]])
    return "\n".join(lines)
