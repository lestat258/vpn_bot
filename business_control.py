"""Read-only V37 business/finance report. Local evidence, not provider reconciliation."""
from decimal import Decimal
from balance_ledger import kopecks, settled_refund
from marketing_analytics import exists


def columns(db, table):
    return {row[1] for row in db.execute("PRAGMA table_info("+table+")")}


def has(db, table, *required):
    return set(required)<=columns(db,table)


# Shared definitions for the dashboard, drill-down and Excel.  A payment's
# order date is not its settlement timestamp, and a current inactive customer
# is not a historical churn event.
PAID_ORDER = """p.status='paid' AND p.tariff_id>0 AND p.amount_rub>0
    AND COALESCE(j.refund_state,'none')='none'"""
ACTIVE_KEY = """EXISTS(SELECT 1 FROM subscriptions s WHERE s.telegram_id=u.telegram_id
    AND s.is_active=1 AND (s.end_date='' OR datetime(s.end_date)>datetime('now')))"""


def customer_rows(db, inactive_only=False):
    """Eligible, nonblocked previously paying customers; no secret fields."""
    return db.execute("""SELECT u.telegram_id,
        CASE WHEN """+ACTIVE_KEY+""" THEN 1 ELSE 0 END AS active
        FROM users u WHERE u.is_blocked=0 AND EXISTS(
          SELECT 1 FROM payments p LEFT JOIN payment_processing j USING(payment_id)
          WHERE p.telegram_id=u.telegram_id AND """+PAID_ORDER+""")"""
        +(" AND NOT "+ACTIVE_KEY if inactive_only else "")+" ORDER BY u.telegram_id")


def purchase_metrics(db,first,last):
    bounds=(first.isoformat(),last.isoformat())
    amounts=[]
    buyers={}
    invalid=0
    for owner,amount in db.execute("""SELECT p.telegram_id,p.amount_rub
        FROM payments p LEFT JOIN payment_processing j USING(payment_id)
        WHERE """+PAID_ORDER+""" AND date(p.created_at,'+3 hours') BETWEEN ? AND ?""",bounds):
        try:
            n=kopecks(amount,positive=True)
        except ValueError:
            invalid+=1
            continue
        amounts.append(n)
        buyers[owner]=buyers.get(owner,0)+1
    prior=set()
    for owner,amount in db.execute("""SELECT p.telegram_id,p.amount_rub
        FROM payments p LEFT JOIN payment_processing j USING(payment_id)
        WHERE """+PAID_ORDER+""" AND date(p.created_at,'+3 hours')<?""",(bounds[0],)):
        try:
            kopecks(amount,positive=True)
        except ValueError:
            continue
        prior.add(owner)
    repeat=sum(owner in prior or count>1 for owner,count in buyers.items())
    returned=len(prior.intersection(buyers))
    return dict(order_count=len(amounts),buyers=len(buyers),repeat_buyers=repeat,
        repeat_share=round(100*repeat/len(buyers),1) if buyers else None,
        average_rub=Decimal(sum(amounts))/Decimal(100*len(amounts)) if amounts else None,
        previous_buyers=len(prior),returning_buyers=returned,
        returning_share=round(100*returned/len(prior),1) if prior else None,
        invalid_amounts=invalid)


def balance_rows(db):
    """Single local journal pass; report anomalies, never repair balances."""
    history=has(db,"balance_operations","telegram_id","before_kopecks","after_kopecks","delta_kopecks")
    states={}
    if history:
        for owner,before,delta,after in db.execute("""SELECT telegram_id,before_kopecks,delta_kopecks,after_kopecks
            FROM balance_operations ORDER BY rowid"""):
            previous,bad=states.get(owner,(None,False))
            valid=all(type(n) is int for n in (before,delta,after))
            bad=bad or not valid or (valid and (min(before,after)<0 or after!=before+delta
                or (previous is not None and before!=previous)))
            states[owner]=(after if valid else None,bad)
    for owner,amount in db.execute("SELECT telegram_id,balance FROM users ORDER BY telegram_id"):
        previous,bad=states.get(owner,(None,False))
        try:
            current=kopecks(amount)
        except ValueError:
            yield owner,None,previous,"invalid_balances"
            continue
        if bad or (previous is not None and previous!=current):
            state="balance_mismatch"
        elif owner not in states and current:
            state="balance_without_history"
        else:
            state="ok" if history else "unknown"
        yield owner,current,previous,state


