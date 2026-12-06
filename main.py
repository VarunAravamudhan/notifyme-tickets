from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
from datetime import datetime, timezone, timedelta
import requests
from curl_cffi import requests as curl_requests
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from pywebpush import webpush, WebPushException

app = FastAPI()

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
CHAT_ID = (os.getenv("CHAT_ID") or "").strip()
UPSTASH_URL = (os.getenv("UPSTASH_REDIS_REST_URL") or "").strip().rstrip("/")
UPSTASH_TOKEN = (os.getenv("UPSTASH_REDIS_REST_TOKEN") or "").strip()
DEFAULT_KEYWORD = (os.getenv("TARGET_KEYWORD") or "DOOMSDAY").strip()
DEFAULT_DATE = (os.getenv("TARGET_DATE") or "2026-12-17").strip()
BG_IMAGE_URL = (os.getenv("BG_IMAGE_URL") or "/bg.jpg").strip()
ADMIN_PIN = (os.getenv("ADMIN_PIN") or "1234").strip()
VAPID_PUBLIC_KEY = (os.getenv("VAPID_PUBLIC_KEY") or "").strip()
VAPID_PRIVATE_KEY = (os.getenv("VAPID_PRIVATE_KEY") or "").strip()
VAPID_CLAIMS = {"sub": "mailto:admin@spiave.in"}
IST = timezone(timedelta(hours=5, minutes=30))
THEATRE_IDS = ["district_1020773", "district_1042635", "seats_gkcp", "seats_sbtr"]


def redis_cmd(command: list):
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return None
    res = requests.post(
        UPSTASH_URL,
        headers={
            "Authorization": f"Bearer {UPSTASH_TOKEN}",
            "Content-Type": "application/json",
        },
        json=command,
        timeout=8,
    )
    res.raise_for_status()
    return res.json().get("result")


def redis_get(key: str):
    return redis_cmd(["GET", key])


def redis_set(key: str, value: str):
    return redis_cmd(["SET", key, value])


def redis_del(key: str):
    return redis_cmd(["DEL", key])


def get_active_keyword() -> str:
    saved = redis_get("config:active_keyword")
    if saved and str(saved).strip():
        return str(saved).strip()
    return DEFAULT_KEYWORD


def get_active_date() -> str:
    saved = redis_get("config:active_date")
    if saved and str(saved).strip():
        return str(saved).strip()
    return DEFAULT_DATE


def add_subscriber(chat_id: str):
    if chat_id:
        redis_cmd(["SADD", "subscribers", str(chat_id)])


def remove_subscriber(chat_id: str):
    if chat_id:
        redis_cmd(["SREM", "subscribers", str(chat_id)])


def get_subscribers() -> list[str]:
    subs = set()
    if CHAT_ID:
        subs.add(CHAT_ID)
    members = redis_cmd(["SMEMBERS", "subscribers"]) or []
    for cid in members:
        subs.add(str(cid))
    return list(subs)


def add_web_push_sub(sub_json: str):
    if sub_json:
        redis_cmd(["SADD", "web_push_subs", sub_json])


def remove_web_push_sub(sub_json: str):
    if sub_json:
        redis_cmd(["SREM", "web_push_subs", sub_json])


def get_web_push_subs() -> list[str]:
    return redis_cmd(["SMEMBERS", "web_push_subs"]) or []


def get_alerted_count(key: str) -> int:
    val = redis_get(key)
    try:
        return int(val) if val is not None else 0
    except ValueError:
        return 1 if val else 0


def set_alerted_count(key: str, count: int):
    redis_set(key, str(count))


def send_telegram_to(chat_id: str, message: str) -> dict:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    res = requests.post(
        url,
        json={
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "Markdown",
            "disable_web_page_preview": True,
        },
        timeout=8,
    )
    return res.json()


def broadcast_telegram(message: str) -> list[dict]:
    responses = []
    for cid in get_subscribers():
        try:
            responses.append({"chat_id": cid, "response": send_telegram_to(cid, message)})
        except Exception as e:
            responses.append({"chat_id": cid, "error": str(e)})
    return responses


