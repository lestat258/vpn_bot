"""Recipient-specific referral tags; only explicit, allowlisted substitutions."""
import re
from decimal import Decimal
from html import escape
from referral_invitation import share_url, invitation_text

LINK = "{referral_link}"
SHARE = "{referral_share}"
PERCENT = "{referral_percent}"
DAYS = "{referral_days}"
COUNT = "{referral_count}"
URL_TAGS = frozenset((LINK, SHARE))
STAT_TAGS = frozenset((PERCENT, DAYS, COUNT))
TAGS = URL_TAGS | STAT_TAGS
_PATTERN = re.compile(r"\{referral_[a-zA-Z0-9_]+\}")


def used_tags(*texts):
    found = {tag for text in texts for tag in _PATTERN.findall(text or "")}
    if found - TAGS:
        raise ValueError("Неизвестный тег: " + ", ".join(sorted(found - TAGS)))
    return found


def values(username, uid, stats=None, *, invitation=None):
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        raise ValueError("Не удалось определить имя бота")
    if type(uid) is not int or not 0 < uid < 2**63:
        raise ValueError("Некорректный получатель")
    link = f"https://t.me/{username}?start=ref_{uid}"
    share = share_url(username, uid, invitation if invitation is not None else "Попробуй VPN4US!")
    result = {LINK: link, SHARE: share}
    if stats is not None:
        day_text = format(Decimal(stats["centidays"]) / 100, ".2f").rstrip("0").rstrip(".").replace(".", ",")
        result.update({PERCENT: str(stats["current"][2]) + "%",
                       DAYS: day_text, COUNT: str(stats["invited"])})
    return result


def render(message, button, mapping):
    tags = used_tags(message, button[1] if button else "")
    if tags - mapping.keys():
        raise ValueError("Данные реферальной программы недоступны")
    message = _PATTERN.sub(lambda m: escape(mapping[m.group()], quote=True), message)
    if button and button[1] in URL_TAGS:
        button = (button[0], mapping[button[1]])
    return message, button


def example_values(*, longest=False):
    if longest:
        return values("x"*32, 2**63-1,
                      {"current": (0, "", 100), "centidays": 2**63-1, "invited": 2**63-1})
    return values("example_vpn_bot", 123456789,
                  {"current": (0, "", 10), "centidays": 350, "invited": 2})


async def recipient_content(bot, uid, message, button, path):
    import asyncio
    tags = used_tags(message, button[1] if button else "")
    if not tags:
        return message, button
    me = await bot.me()
    stats = None
    if tags & STAT_TAGS:
        from referral_accrual import snapshot
        stats = await asyncio.to_thread(snapshot, path, uid)
    invitation = await asyncio.to_thread(invitation_text, path) if SHARE in tags else None
    return render(message, button, values(me.username, uid, stats, invitation=invitation))