def sales(db, first, last):
    bounds=(first.isoformat(),last.isoformat())
    base="""p.status='paid' AND p.tariff_id>0 AND p.amount_rub>0
        AND COALESCE(j.refund_state,'none')='none'
        AND date(p.created_at,'+3 hours') BETWEEN ? AND ?"""
    result={"new_keys":0,"renewals":0,"unknown":0,"balance_renewals":None,
            "direct_rub":Decimal(0),"deposit_rub":None,"historical_rub":Decimal(0),"invalid_amounts":0,
            "paid_users":None,"without_active_key":None}
    join=has(db,"purchase_admin_outbox","payment_id","owner","tariff_id","amount_kopecks","action","subscription_id")
    verified=has(db,"payment_processing","payment_state","vpn_state","is_legacy","subscription_id")
    sql="""SELECT p.amount_rub, """+(
        """CASE WHEN j.payment_state='verified' AND j.vpn_state='done' AND j.is_legacy=0
        AND o.owner=p.telegram_id AND o.tariff_id=p.tariff_id
        AND o.subscription_id=j.subscription_id AND o.amount_kopecks=round(p.amount_rub*100)
        AND o.action IN ('new_key','renew') THEN o.action ELSE NULL END""" if join and verified else "NULL")+"""
        FROM payments p LEFT JOIN payment_processing j USING(payment_id) """+(
        "LEFT JOIN purchase_admin_outbox o USING(payment_id) " if join and verified else "")+"WHERE "+base
    for amount,action in db.execute(sql,bounds):
        try:
            amount=Decimal(kopecks(amount))/100
        except ValueError:
            result["invalid_amounts"]+=1
            continue
        if action=="new_key":
            result["new_keys"]+=1
            result["direct_rub"]+=amount
        elif action=="renew":
            result["renewals"]+=1
            result["direct_rub"]+=amount
        else:
            result["unknown"]+=1
            result["historical_rub"]+=amount
    if has(db,"balance_deposit_orders","payment_id","telegram_id","amount_kopecks") and verified:
        total=0
        for amount,recorded in db.execute("""SELECT p.amount_rub,d.amount_kopecks FROM payments p
            JOIN balance_deposit_orders d USING(payment_id) JOIN payment_processing j USING(payment_id)
            WHERE p.tariff_id=0 AND p.status='paid' AND p.telegram_id=d.telegram_id
            AND j.payment_state='verified' AND j.vpn_state='done' AND j.is_legacy=0
            AND j.refund_state='none' AND date(p.created_at,'+3 hours') BETWEEN ? AND ?""",bounds):
            try:
                if kopecks(amount)==recorded:
                    total+=recorded
                else:
                    result["invalid_amounts"]+=1
            except ValueError:
                result["invalid_amounts"]+=1
        result["deposit_rub"]=Decimal(total)/100
    if has(db,"auto_renewal_operations","operation_id","telegram_id","amount_kopecks","state","created_at") and has(db,"balance_operations","operation_id","kind","telegram_id","delta_kopecks"):
        result["balance_renewals"]=db.execute("""SELECT COUNT(*) FROM auto_renewal_operations a
            JOIN balance_operations b USING(operation_id)
            WHERE a.state='done' AND b.kind='auto_renew_reserve' AND b.telegram_id=a.telegram_id
            AND b.delta_kopecks=-a.amount_kopecks AND date(a.created_at,'+3 hours') BETWEEN ? AND ?""",bounds).fetchone()[0]
    if has(db,"subscriptions","telegram_id","is_active","end_date") and has(db,"users","telegram_id","is_blocked"):
        customers=list(customer_rows(db))
        result["paid_users"]=len(customers)
        result["without_active_key"]=sum(not active for _,active in customers)
    return result


