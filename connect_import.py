"""Build the mobile import page URL without storing or querying subscription data."""
from urllib.parse import quote, urlsplit
import re

CONNECT_PAGE = "https://vpn4us.ru/connect/"

def launch_url(subscription, device):
    if device not in ("ios","android") or not isinstance(subscription,str):
        return None
    if not 1 <= len(subscription) <= 1500 or re.search(r"[\s\x00-\x1f\x7f\\#]",subscription):
        return None
    try:
        p=urlsplit(subscription)
        if p.scheme!="https" or not p.hostname or p.username is not None or p.password is not None:
            return None
        if p.port is not None and not 1 <= p.port <= 65535:
            return None
    except ValueError:
        return None
    url=CONNECT_PAGE+"#url="+quote(subscription,safe="")+"&device="+device
    return url if len(url)<=2000 else None
