"""Read-only referral analytics in a single SQLite snapshot. No award or VPN writes."""
import sqlite3
from collections import defaultdict
from contextlib import closing
from decimal import Decimal
from datetime import datetime, timezone, timedelta
from date_display import display_date
from pathlib import Path
from urllib.parse import urlencode

from admin_list_filters import normalize_month, normalize_search, normalize_page
from referral_accrual import table_exists, levels, tier, qualified, level_payers, active_tiers, valid_predicate, credited_units, setting
from referral_redemption import spent, unresolved_filter

ACTIONS={"new_key":"Новый ключ","renew":"Продление"}
STATES={"all":"Все","activity":"С начислениями за период","review":"Требуют сверки"}


def days(units):
    return Decimal(units or 0)/100


def moscow_date(value):
    try:
        stamp=datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp=stamp.replace(tzinfo=timezone.utc)
        return display_date(stamp.astimezone(timezone(timedelta(hours=3))),with_time=True)
    except (TypeError,ValueError):
        return "—"


def load_referrals(path, *, month="", query="", level="", status="all", page=1, event_page=1, owner="", page_size=25):
    month=normalize_month(month)
    query=normalize_search(query)
    status=status if status in STATES else "all"
    owner=str(owner)
    owner=owner if 1<=len(owner)<=19 and owner.isascii() and owner.isdigit() and 0<int(owner)<2**63 else ""
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        policy=levels(db)
        level=str(level) if str(level) in {"0",*(str(r[0]) for r in policy)} else ""
        people={r[0]:dict(id=r[0],username=r[1],name=r[2],blocked=bool(r[3]))
                for r in db.execute("SELECT telegram_id,username,first_name,is_blocked FROM users")}
        invited=defaultdict(list)
        for child,parent,registered in db.execute("SELECT telegram_id,referrer_id,created_at FROM users WHERE referrer_id>0 AND referrer_id<>telegram_id"):
            if parent in people:
                invited[parent].append((child,registered))
        owners=set(invited)
        awards=defaultdict(list)
        redemptions=defaultdict(list)
        months={datetime.now(timezone(timedelta(hours=3))).strftime("%Y-%m")}
        if table_exists(db,"referral_purchase_awards"):
            units=credited_units(db)
            valid=valid_predicate(db)
            for recipient,payer,action,rate,duration,amount,at,ym,confirmed in db.execute(f"""
                SELECT a.recipient_id,a.payer_id,a.action,a.rate_percent,a.duration_days,{units},a.created_at,
                       strftime('%Y-%m',a.created_at,'+3 hours'),CASE WHEN {valid} THEN 1 ELSE 0 END
                FROM referral_purchase_awards a ORDER BY a.created_at DESC,a.payment_id DESC
            """):
                owners.add(recipient)
                if ym: months.add(ym)
                awards[recipient].append(dict(owner=recipient,payer=payer,action=ACTIONS.get(action,action),
                    rate=rate,duration=duration,days=days(amount),at=at,display_at=moscow_date(at),month=ym,confirmed=bool(confirmed)))
        if table_exists(db,"referral_redemptions"):
            for recipient,sub,state,amount,at,ym in db.execute("""
                SELECT owner,subscription_id,state,centidays,updated_at,strftime('%Y-%m',updated_at,'+3 hours')
                FROM referral_redemptions WHERE 1=1
            """+unresolved_filter(db)+" ORDER BY updated_at DESC,request_id DESC"):
                owners.add(recipient)
                if ym: months.add(ym)
                redemptions[recipient].append(dict(owner=recipient,subscription=sub,state=state,days=days(amount),at=at,display_at=moscow_date(at),month=ym))
        legacy=defaultdict(set)
        if table_exists(db,"referral_legacy_qualified"):
            for recipient,payer in db.execute("""
                SELECT l.recipient_id,l.payer_id FROM referral_legacy_qualified l
                JOIN users u ON u.telegram_id=l.payer_id AND u.referrer_id=l.recipient_id
                JOIN users r ON r.telegram_id=l.recipient_id
                WHERE l.source='yadreno-cutover' AND l.historical_payment_count>0 AND l.recipient_id<>l.payer_id
            """):
                legacy[recipient].add(payer)
        def selected(event):
            return not month or event["month"]==month
        rows=[]
        for recipient in sorted(owners):
            person=people.get(recipient,dict(id=recipient,username=None,name=None,blocked=False))
            if owner and recipient!=int(owner):
                continue
            needle=query.removeprefix("@").casefold()
            if needle and not any(needle in str(person.get(k) or "").casefold() for k in ("id","username","name")):
                continue
            history=qualified(db,recipient)
            payers=level_payers(db,recipient)
            current=tier(policy,len(payers))
            if level and current[0]!=int(level):
                continue
            aa=awards[recipient]
            rr=redemptions[recipient]
            valid=[a for a in aa if a["confirmed"]]
            earn=sum((a["days"] for a in valid),Decimal(0))
            applied=sum((r["days"] for r in rr if r["state"]=="done"),Decimal(0))
            pending=sum((r["days"] for r in rr if r["state"] in ("reserved","needs_review")),Decimal(0))
            period_earn=sum((a["days"] for a in valid if selected(a)),Decimal(0))
            period_apply=sum((r["days"] for r in rr if r["state"]=="done" and selected(r)),Decimal(0))
            invalid=sum(not a["confirmed"] for a in aa if selected(a))
            review=sum(r["state"]=="needs_review" for r in rr)
            if status=="activity" and not any(selected(a) for a in valid):
                continue
            if status=="review" and not (invalid or review):
                continue
            children=[]
            for child,registered in sorted(invited[recipient]):
                c=people.get(child,dict(id=child,username=None,name=None))
                children.append(dict(c,registered=registered,paid=child in payers,historical=child in history,legacy=child in legacy[recipient]))
            rows.append(dict(person,invited=len(children),paid=len(payers),historical=len(history),legacy=len(legacy[recipient]),
                level=current[1],rate=current[2],next_level=next((x for x in policy if x[0]>len(payers)),None),
                earned=earn,applied=applied,pending=pending,available=earn-days(spent(db,recipient)),
                period_earned=period_earn,period_applied=period_apply,invalid=invalid,review=review,children=children))
        rows.sort(key=lambda r:(-r["paid"],-r["invited"],r["id"]))
        totals={k:sum(r[k] for r in rows) for k in ("invited","paid","historical","legacy","earned","applied","pending","available","period_earned","period_applied","invalid","review")}
        totals["owners"]=len(rows)
        events=[dict(a,kind="award") for r in rows for a in awards[r["id"]] if selected(a)]
        events.extend(dict(a,kind="redemption") for r in rows for a in redemptions[r["id"]] if selected(a))
        events.sort(key=lambda a:a["at"] or "",reverse=True)
        for a in events:
            a["recipient"]=people.get(a["owner"],{})
            if a["kind"]=="award":
                a["friend"]=people.get(a["payer"],{})
        pages=max(1,(len(rows)+page_size-1)//page_size)
        page=min(pages,normalize_page(page))
        event_pages=max(1,(len(events)+49)//50)
        event_page=min(event_pages,normalize_page(event_page))
        common=dict(month=month,q=query,level=level,status=status,owner=owner)
        def url(p,e):
            return "/referrals?"+urlencode(dict(common,page=p,event_page=e))
        if month: months.add(month)
        return dict(rows=rows[(page-1)*page_size:page*page_size],totals=totals,months=sorted(months,reverse=True),
                    month=month,q=query,level=level,status=status,owner=owner,levels=policy,statuses=STATES,
                    page=page,pages=pages,event_page=event_page,event_pages=event_pages,
                    events=events[(event_page-1)*50:event_page*50],event_count=len(events),
                    previous=url(page-1,event_page),next=url(page+1,event_page),
                    events_previous=url(page,event_page-1),events_next=url(page,event_page+1),
                    active_tiers=active_tiers(db),
                    accrual_requested=setting(db,"referral_accrual_enabled")=="true",
                    redemption_requested=setting(db,"referral_redeem_enabled")=="true")