def control(db):
    result={"balance_rub":None,"balance_mismatch":None,"balance_without_history":None,
            "invalid_balances":None,"vpn_review":None,"tax_review":None,"refund_review":None,
            "deposit_refund_review":None,"referral_review":0}
    if has(db,"payment_processing","vpn_state","tax_state","refund_state","is_legacy"):
        result["vpn_review"],result["tax_review"],result["refund_review"]=db.execute("""SELECT
            COUNT(CASE WHEN vpn_state='needs_review' THEN 1 END),
            COUNT(CASE WHEN tax_state='needs_review' THEN 1 END),
            COUNT(CASE WHEN refund_state IN ('partial_review','full_review') THEN 1 END)
            FROM payment_processing WHERE is_legacy=0""").fetchone()
    if has(db,"users","telegram_id","balance"):
        total=invalid=mismatches=unknown=0
        history=has(db,"balance_operations","telegram_id","before_kopecks","after_kopecks","delta_kopecks")
        for _,current,_,state in balance_rows(db):
            if current is None:
                invalid+=1
                continue
            total+=current
            mismatches+=state=="balance_mismatch"
            unknown+=state=="balance_without_history"
        result.update(balance_rub=Decimal(total)/100 if not invalid else None,
                      invalid_balances=invalid,balance_mismatch=mismatches if history else None,
                      balance_without_history=unknown)
    if has(db,"balance_deposit_orders","payment_id","telegram_id","refunded_kopecks"):
        reviews=0
        for pid,owner,refunded in db.execute("SELECT payment_id,telegram_id,refunded_kopecks FROM balance_deposit_orders WHERE refunded_kopecks>0"):
            try:
                if settled_refund(db,pid,owner)!=refunded:
                    reviews+=1
            except (ValueError,TypeError):
                reviews+=1
        result["deposit_refund_review"]=reviews
    if exists(db,"referral_accrual_reviews"):
        result["referral_review"]+=db.execute("SELECT COUNT(*) FROM referral_accrual_reviews").fetchone()[0]
    if exists(db,"referral_accrual_failures"):
        closed=(" WHERE NOT EXISTS(SELECT 1 FROM referral_accrual_restorations r WHERE r.event_id=f.event_id AND f.phase='accrual')"
                if exists(db,"referral_accrual_restorations") else "")
        result["referral_review"]+=db.execute("SELECT COUNT(*) FROM referral_accrual_failures f"+closed).fetchone()[0]
    return result


def period_comparison(db, first, today):
    """Compare equal consecutive completed calendar-day windows (MSK).

    Local paid subscription orders, excluding deposits and known refunds.
    The current incomplete day is deliberately excluded. No extrapolation.
    """
    from datetime import timedelta
    days=(today-first).days
    result=dict(days=max(0,days),current_first=None,current_last=None,
                previous_first=None,previous_last=None,rows=[],invalid_current=0,invalid_previous=0)
    if days<=0:
        return result
    last=today-timedelta(days=1)
    previous_first=first-timedelta(days=days)
    previous_last=first-timedelta(days=1)
    result.update(current_first=first.isoformat(),current_last=last.isoformat(),
                  previous_first=previous_first.isoformat(),previous_last=previous_last.isoformat())
    def aggregate(start,end):
        total=count=invalid=0
        buyers=set()
        for owner,amount in db.execute("""SELECT p.telegram_id,p.amount_rub
            FROM payments p LEFT JOIN payment_processing j USING(payment_id)
            WHERE """+PAID_ORDER+""" AND date(p.created_at,'+3 hours') BETWEEN ? AND ?""",
            (start.isoformat(),end.isoformat())):
            try:
                value=kopecks(amount,positive=True)
            except ValueError:
                invalid+=1
                continue
            count+=1
            total+=value
            buyers.add(owner)
        return (count,len(buyers),Decimal(total)/100,
                Decimal(total)/Decimal(100*count) if count else None),invalid
    current,bad_current=aggregate(first,last)
    previous,bad_previous=aggregate(previous_first,previous_last)
    result.update(invalid_current=bad_current,invalid_previous=bad_previous)
    for (label,money),a,b in zip(
            (("Платные заказы подписок",False),("Покупатели",False),
             ("Сумма заказов, руб.",True),("Средний чек, руб.",True)),current,previous):
        # A partial data set or zero denominator cannot support a growth rate.
        valid=not (bad_current or bad_previous) and a is not None and b is not None
        change=(round((Decimal(a)-Decimal(b))*100/Decimal(b),1) if valid and b>0 else None)
        result["rows"].append(dict(label=label,money=money,current=a,previous=b,change=change))
    return result
