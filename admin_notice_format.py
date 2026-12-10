"""Presentation-only headings for administrative Telegram notifications."""
from html import escape

ICONS={"success":"✅","warning":"⚠️","info":"ℹ️"}

def heading(title,level="info"):
    return f"<b>VPN4US Admin — {ICONS[level]} {escape(title)}</b>"
