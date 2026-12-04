"""Actual Chromium interactions, authenticated ASGI pages, disposable SQLite only."""
import sqlite3
from urllib.parse import urlsplit, parse_qs
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright, expect
from database import init_db,set_setting
from runtime_config import DB_PATH
from broadcast_queue import ensure_schema

assert init_db()
set_setting("admin_password","previous-admin-password")
assert init_db()
set_setting("first_login","false")
from admin import app
client=TestClient(app,base_url="https://localhost",follow_redirects=False)
assert client.post("/login",data={"username":"admin","password":"previous-admin-password"}).status_code==303

with sqlite3.connect(DB_PATH) as db,db:
    db.executemany("INSERT INTO users(telegram_id,username,first_name,created_at,referrer_id) VALUES(?,?,?,?,?)",[
        (835903009,"target_owner","Target customer","2026-10-01",0),
        (99999991,"target_child","Child","2026-11-01",835903009),
        *[(900000000+i,"other_"+str(i),"Other "+str(i),"2026-11-01",0) for i in range(60)]
    ])
    db.execute("INSERT INTO users(telegram_id,username,first_name,is_blocked) VALUES(12345,'blocked','Blocked',1)")
    tid=db.execute("INSERT INTO tariffs(name,price_rub,duration_days,traffic_gb,ip_limit) VALUES('Synthetic',100,30,0,3)").lastrowid
    db.execute("INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status,created_at) VALUES('gateway-abc-def',835903009,?,100,'paid','2026-11-26')",(tid,))
    db.execute("INSERT INTO payments(payment_id,telegram_id,tariff_id,amount_rub,status,created_at) VALUES('gateway-other',12345,?,100,'pending','2026-11-26')",(tid,))
    db.execute("INSERT INTO admin_logs(admin_id,action,details,created_at) VALUES(42,'fixture_action','Fixture','2026-11-01')")
    ensure_schema(db)
    bid=db.execute("INSERT INTO broadcasts(message,filter,status) VALUES('Fixture','all','sent')").lastrowid
    db.execute("INSERT INTO broadcast_queue_v23(broadcast_id,due_at,audience_ids,message,kind,created_at,completed_at) VALUES(?,1796000000,'[]','Fixture','all',1796000000,1796000001)",(bid,))
    db.execute("INSERT INTO broadcast_recipients_v23(broadcast_id,telegram_id,state,updated_at) VALUES(?,835903009,'sent',1796000000),(?,12345,'failed',1796000000)",(bid,bid))
    db.execute("PRAGMA integrity_check").fetchall()

requests=[]
def handle(route):
    req=route.request
    url=urlsplit(req.url)
    if url.netloc!="localhost" or url.scheme!="https":
        route.abort()
        return
    if req.method!="GET":
        raise AssertionError("Unexpected browser mutation")
    path=url.path+("?"+url.query if url.query else "")
    if path.startswith("/static/") or path=="/favicon.ico":
        route.fulfill(status=404,body="")
        return
    requests.append(path)
    response=client.get(path)
    route.fulfill(status=response.status_code,headers={k:v for k,v in response.headers.items() if k.lower() not in ("content-length","content-encoding","transfer-encoding")},body=response.content)

def check_url(page,key,value):
    page.wait_for_function("(x)=>new URL(location.href).searchParams.get(x[0])===x[1]",arg=[key,value])

