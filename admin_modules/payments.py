"""Authenticated journal and explicit, read-only external status check."""
from runtime_config import DB_PATH, TEMPLATE_DIR
import asyncio
import hashlib
import hmac
import secrets
import logging
import time
import json
from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from payment_admin_view import load_journal, normalize_section
from payment_admin_check import check_order, reconcile_order
from payment_mode import mode
from payment_receipt_resend import resend_order
from payment_receipt_link import link_order
from .auth import check_auth

payments_router = APIRouter(tags=["payments"])
templates = Jinja2Templates(directory=TEMPLATE_DIR)
from admin_number_format import register_number_filters
register_number_filters(templates.env)
DB = DB_PATH
_check_lock = asyncio.Lock()
_resend_until = 0.0
_csrf_key = secrets.token_bytes(32)
# Avoid logging receipt URLs containing taxpayer identifiers in this process.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def csrf_token(request):
    session = request.cookies.get("session_id", "")
    return hmac.new(_csrf_key, session.encode(), hashlib.sha256).hexdigest()


async def render_journal(request, selected="all", page="1", result=None, *, month="", query="", period="", start="", end="", section="payments"):
    section=normalize_section(section)
    # Default only the interactive journal. Explicit filters and legacy
    # month links retain their meaning; full Excel export stays unfiltered.
    period = period or ("archive" if month else "month")
    try:
        context = await asyncio.to_thread(load_journal, DB, selected, page, month=month, query=query,period=period,start=start,end=end,section=section)
    except ValueError as exc:
        raise HTTPException(status_code=400,detail=str(exc)) from None
    try:
        payment_mode = mode()
    except ValueError:
        payment_mode = None
    response = templates.TemplateResponse("payments.html", {
        "request":request, **context, "csrf":csrf_token(request), "check_result":result,
        "payment_mode": payment_mode,
    })
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@payments_router.get("/payments", response_class=HTMLResponse)
@payments_router.get("/unpaid-invoices", response_class=HTMLResponse)
@payments_router.get("/refunds", response_class=HTMLResponse)
@payments_router.get("/payments/activations", response_class=HTMLResponse)
async def payments_page(request: Request):
    if not check_auth(request):
        return RedirectResponse("/")
    section={"/unpaid-invoices":"unpaid","/refunds":"refunds","/payments/activations":"free"}.get(request.url.path,"payments")
    return await render_journal(request, request.query_params.get("filter","all"),
                                request.query_params.get("page","1"),
                                month=request.query_params.get("month",""),
                                query=request.query_params.get("q",""),period=request.query_params.get("period",""),
                                start=request.query_params.get("start",""),end=request.query_params.get("end",""),section=section)


@payments_router.get("/payments/{order_id}/check", include_in_schema=False)
@payments_router.get("/payments/{order_id}/resend", include_in_schema=False)
@payments_router.get("/payments/{order_id}/reconcile", include_in_schema=False)
@payments_router.get("/payments/{order_id}/link-receipt", include_in_schema=False)
async def payment_action_bookmark(request: Request, order_id: int):
    # A bookmark or refresh must never execute a check or resend.
    response = RedirectResponse("/payments" if check_auth(request) else "/", status_code=303)
    response.headers["Cache-Control"] = "no-store"
    return response


@payments_router.post("/payments/{order_id}/check", response_class=HTMLResponse)
async def check_payment(request: Request, order_id: int):
    if not check_auth(request):
        return RedirectResponse("/", status_code=303)
    form = await request.form()
    submitted = form.get("csrf", "")
    if not isinstance(submitted,str) or not hmac.compare_digest(submitted.encode(),csrf_token(request).encode()):
        raise HTTPException(status_code=403, detail="Invalid session confirmation")
    if _check_lock.locked():
        raise HTTPException(status_code=429, detail="Another check is running")
    async with _check_lock:
        result = await check_order(DB,order_id)
    return await render_journal(request, form.get("filter","all"), form.get("page","1"), result,
                                month=form.get("month",""), query=form.get("q",""),period=form.get("period",""),start=form.get("start",""),end=form.get("end",""),section=normalize_section(form.get("section")))


@payments_router.post("/payments/{order_id}/resend", response_class=HTMLResponse)
async def resend_payment(request: Request, order_id: int):
    global _resend_until
    if not check_auth(request):
        return RedirectResponse("/", status_code=303)
    form = await request.form()
    submitted = form.get("csrf", "")
    if not isinstance(submitted,str) or not hmac.compare_digest(submitted.encode(),csrf_token(request).encode()):
        raise HTTPException(status_code=403, detail="Invalid session confirmation")
    if form.get("confirm") != "yes":
        raise HTTPException(status_code=400, detail="Explicit confirmation required")
    if _check_lock.locked() or time.monotonic() < _resend_until:
        raise HTTPException(status_code=429, detail="Повторная отправка временно ограничена")
    async with _check_lock:
        _resend_until = time.monotonic() + 60
        try:
            result = await resend_order(DB, order_id)
        finally:
            _resend_until = time.monotonic() + 60
    return await render_journal(request, form.get("filter","all"), form.get("page","1"), result,
                                month=form.get("month",""), query=form.get("q",""),period=form.get("period",""),start=form.get("start",""),end=form.get("end",""),section=normalize_section(form.get("section")))