def broadcast_web_push(title: str, body: str, url: str) -> list[dict]:
    if not VAPID_PRIVATE_KEY or not VAPID_PUBLIC_KEY:
        return []
    results = []
    payload = json.dumps({"title": title, "body": body, "url": url})
    for raw_sub in get_web_push_subs():
        try:
            sub_info = json.loads(raw_sub)
            webpush(
                subscription_info=sub_info,
                data=payload,
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims=VAPID_CLAIMS,
                timeout=8,
            )
            results.append({"endpoint": sub_info.get("endpoint", "")[:40], "ok": True})
        except WebPushException as ex:
            if ex.response is not None and ex.response.status_code in (404, 410):
                remove_web_push_sub(raw_sub)
            results.append({"ok": False, "error": str(ex)})
        except Exception as e:
            results.append({"ok": False, "error": str(e)})
    return results


def fetch_html_smart(url: str) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-IN,en;q=0.9",
    }
    resp = requests.get(url, headers=headers, timeout=10)
    if resp.status_code == 200 and "Just a moment" not in resp.text:
        return resp.text
    cresp = curl_requests.get(url, headers=headers, impersonate="chrome131", timeout=12)
    if cresp.status_code != 200:
        raise ValueError(f"HTTP {cresp.status_code}")
    return cresp.text


def check_district_cinema(keyword: str, target_date: str, cinema_id: str, base_url: str, theatre_name: str, links: str, primary_url: str) -> dict:
    dated_url = f"{base_url}?fromdate={target_date}"
    html = fetch_html_smart(dated_url)
    match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html)
    if not match:
        raise ValueError("Could not find __NEXT_DATA__ in page")

    data = json.loads(match.group(1))
    server_state = (
        data.get("props", {})
        .get("pageProps", {})
        .get("data", {})
        .get("serverState", {})
    )
    day_state = server_state.get(f"{cinema_id}{target_date}") or {}
    movies = day_state.get("meta", {}).get("movies") or []
    sessions = day_state.get("pageData", {}).get("sessions") or []

    matched_mids = set()
    for mv in movies:
        label_blob = f"{mv.get('name', '')} {mv.get('label', '')}".lower()
        if keyword.lower() in label_blob and mv.get("id"):
            matched_mids.add(str(mv["id"]))

    matching_sessions = [
        s for s in sessions
        if str(s.get("mid", "")) in matched_mids
        or str(s.get("fid", "")) in matched_mids
        or str(s.get("mcd", "")) in matched_mids
    ]
    show_count = len(matching_sessions) if matching_sessions else (1 if matched_mids else 0)

    return {
        "id": f"district_{cinema_id}",
        "theatre": theatre_name,
        "source": "District",
        "matched": show_count > 0,
        "show_count": show_count,
        "links": links,
        "primary_url": primary_url,
    }


def check_seats_movie_cinema(keyword: str, target_date: str, venue_code: str, seats_url: str, theatre_name: str, links: str, primary_url: str) -> dict:
    dated_url = f"{seats_url}?date={target_date}"
    html = fetch_html_smart(dated_url)
    dt_obj = datetime.strptime(target_date, "%Y-%m-%d")
    date_label = f"{dt_obj.day} {dt_obj.strftime('%b')}".lower()

    faq_answer = ""
    ld_blocks = re.findall(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        re.DOTALL | re.IGNORECASE,
    )
    for raw_block in ld_blocks:
        try:
            obj = json.loads(raw_block)
        except Exception:
            continue
        items = obj if isinstance(obj, list) else [obj]
        for entry in items:
            if not isinstance(entry, dict):
                continue
            for q in entry.get("mainEntity") or []:
                if not isinstance(q, dict):
                    continue
                q_name = str(q.get("name") or "").lower()
                if "what movies are playing" in q_name and date_label in q_name:
                    faq_answer = str((q.get("acceptedAnswer") or {}).get("text") or "")
                    break
            if faq_answer:
                break
        if faq_answer:
            break

    meta_desc = ""
    meta_match = re.search(
        r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)["\']',
        html,
        re.IGNORECASE,
    )
    if meta_match and date_label in meta_match.group(1).lower():
        meta_desc = meta_match.group(1)

    active_text = faq_answer or meta_desc
    matched = bool(active_text) and (keyword.lower() in active_text.lower())
    show_count = 0

    if matched:
        count_match = re.search(r'(\d+)\s+shows?', active_text, re.IGNORECASE)
        single_movie = "1 movie" in active_text.lower()
        if not single_movie and ":" in active_text:
            movie_part = active_text.split(":", 1)[1].split(".")[0]
            single_movie = ("," not in movie_part) and (" and " not in movie_part.lower())
        if count_match and single_movie:
            show_count = int(count_match.group(1))
        else:
            show_count = 1

    return {
        "id": f"seats_{venue_code.lower()}",
        "theatre": theatre_name,
        "source": "Seats.movie",
        "matched": matched,
        "show_count": show_count,
        "links": links,
        "primary_url": primary_url,
    }


