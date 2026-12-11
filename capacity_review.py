"""Read-only resource comparison; neither route selection nor capacity estimation."""
from server_telemetry import snapshot
from system_monitor import LIMITS


def review(path,*,now=None):
    rows=[]
    for panel in snapshot(path,now=now,active_only=True):
        for card in panel["cards"]:
            known=panel["fresh"] and card["state"] in ("API доступен","Нода доступна")
            values={k:card.get(k) if known else None for k in LIMITS}
            alerts=[k for k,(high,_) in LIMITS.items() if values[k] is not None and
                    (values[k]>=high if k=="disk" else values[k]>high)]
            unknown=[k for k in ("cpu","memory") if values[k] is None]
            rows.append(dict(panel=panel["name"],name=card["name"],linked=card["id"]!=0,
                fresh=bool(known),**values,alerts=alerts,unknown=unknown,
                registered=card.get("registered") if known else None,
                online=card.get("online") if known else None,
                up_mbps=card.get("up_mbps") if known else None,
                down_mbps=card.get("down_mbps") if known else None,
                status="review" if alerts else "unknown" if unknown else "observed"))
    return rows