def _reconciliation_signature(request,payload):
    session=request.cookies.get("session_id","")
    return hmac.new(_csrf_key,("renewal:"+session+":"+payload).encode(),hashlib.sha256).hexdigest()


@payments_router.post("/payments/{order_id}/reconcile", response_class=HTMLResponse)
async def reconcile_payment(request: Request, order_id: int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    submitted=form.get("csrf","")
    if not isinstance(submitted,str) or not hmac.compare_digest(submitted.encode(),csrf_token(request).encode()):
        raise HTTPException(status_code=403,detail="Invalid session confirmation")
    expected=None
    if form.get("confirm")=="yes":
        payload=form.get("preview","")
        signature=form.get("signature","")
        if (not isinstance(payload,str) or len(payload)>4096 or
            not isinstance(signature,str) or not hmac.compare_digest(signature.encode(),_reconciliation_signature(request,payload).encode())):
            raise HTTPException(status_code=403,detail="Invalid reconciliation confirmation")
        try:
            token=json.loads(payload)
            expected=token["receipt"]
            if token["expires"]<time.time() or expected["order_id"]!=order_id:
                raise ValueError("Expired confirmation")
        except (ValueError,TypeError,KeyError):
            raise HTTPException(status_code=400,detail="Повторите сверку заказа") from None
    elif form.get("confirm") not in (None,""):
        raise HTTPException(status_code=400,detail="Explicit confirmation required")
    if _check_lock.locked():
        raise HTTPException(status_code=429,detail="Another check is running")
    async with _check_lock:
        result={"kind":"reconcile","order_id":order_id,"ok":False,"lines":[]}
        try:
            receipt=await reconcile_order(DB,order_id,expected_preview=expected)
            result["lines"]=[
                {"label":"Ключ","value":str(receipt["subscription_id"])},
                {"label":"Подтверждённый срок","value":receipt["target_end"]},
                {"label":"Действие","value":"Только завершение заказа в базе; без записи в панель и без нового чека."}]
            result["ok"]=True
            if expected is None:
                payload=json.dumps({"receipt":receipt,"expires":int(time.time())+300},sort_keys=True,separators=(",",":"))
                result.update(summary="Продление подтверждено. Проверьте данные и завершите заказ.",
                              preview=payload,signature=_reconciliation_signature(request,payload))
            else:
                result.update(summary="Заказ завершён. Повторного продления и нового чека не было.",applied=True)
        except Exception as exc:
            logging.getLogger(__name__).warning("Renewal reconciliation refused order=%s error=%s",order_id,type(exc).__name__)
            result["summary"]="Завершение не подтверждено. Заказ требует ручной проверки."
    return await render_journal(request,form.get("filter","all"),form.get("page","1"),result,
        month=form.get("month",""),query=form.get("q",""),period=form.get("period",""),
        start=form.get("start",""),end=form.get("end",""),section=normalize_section(form.get("section")))

@payments_router.post("/payments/{order_id}/link-receipt", response_class=HTMLResponse)
async def link_payment_receipt(request: Request, order_id: int):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    submitted=form.get("csrf","")
    if not isinstance(submitted,str) or not hmac.compare_digest(submitted.encode(),csrf_token(request).encode()):
        raise HTTPException(status_code=403,detail="Invalid session confirmation")
    if form.get("confirm")!="yes":
        raise HTTPException(status_code=400,detail="Explicit confirmation required")
    if _check_lock.locked():
        raise HTTPException(status_code=429,detail="Another check is running")
    async with _check_lock:
        result=await link_order(DB,order_id,form.get("receipt_id"),form.get("description"))
    return await render_journal(request,form.get("filter","all"),form.get("page","1"),result,
        month=form.get("month",""),query=form.get("q",""),period=form.get("period",""),
        start=form.get("start",""),end=form.get("end",""),section=normalize_section(form.get("section")))


@payments_router.get("/payment-reconciliation",response_class=HTMLResponse)
async def payment_reconciliation(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    return templates.TemplateResponse("payment_reconciliation.html",{
        "request":request,"csrf":csrf_token(request),"batch":None},headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})


@payments_router.post("/payment-reconciliation",response_class=HTMLResponse)
async def payment_reconciliation_submit(request: Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    form=await request.form()
    submitted=form.get("csrf","")
    if not isinstance(submitted,str) or not hmac.compare_digest(submitted.encode(),csrf_token(request).encode()):
        raise HTTPException(403,detail="Invalid session confirmation")
    raw=form.get("after","0")
    if not isinstance(raw,str) or not raw.isascii() or not raw.isdigit() or len(raw)>19 or int(raw)>=2**63:
        raise HTTPException(400,detail="Некорректный номер заказа")
    if _check_lock.locked():
        raise HTTPException(429,detail="Другая проверка уже выполняется")
    from provider_reconciliation import reconcile_batch
    async with _check_lock:
        batch=await reconcile_batch(DB,int(raw))
    return templates.TemplateResponse("payment_reconciliation.html",{
        "request":request,"csrf":csrf_token(request),"batch":batch},headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})


@payments_router.get("/payment-reconciliation/daily",response_class=HTMLResponse)
async def daily_reconciliation(request:Request):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    from financial_daily import report
    data=await asyncio.to_thread(report,DB)
    return templates.TemplateResponse("financial_daily.html",{"request":request,"audit":data},
        headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})