def check_inox_arcot(keyword: str, target_date: str) -> dict:
    bms_date = target_date.replace("-", "")
    district_url = "https://www.district.in/movies/inox-national-virugambakkam-chennai-CD1020773"
    bms_url = f"https://in.bookmyshow.com/cinemas/chennai/inox-national-arcot-road/buytickets/FMCN/{bms_date}"
    pvr_url = "https://www.pvrcinemas.com/cinemasessions/Chennai/INOX-National,Virugambakkam-Chennai/28"
    links = (
        f"• [District ({target_date})]({district_url}?fromdate={target_date})\n"
        f"• [BookMyShow ({target_date})]({bms_url})\n"
        f"• [PVR INOX Official]({pvr_url})"
    )
    res = check_district_cinema(
        keyword=keyword,
        target_date=target_date,
        cinema_id="1020773",
        base_url=district_url,
        theatre_name="INOX National, Arcot Road",
        primary_url=f"{district_url}?fromdate={target_date}",
        links=links,
    )
    if res["show_count"] == 0:
        try:
            sm_res = check_seats_movie_cinema(
                keyword=keyword,
                target_date=target_date,
                venue_code="FMCN",
                seats_url="https://seats.movie/chennai/cinemas/inox-national-arcot-road-fmcn",
                theatre_name="INOX National, Arcot Road",
                primary_url=bms_url,
                links=links,
            )
            if sm_res["show_count"] > res["show_count"]:
                res["matched"] = True
                res["show_count"] = sm_res["show_count"]
                res["source"] = "Seats.movie"
                res["primary_url"] = bms_url
        except Exception:
            pass
    return res


def check_rakki_ambattur(keyword: str, target_date: str) -> dict:
    district_url = "https://www.district.in/movies/rakki-rgb-laser-4k-ambattur-CD1042635"
    dated_district = f"{district_url}?fromdate={target_date}"
    return check_district_cinema(
        keyword=keyword,
        target_date=target_date,
        cinema_id="1042635",
        base_url=district_url,
        theatre_name="Rakki Cinemas, Ambattur",
        primary_url=dated_district,
        links=(
            f"• [District ({target_date})]({dated_district})\n"
            "• [Rakki Official](https://rakkicinemas.com/)"
        ),
    )


def check_gk_porur(keyword: str, target_date: str) -> dict:
    bms_date = target_date.replace("-", "")
    bms_url = f"https://in.bookmyshow.com/cinemas/chennai/gk-cinemas-rgb-laser-srl-4d-porur/buytickets/GKCP/{bms_date}"
    return check_seats_movie_cinema(
        keyword=keyword,
        target_date=target_date,
        venue_code="GKCP",
        seats_url="https://seats.movie/chennai/cinemas/gk-cinemas-rgb-laser-srl-4d-porur-gkcp",
        theatre_name="GK Cinemas, Porur",
        primary_url=bms_url,
        links=(
            f"• [BookMyShow ({target_date})]({bms_url})\n"
            "• [GK Cinemas Official](https://www.gkcinemas.in/)"
        ),
    )


def check_sb_poonamallee(keyword: str, target_date: str) -> dict:
    bms_date = target_date.replace("-", "")
    bms_url = f"https://in.bookmyshow.com/cinemas/chennai/sb-cinemas-sri-bhagavathi-4k-atmos-poonamallee/buytickets/SBTR/{bms_date}"
    return check_seats_movie_cinema(
        keyword=keyword,
        target_date=target_date,
        venue_code="SBTR",
        seats_url="https://seats.movie/chennai/cinemas/sb-cinemas-sri-bhagavathi-4k-atmos-poonamallee-sbtr",
        theatre_name="SB Cinemas, Poonamallee",
        primary_url=bms_url,
        links=f"• [BookMyShow ({target_date})]({bms_url})",
    )


CHECKERS = [
    ("INOX National, Arcot Road", "District", check_inox_arcot),
    ("Rakki Cinemas, Ambattur", "District", check_rakki_ambattur),
    ("GK Cinemas, Porur", "Seats.movie", check_gk_porur),
    ("SB Cinemas, Poonamallee", "Seats.movie", check_sb_poonamallee),
]


@app.get("/bg.jpg")
def serve_background():
    if os.path.exists("bg.jpg"):
        return FileResponse("bg.jpg", media_type="image/jpeg")
    return HTMLResponse(status_code=404, content="No bg.jpg uploaded")


