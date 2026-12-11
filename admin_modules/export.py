"""Authenticated, read-only Excel exports; no server-side files."""
import asyncio
from datetime import datetime
from fastapi import APIRouter,Request,HTTPException
from fastapi.responses import Response,RedirectResponse
from runtime_config import DB_PATH
from .auth import check_auth,log_admin_action
from admin_excel import payment_report,user_report,full_report,analytics_report

export_router=APIRouter(tags=["exports"])
_lock=asyncio.Lock()

@export_router.get("/export/{kind}")
async def export_excel(request:Request,kind:str):
    if not check_auth(request):
        return RedirectResponse("/",status_code=303)
    if kind not in ("payments","users","all","analytics"):
        raise HTTPException(status_code=404)
    if _lock.locked():
        raise HTTPException(status_code=429,detail="Другая выгрузка уже выполняется")
    p=request.query_params
    async with _lock:
        try:
            if kind=="payments":
                data=await asyncio.to_thread(payment_report,DB_PATH,section=p.get("section",""),selected=p.get("filter","all"),month=p.get("month",""),query=p.get("q",""),period=p.get("period",""),start=p.get("start",""),end=p.get("end",""))
            elif kind=="users":
                data=await asyncio.to_thread(user_report,DB_PATH,status=p.get("status","all"),month=p.get("month",""),query=p.get("q",""))
            elif kind=="analytics":
                data=await asyncio.to_thread(analytics_report,DB_PATH,p.get("period","month"))
            else:
                data=await asyncio.to_thread(full_report,DB_PATH)
        except ValueError as exc:
            raise HTTPException(status_code=400,detail=str(exc)) from None
    log_admin_action(None,"excel_export","Excel: "+kind)
    name="VPN4US-"+kind+"-"+datetime.now().strftime("%Y%m%d-%H%M")+".xlsx"
    return Response(data,media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",headers={
        "Content-Disposition":'attachment; filename="'+name+'"',"Cache-Control":"no-store","X-Content-Type-Options":"nosniff","Referrer-Policy":"no-referrer"})