with sync_playwright() as pw:
    browser=pw.chromium.launch(headless=True)
    page=browser.new_page(viewport={"width":390,"height":844},is_mobile=True,has_touch=True)
    page.route("**/*",handle)
    page.set_default_timeout(12000)
    def open_path(path):
        result=page.goto("https://localhost"+path,wait_until="domcontentloaded")
        assert result.status==200,(path,result.status)
        expect(page.locator("form[data-auto-filter]")).to_have_count(1)
        expect(page.locator("[data-filter-fallback]")).to_be_hidden()
    open_path("/users")
    results=page.locator('[data-filter-region="user-results"]')
    expect(results).not_to_contain_text("835903009")
    search=page.locator("[data-filter-search]")
    search.fill("3009")
    expect(results).to_contain_text("835903009")
    expect(results).not_to_contain_text("Other 59")
    expect(search).to_be_focused()
    check_url(page,"q","3009")
    assert parse_qs(urlsplit(page.locator('[data-filter-region="user-export"]').get_attribute("href")).query)["q"]==["3009"]
    page.locator('select[name="status"]').select_option("blocked")
    check_url(page,"status","blocked")
    expect(results).not_to_contain_text("835903009")
    page.locator('select[name="status"]').select_option("all")
    check_url(page,"status","all")
    expect(results).to_contain_text("835903009")
    page.locator('[data-filter-search]').fill("")
    expect(results).not_to_contain_text("835903009")
    check_url(page,"q","")
    print("USERS: immediate selects, partial ID across pagination, live search keeps focus, filtered export")

    open_path("/payments?period=all")
    result=page.locator('[data-filter-region="payment-results"]')
    page.locator("[data-filter-search]").fill("3009")
    expect(result).to_contain_text("Target customer")
    expect(result).not_to_contain_text("Blocked")
    check_url(page,"q","3009")
    page.locator("[data-filter-search]").fill("abc-def")
    expect(result).to_contain_text("Target customer")
    check_url(page,"q","abc-def")
    page.locator('select[name="filter"]').select_option("pending")
    check_url(page,"filter","pending")
    expect(result).not_to_contain_text("Target customer")
    page.locator('select[name="filter"]').select_option("all")
    check_url(page,"filter","all")
    page.locator('select[name="period"]').select_option("custom")
    expect(page.locator("#date-start")).to_be_visible()
    assert parse_qs(urlsplit(page.url).query)["period"]==["all"]
    page.locator("#date-start").fill("2026-11-01")
    assert parse_qs(urlsplit(page.url).query)["period"]==["all"]
    page.locator("#date-end").fill("2026-11-30")
    check_url(page,"period","custom")
    expect(result).to_contain_text("Target customer")
    print("PAYMENTS: partial provider/buyer IDs, automatic status and valid custom date pair")

    open_path("/referrals")
    page.locator("[data-filter-search]").fill("3009")
    expect(page.locator('[data-filter-region="referral-results"]')).to_contain_text("835903009")
    check_url(page,"q","3009")
    page.locator('select[name="status"]').select_option("review")
    check_url(page,"status","review")
    expect(page.locator('[data-filter-region="referral-results"]')).not_to_contain_text("835903009")
    print("REFERRALS: literal partial ID and immediate combined filters")

    open_path("/admin-logs")
    page.locator('select[name="action"]').select_option("fixture_action")
    check_url(page,"action","fixture_action")
    expect(page.locator(".audit-row")).to_have_count(1)
    page.locator('input[name="start"]').fill("2026-11-02")
    check_url(page,"start","2026-11-02")
    expect(page.locator(".audit-row")).to_have_count(0)
    print("AUDIT: action and date change auto-apply")

    open_path("/analytics")
    page.locator('select[name="period"]').select_option("7")
    check_url(page,"period","7")
    print("ANALYTICS: period auto-applies")

    open_path(f"/broadcast/{bid}/delivery")
    page.locator('select[name="state"]').select_option("sent")
    check_url(page,"state","sent")
    expect(page.locator("tbody")).to_contain_text("835903009")
    expect(page.locator("tbody")).not_to_contain_text("12345")
    print("DELIVERY: recipient state auto-applies")

    # A POST form with a select is not enrolled and must not auto-submit.
    response=page.goto("https://localhost/broadcast",wait_until="domcontentloaded")
    assert response.status==200
    before=page.url
    page.locator("#broadcast-filter").select_option("individual")
    assert page.url==before
    expect(page.locator("#broadcast-id-field")).to_be_visible()
    print("MUTATION SAFETY: broadcast audience selector did not send or submit the POST form")
    # The shared mobile menu must not reserve a footer row.
    open_path("/users")
    menu=page.locator("#menuToggle")
    sidebar=page.locator("#sidebar")
    initial=menu.bounding_box()
    assert initial["x"]>=8 and initial["x"]<30,initial
    assert 0<=844-initial["y"]-initial["height"]<=20,initial
    content=page.locator(".main-content").bounding_box()
    assert abs(content["height"]-844)<=2,content
    assert page.evaluate("document.elementFromPoint(350,820).closest('#mobileMenuBar')===null")
    # Real touch input, rather than a synthetic dispatch of JS mouse events.
    session=page.context.new_cdp_session(page)
    x=initial["x"]+initial["width"]/2
    y=initial["y"]+initial["height"]/2
    def touch(kind,yy=None):
        session.send("Input.dispatchTouchEvent",{"type":kind,"touchPoints":[] if yy is None else [{"x":x,"y":yy,"id":1}]})
    touch("touchStart",y)
    for yy in (y-30,y-120,y-260,300):
        touch("touchMove",yy)
    touch("touchEnd")
    moved=menu.bounding_box()
    assert moved["y"]<initial["y"]-300 and abs(moved["x"]-initial["x"])<1,(initial,moved)
    expect(menu).to_have_attribute("aria-expanded","false")
    # Reload/navigate: position persists only inside this browser tab.
    open_path("/payments?period=all")
    assert abs(menu.bounding_box()["y"]-moved["y"])<2
    menu.tap()
    expect(menu).to_have_attribute("aria-expanded","true")
    expect(sidebar).to_have_class("sidebar open")
    close=menu.bounding_box()
    assert close["x"]>=sidebar.bounding_box()["width"] and close["x"]+close["width"]<=390
    menu.tap()
    expect(menu).to_have_attribute("aria-expanded","false")
    # Keyboard accessibility and viewport resize/rotation clamp.
    menu.focus()
    menu.press("Home")
    assert menu.bounding_box()["y"]<=16
    menu.press("End")
    assert 0<=844-menu.bounding_box()["y"]-menu.bounding_box()["height"]<=20
    page.set_viewport_size({"width":390,"height":420})
    page.wait_for_function("document.querySelector('#menuToggle').getBoundingClientRect().bottom<=innerHeight")
    assert menu.bounding_box()["y"]+menu.bounding_box()["height"]<=420
    page.set_viewport_size({"width":1100,"height":800})
    expect(menu).to_be_hidden()
    expect(sidebar).to_be_visible()
    print("MOBILE MENU: no footer, touch drag, no accidental open, position retained, tap opens/closes, viewport clamp, desktop unchanged")
    browser.close()

print("BROWSER FILTER REHEARSAL OK; 6 GET filters, 3 live partial searches; no browser POST")