@app.get("/sw.js")
def service_worker():
    js = """
self.addEventListener("push", function(event) {
  let data = { title: "Spiave Ticket Radar", body: "Bookings are open!", url: "https://spiave.in" };
  if (event.data) {
    try { data = Object.assign(data, event.data.json()); } catch (e) {}
  }
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      icon: "/bg.jpg",
      badge: "/bg.jpg",
      vibrate: [200, 100, 200],
      data: { url: data.url }
    })
  );
});

self.addEventListener("notificationclick", function(event) {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || "https://spiave.in";
  event.waitUntil(clients.openWindow(targetUrl));
});
"""
    return Response(content=js, media_type="application/javascript")


@app.post("/push/subscribe")
async def push_subscribe(request: Request):
    body = await request.json()
    if not body or not body.get("endpoint"):
        raise HTTPException(status_code=400, detail="Invalid push subscription")
    add_web_push_sub(json.dumps(body, sort_keys=True))
    return {"ok": True, "web_subscribers": len(get_web_push_subs())}


@app.post("/admin/keyword")
async def update_keyword(request: Request):
    body = await request.json()
    pin = str(body.get("pin") or "").strip()
    new_kw = str(body.get("keyword") or "").strip()
    new_date = str(body.get("date") or "").strip()

    if not ADMIN_PIN or pin != ADMIN_PIN:
        raise HTTPException(status_code=401, detail="Invalid Admin PIN")
    if not new_kw:
        raise HTTPException(status_code=400, detail="Keyword cannot be empty")
    if new_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", new_date):
        raise HTTPException(status_code=400, detail="Date must be YYYY-MM-DD")

    old_kw = get_active_keyword().lower()
    old_date = get_active_date()
    target_date = new_date if new_date else old_date

    for cid in THEATRE_IDS:
        redis_del(f"alerted:{cid}:{old_kw}:{old_date}")
        redis_del(f"alerted:{cid}:{new_kw.lower()}:{target_date}")
    redis_del(f"last_scan:{old_kw}:{old_date}")
    redis_del(f"last_scan:{new_kw.lower()}:{target_date}")

    redis_set("config:active_keyword", new_kw)
    if new_date:
        redis_set("config:active_date", new_date)
    return {"ok": True, "keyword": new_kw, "date": target_date}


@app.post("/telegram-webhook")
async def telegram_webhook(request: Request):
    update = await request.json()
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = str(chat.get("id") or "")
    first_name = chat.get("first_name") or "Friend"
    text = (message.get("text") or "").strip().lower()
    active_kw = get_active_keyword()
    active_dt = get_active_date()

    if not chat_id:
        return {"ok": True}

    if text.startswith("/start"):
        add_subscriber(chat_id)
        send_telegram_to(
            chat_id,
            f"🎯 *Welcome {first_name}!* You're subscribed to *Spiave Ticket Radar*.\n\n"
            f"Currently tracking: *{active_kw}* (Show Date: *{active_dt}*)\n"
            "The second bookings open at *INOX Arcot Road*, *Rakki Ambattur*, *GK Cinemas Porur*, or *SB Cinemas Poonamallee*, you'll get an instant alert here.\n\n"
            "Send /stop anytime to mute alerts.",
        )
    elif text.startswith("/stop"):
        remove_subscriber(chat_id)
        send_telegram_to(chat_id, "🔕 You've been unsubscribed. Send /start anytime to rejoin!")

    return {"ok": True}


@app.get("/setup-webhook")
def setup_webhook():
    webhook_url = "https://spiave.in/telegram-webhook"
    res = requests.get(
        f"https://api.telegram.org/bot{BOT_TOKEN}/setWebhook",
        params={"url": webhook_url},
        timeout=10,
    ).json()
    return {"webhook_url": webhook_url, "telegram_response": res}


@app.get("/", response_class=HTMLResponse)
def dashboard():
    active_kw = get_active_keyword()
    active_dt = get_active_date()
    tg_count = len(get_subscribers())
    web_count = len(get_web_push_subs())
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Spiave Radar • {active_kw}</title>
  <style>
    :root {{
      --card: rgba(9, 13, 22, 0.16);
      --inner: rgba(6, 10, 18, 0.22);
      --border: rgba(255, 255, 255, 0.28);
      --text: #ffffff;
      --muted: #f1f5f9;
      --accent: #10b981;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
    body {{
      background: #06090f;
      color: var(--text);
      min-height: 100vh;
      display: flex;
      justify-content: center;
      align-items: center;
      padding: 20px;
      position: relative;
      overflow-x: hidden;
    }}
    .bg-layer {{
      position: fixed;
      inset: 0;
      background: url("{BG_IMAGE_URL}") center center / cover no-repeat;
      filter: brightness(1.22) contrast(1.06);
      z-index: -1;
    }}
    .container {{
      width: 100%;
      max-width: 540px;
      background: var(--card);
      backdrop-filter: blur(3px);
      -webkit-backdrop-filter: blur(3px);
      border: 1px solid var(--border);
      border-radius: 22px;
      padding: 26px;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.5);
    }}
    .header {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 10px;
      margin-bottom: 18px;
    }}
    .badge-group {{
      display: flex;
      flex-direction: column;
      align-items: flex-end;
      gap: 6px;
    }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      background: rgba(16, 185, 129, 0.28);
      color: #a7f3d0;
      border: 1px solid rgba(16, 185, 129, 0.6);
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0.5px;
      text-shadow: 0 1px 6px rgba(0, 0, 0, 0.9);
    }}
    .dot {{
      width: 8px;
      height: 8px;
      background: var(--accent);
      border-radius: 50%;
      animation: pulse 1.5s infinite;
    }}
    @keyframes pulse {{
      0% {{ box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.8); }}
      70% {{ box-shadow: 0 0 0 8px rgba(16, 185, 129, 0); }}
      100% {{ box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }}
    }}
    .title-area h1 {{
      font-size: 25px;
      font-weight: 800;
      letter-spacing: -0.5px;
      text-shadow: 0 2px 10px rgba(0, 0, 0, 0.95), 0 0 20px rgba(0, 0, 0, 0.8);
    }}
    .title-area p {{
      color: var(--muted);
      font-size: 12px;
      margin-top: 4px;
      text-shadow: 0 1px 8px rgba(0, 0, 0, 0.95);
    }}
    .admin-btn {{
      background: rgba(0, 0, 0, 0.45);
      color: #e2e8f0;
      border: 1px solid rgba(255, 255, 255, 0.24);
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
    }}
    .timer-box {{
      background: var(--inner);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 16px;
      text-align: center;
      margin: 16px 0;
    }}
    .timer-label {{
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 1.2px;
      color: var(--muted);
      text-shadow: 0 1px 6px rgba(0, 0, 0, 0.95);
    }}
    .timer-value {{
      font-size: 42px;
      font-weight: 800;
      font-variant-numeric: tabular-nums;
      margin: 4px 0;
      color: #fff;
      text-shadow: 0 2px 14px rgba(0, 0, 0, 0.95), 0 0 24px rgba(0, 0, 0, 0.75);
    }}
    .progress-bar {{
      width: 100%;
      height: 6px;
      background: rgba(255, 255, 255, 0.24);
      border-radius: 999px;
      overflow: hidden;
      margin-top: 8px;
    }}
    .progress-fill {{
      height: 100%;
      width: 100%;
      background: linear-gradient(90deg, #059669, #34d399);
      transition: width 1s linear;
    }}
    .theatres {{
      display: flex;
      flex-direction: column;
      gap: 10px;
      margin-bottom: 16px;
    }}
    .theatre-card {{
      background: var(--inner);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 13px 15px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }}
    .theatre-info h3 {{
      font-size: 15px;
      font-weight: 700;
      text-shadow: 0 1px 8px rgba(0, 0, 0, 0.95);
    }}
    .theatre-info span {{
      font-size: 12px;
      color: var(--muted);
      text-shadow: 0 1px 8px rgba(0, 0, 0, 0.95);
    }}
    .status-pill {{
      padding: 6px 12px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 700;
      white-space: nowrap;
    }}
    .status-waiting {{
      background: rgba(0, 0, 0, 0.35);
      border: 1px solid rgba(255, 255, 255, 0.25);
      color: #ffffff;
      text-shadow: 0 1px 4px rgba(0, 0, 0, 0.9);
    }}
    .status-open {{
      background: rgba(239, 68, 68, 0.32);
      color: #fecaca;
      border: 1px solid rgba(239, 68, 68, 0.65);
      text-decoration: none;
    }}
    .status-err {{
      background: rgba(245, 158, 11, 0.28);
      color: #fde68a;
      border: 1px solid rgba(245, 158, 11, 0.6);
    }}
    .alert-grid {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      margin-bottom: 16px;
    }}
    .alert-btn {{
      display: flex;
      justify-content: center;
      align-items: center;
      gap: 6px;
      padding: 11px 12px;
      border-radius: 12px;
      font-size: 12px;
      font-weight: 700;
      text-decoration: none;
      cursor: pointer;
      border: 1px solid rgba(16, 185, 129, 0.55);
      background: rgba(16, 185, 129, 0.24);
      color: #ffffff;
      text-shadow: 0 1px 6px rgba(0, 0, 0, 0.9);
    }}
    .alert-btn.primary {{
      background: var(--accent);
      color: #042f2e;
      text-shadow: none;
    }}
    .footer {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 12px;
      color: var(--muted);
      border-top: 1px solid var(--border);
      padding-top: 14px;
      text-shadow: 0 1px 8px rgba(0, 0, 0, 0.95);
    }}
    .scan-btn {{
      background: rgba(0, 0, 0, 0.42);
      color: white;
      border: 1px solid var(--border);
      padding: 8px 14px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }}
    .scan-btn:hover {{ background: rgba(255, 255, 255, 0.25); }}
    .scan-btn:disabled {{ opacity: 0.5; cursor: not-allowed; }}
  </style>
</head>
<body>
  <div class="bg-layer"></div>
  <div class="container">
    <div class="header">
      <div class="title-area">
        <h1 id="movie-title">🎯 {active_kw}</h1>
        <p id="movie-sub">Date: {active_dt} • {tg_count} Telegram • {web_count} Web</p>
      </div>
      <div class="badge-group">
        <div class="badge"><div class="dot"></div> LIVE 24/7</div>
        <button class="admin-btn" onclick="changeMovie()">🔒 Change Movie / Date</button>
      </div>
    </div>

    <div class="timer-box">
      <div class="timer-label">Next Automated Scan In</div>
      <div class="timer-value" id="countdown">60s</div>
      <div class="progress-bar"><div class="progress-fill" id="progress"></div></div>
    </div>

    <div class="theatres" id="theatres">
      <div class="theatre-card">
        <div class="theatre-info">
          <h3>INOX National, Arcot Road</h3>
          <span>District • {active_dt}</span>
        </div>
        <span class="status-pill status-waiting">Loading...</span>
      </div>
      <div class="theatre-card">
        <div class="theatre-info">
          <h3>Rakki Cinemas, Ambattur</h3>
          <span>District • {active_dt}</span>
        </div>
        <span class="status-pill status-waiting">Loading...</span>
      </div>
      <div class="theatre-card">
        <div class="theatre-info">
          <h3>GK Cinemas, Porur</h3>
          <span>Seats.movie • {active_dt}</span>
        </div>
        <span class="status-pill status-waiting">Loading...</span>
      </div>
      <div class="theatre-card">
        <div class="theatre-info">
          <h3>SB Cinemas, Poonamallee</h3>
          <span>Seats.movie • {active_dt}</span>
        </div>
        <span class="status-pill status-waiting">Loading...</span>
      </div>
    </div>

    <div class="alert-grid">
      <button class="alert-btn primary" id="web-push-btn" onclick="enableWebPush()">🔔 Enable Web Alerts</button>
      <a class="alert-btn" href="tg://resolve?domain=spiave_notifyme_bot&start=join">✈️ Join Telegram Bot</a>
    </div>

    <div class="footer">
      <span id="last-checked">Last scan: syncing...</span>
      <button class="scan-btn" id="scan-btn" onclick="triggerScan(true)">Scan Now</button>
    </div>
  </div>

  <script>
    const VAPID_PUBLIC_KEY = "{VAPID_PUBLIC_KEY}";
    const TG_COUNT = {tg_count};
    const WEB_COUNT = {web_count};
    let currentDate = "{active_dt}";
    let seconds = 60;

    function urlBase64ToUint8Array(base64String) {{
      const padding = "=".repeat((4 - base64String.length % 4) % 4);
      const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
      const rawData = window.atob(base64);
      const outputArray = new Uint8Array(rawData.length);
      for (let i = 0; i < rawData.length; ++i) {{
        outputArray[i] = rawData.charCodeAt(i);
      }}
      return outputArray;
    }}

    async function enableWebPush() {{
      const btn = document.getElementById("web-push-btn");
      if (!("serviceWorker" in navigator) || !("PushManager" in window)) {{
        alert("Web Push is not supported in this browser. On iPhone, tap Share -> Add to Home Screen first.");
        return;
      }}
      if (!VAPID_PUBLIC_KEY) {{
        alert("VAPID_PUBLIC_KEY is not configured on the server yet.");
        return;
      }}
      try {{
        btn.textContent = "⏳ Enabling...";
        const perm = await Notification.requestPermission();
        if (perm !== "granted") {{
          btn.textContent = "🔕 Permission Denied";
          return;
        }}
        const reg = await navigator.serviceWorker.register("/sw.js");
        await navigator.serviceWorker.ready;
        const sub = await reg.pushManager.subscribe({{
          userVisibleOnly: true,
          applicationServerKey: urlBase64ToUint8Array(VAPID_PUBLIC_KEY)
        }});
        const res = await fetch("/push/subscribe", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify(sub)
        }});
        if (res.ok) {{
          btn.textContent = "✅ Web Alerts Active";
        }}
      }} catch (e) {{
        alert("Push setup error: " + e.message);
        btn.textContent = "🔔 Enable Web Alerts";
      }}
    }}

    async function changeMovie() {{
      const newMovie = prompt("Enter movie keyword to track (e.g. DOOMSDAY, RAMAYANA):");
      if (!newMovie || !newMovie.trim()) return;
      const newDate = prompt("Enter target release date (YYYY-MM-DD):", currentDate);
      if (!newDate || !newDate.trim()) return;
      const pin = prompt("Enter Admin PIN:");
      if (!pin) return;

      const res = await fetch("/admin/keyword", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ keyword: newMovie.trim(), date: newDate.trim(), pin: pin.trim() }})
      }});
      if (res.status === 401) {{
        alert("❌ Wrong Admin PIN!");
        return;
      }}
      if (!res.ok) {{
        alert("Failed to update movie or date (use YYYY-MM-DD).");
        return;
      }}
      currentDate = newDate.trim();
      document.getElementById("movie-title").textContent = "🎯 " + newMovie.trim();
      document.getElementById("movie-sub").textContent = `Date: ${{currentDate}} • ${{TG_COUNT}} Telegram • ${{WEB_COUNT}} Web`;
      await triggerScan(true);
    }}

    function renderResults(data) {{
      const container = document.getElementById("theatres");
      if (!data || !data.results) return;
      if (data.keyword) {{
        document.getElementById("movie-title").textContent = "🎯 " + data.keyword;
      }}
      if (data.date) {{
        currentDate = data.date;
        document.getElementById("movie-sub").textContent = `Date: ${{currentDate}} • ${{TG_COUNT}} Telegram • ${{WEB_COUNT}} Web`;
      }}

      container.innerHTML = data.results.map(item => {{
        const open = item.matched === true;
        const hasErr = Boolean(item.error);
        const src = item.source ? `${{item.source}} • ` : "";
        let statusHtml = `<span class="status-pill status-waiting">NOT OPEN</span>`;
        let subText = `${{src}}${{currentDate}}`;

        if (hasErr) {{
          statusHtml = `<span class="status-pill status-err">⚠️ BLOCKED</span>`;
          subText = src + item.error;
        }} else if (open) {{
          const countTag = item.show_count ? ` (${{item.show_count}} show${{item.show_count > 1 ? 's' : ''}})` : "";
          statusHtml = `<a href="${{item.primary_url || '#'}}" target="_blank" class="status-pill status-open">🚨 BOOK NOW</a>`;
          subText = `Live for ${{currentDate}}${{countTag}}`;
        }}

        return `
          <div class="theatre-card">
            <div class="theatre-info">
              <h3>${{item.theatre || item.checker}}</h3>
              <span>${{subText}}</span>
            </div>
            ${{statusHtml}}
          </div>
        `;
      }}).join("");

      if (data.checked_at) {{
        document.getElementById("last-checked").textContent = "Last scan: " + data.checked_at;
      }}
    }}

    async function loadCachedStatus() {{
      try {{
        const res = await fetch("/status");
        const data = await res.json();
        renderResults(data);
      }} catch (e) {{}}
    }}

    async function triggerScan(manual = false) {{
      const btn = document.getElementById("scan-btn");
      if (manual) {{
        btn.disabled = true;
        btn.textContent = "Scanning...";
      }}
      try {{
        const res = await fetch("/check");
        const data = await res.json();
        renderResults(data);
        seconds = 60;
      }} catch (e) {{}}
      if (manual) {{
        btn.disabled = false;
        btn.textContent = "Scan Now";
      }}
    }}

    if ("Notification" in window && Notification.permission === "granted") {{
      document.getElementById("web-push-btn").textContent = "✅ Web Alerts Active";
    }}

    setInterval(() => {{
      seconds--;
      if (seconds <= 0) {{
        seconds = 60;
        loadCachedStatus();
      }}
      document.getElementById("countdown").textContent = seconds + "s";
      document.getElementById("progress").style.width = ((seconds / 60) * 100) + "%";
    }}, 1000);

    loadCachedStatus();
  </script>
</body>
</html>"""
    return HTMLResponse(content=html)


@app.get("/status")
def cached_status():
    kw = get_active_keyword()
    dt = get_active_date()
    raw = redis_get(f"last_scan:{kw.lower()}:{dt}")
    if raw:
        return json.loads(raw)
    return run_checks()


@app.get("/test-notifications")
def test_notifications():
    kw = get_active_keyword()
    dt = get_active_date()
    tg_resp = broadcast_telegram(f"✅ *Test Alert:* Spiave Ticket Radar ({kw} • {dt}) is live on Telegram & Web!")
    web_resp = broadcast_web_push(
        title=f"🎯 Spiave Radar ({kw})",
        body=f"Tracking {dt}! Website push notifications are active.",
        url="https://spiave.in",
    )
    return {
        "keyword": kw,
        "date": dt,
        "telegram_subscribers": len(get_subscribers()),
        "web_subscribers": len(get_web_push_subs()),
        "telegram_responses": tg_resp,
        "web_responses": web_resp,
    }


@app.get("/reset")
def reset_state():
    kw = get_active_keyword().lower()
    dt = get_active_date()
    for cid in THEATRE_IDS:
        redis_del(f"alerted:{cid}:{kw}:{dt}")
    redis_del(f"last_scan:{kw}:{dt}")
    return {"status": "cleared", "keyword": get_active_keyword(), "date": dt}


def evaluate_checker(item, kw: str, dt: str) -> dict:
    theatre_name, source_name, checker = item
    try:
        data = checker(kw, dt)
        state_key = f"alerted:{data['id']}:{kw.lower()}:{dt}"
        prev_count = get_alerted_count(state_key)
        curr_count = data.get("show_count", 1 if data["matched"] else 0)

        if data["matched"] and curr_count > prev_count:
            heading = (
                f"🚨 *BOOKINGS OPEN ({dt})!* 🚨"
                if prev_count == 0
                else f"🔥 *NEW SHOWS ADDED ({dt})!* 🔥 ({prev_count} → {curr_count} shows)"
            )
            msg = (
                f"{heading}\n\n"
                f"🎬 *Movie:* {kw}\n"
                f"📍 *Theatre:* {data['theatre']}\n"
                f"🎟️ *Active Shows:* {curr_count}\n\n"
                f"*Book Instantly:*\n{data['links']}"
            )
            tg_resps = broadcast_telegram(msg)
            web_resps = broadcast_web_push(
                title=f"🚨 {kw} ({curr_count} shows) at {data['theatre']}!",
                body=f"Date: {dt} • Tap now to book tickets immediately.",
                url=data["primary_url"],
            )
            any_ok = (
                any(r.get("response", {}).get("ok") for r in tg_resps)
                or any(r.get("ok") for r in web_resps)
            )
            if any_ok:
                set_alerted_count(state_key, curr_count)
                return {
                    "theatre": data["theatre"],
                    "source": data.get("source", source_name),
                    "status": "ALERT_SENT",
                    "matched": True,
                    "show_count": curr_count,
                    "telegram_notified": len(tg_resps),
                    "web_notified": len(web_resps),
                    "primary_url": data["primary_url"],
                }
            return {
                "theatre": data["theatre"],
                "source": data.get("source", source_name),
                "status": "NOTIFICATION_FAILED",
                "matched": True,
                "show_count": curr_count,
                "telegram_detail": tg_resps,
                "web_detail": web_resps,
            }

        return {
            "theatre": data["theatre"],
            "source": data.get("source", source_name),
            "status": "CHECKED",
            "matched": data["matched"],
            "show_count": curr_count,
            "primary_url": data["primary_url"],
        }
    except Exception as e:
        return {
            "theatre": theatre_name,
            "source": source_name,
            "error": str(e),
        }


@app.get("/check")
def run_checks():
    kw = get_active_keyword()
    dt = get_active_date()
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda item: evaluate_checker(item, kw, dt), CHECKERS))

    payload = {
        "keyword": kw,
        "date": dt,
        "checked_at": datetime.now(IST).strftime("%I:%M:%S %p IST"),
        "results": results,
    }
    redis_set(f"last_scan:{kw.lower()}:{dt}", json.dumps(payload))
    return payload