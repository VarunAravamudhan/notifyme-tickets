import json
import os
import re
from datetime import datetime, timezone, timedelta
import requests
from curl_cffi import requests as curl_requests
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse

app = FastAPI()

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
CHAT_ID = (os.getenv("CHAT_ID") or "").strip()
UPSTASH_URL = (os.getenv("UPSTASH_REDIS_REST_URL") or "").strip()
UPSTASH_TOKEN = (os.getenv("UPSTASH_REDIS_REST_TOKEN") or "").strip()
TARGET_KEYWORD = (os.getenv("TARGET_KEYWORD") or "DOOMSDAY").strip()
BG_IMAGE_URL = (os.getenv("BG_IMAGE_URL") or "/bg.jpg").strip()
IST = timezone(timedelta(hours=5, minutes=30))


def redis_get(key: str):
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return None
    res = requests.get(
        f"{UPSTASH_URL}/get/{key}",
        headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
        timeout=10,
    ).json()
    return res.get("result")


def redis_set(key: str, value: str):
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return
    requests.post(
        f"{UPSTASH_URL}/set/{key}",
        headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
        data=value.encode("utf-8"),
        timeout=10,
    )


def add_subscriber(chat_id: str):
    if not UPSTASH_URL or not UPSTASH_TOKEN or not chat_id:
        return
    requests.get(
        f"{UPSTASH_URL}/sadd/subscribers/{chat_id}",
        headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
        timeout=10,
    )


def remove_subscriber(chat_id: str):
    if not UPSTASH_URL or not UPSTASH_TOKEN or not chat_id:
        return
    requests.get(
        f"{UPSTASH_URL}/srem/subscribers/{chat_id}",
        headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
        timeout=10,
    )


def get_subscribers() -> list[str]:
    subs = set()
    if CHAT_ID:
        subs.add(CHAT_ID)
    if UPSTASH_URL and UPSTASH_TOKEN:
        res = requests.get(
            f"{UPSTASH_URL}/smembers/subscribers",
            headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
            timeout=10,
        ).json()
        for cid in res.get("result") or []:
            subs.add(str(cid))
    return list(subs)


def already_alerted(key: str) -> bool:
    return redis_get(key) == "1"


def mark_alerted(key: str):
    redis_set(key, "1")


def clear_alerted(key: str):
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return
    requests.get(
        f"{UPSTASH_URL}/del/{key}",
        headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
        timeout=10,
    )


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
        timeout=10,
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


def check_district_cinema(cinema_id: str, url: str, theatre_name: str, links: str, primary_url: str) -> dict:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    }
    html = requests.get(url, headers=headers, timeout=15).text
    match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html)
    if not match:
        raise ValueError("Could not find __NEXT_DATA__ in page")

    data = json.loads(match.group(1))
    cinema_sessions = (
        data.get("props", {})
        .get("pageProps", {})
        .get("initialState", {})
        .get("movies", {})
        .get("cinemaSessions", {})
        .get(cinema_id, {})
    )

    session_blob = json.dumps(cinema_sessions)
    matched = TARGET_KEYWORD.lower() in session_blob.lower()

    return {
        "id": f"district_{cinema_id}",
        "theatre": theatre_name,
        "source": "District",
        "matched": matched,
        "links": links,
        "primary_url": primary_url,
    }


def check_bms_cinema(venue_code: str, url: str, theatre_name: str, links: str, primary_url: str) -> dict:
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-IN,en;q=0.9",
        "Upgrade-Insecure-Requests": "1",
    }
    html = ""
    last_status = 0

    for profile in ["chrome124", "chrome131", "safari17_0"]:
        with curl_requests.Session(impersonate=profile) as s:
            s.get("https://in.bookmyshow.com/explore/home/chennai", headers=headers, timeout=15)
            resp = s.get(
                url,
                headers={**headers, "Referer": "https://in.bookmyshow.com/explore/home/chennai"},
                timeout=20,
            )
            last_status = resp.status_code
            if resp.status_code == 200 and "Just a moment" not in resp.text and "cf-browser-verification" not in resp.text:
                html = resp.text
                break

    if not html:
        raise ValueError(f"BMS HTTP {last_status}")

    active_titles = re.findall(r'"EventTitle"\s*:\s*"([^"]+)"', html)
    active_names = re.findall(r'"EventName"\s*:\s*"([^"]+)"', html)
    chennai_links = re.findall(r'href="/movies/chennai/([^"/]+)/ET\d+"', html)

    all_active = list(dict.fromkeys(active_titles + active_names + chennai_links))
    if not all_active:
        raise ValueError(f"No shows parsed (len={len(html)})")

    matched = any(TARGET_KEYWORD.lower() in title.lower() for title in all_active)

    return {
        "id": f"bms_{venue_code.lower()}",
        "theatre": theatre_name,
        "source": "BookMyShow",
        "matched": matched,
        "links": links,
        "primary_url": primary_url,
    }


def check_inox_arcot() -> dict:
    district_url = "https://www.district.in/movies/inox-national-virugambakkam-chennai-CD1020773"
    return check_district_cinema(
        cinema_id="1020773",
        url=district_url,
        theatre_name="INOX National, Arcot Road",
        primary_url=district_url,
        links=(
            f"• [District by Zomato]({district_url})\n"
            "• [PVR INOX Official](https://www.pvrcinemas.com/cinemasessions/Chennai/INOX-National,Virugambakkam-Chennai/28)\n"
            "• [BookMyShow](https://in.bookmyshow.com/cinemas/chennai/inox-national-arcot-road/buytickets/FMCN/)"
        ),
    )


def check_rakki_ambattur() -> dict:
    district_url = "https://www.district.in/movies/rakki-rgb-laser-4k-ambattur-CD1042635"
    return check_district_cinema(
        cinema_id="1042635",
        url=district_url,
        theatre_name="Rakki Cinemas, Ambattur",
        primary_url=district_url,
        links=(
            f"• [District by Zomato]({district_url})\n"
            "• [Rakki Official](https://rakkicinemas.com/)"
        ),
    )


def check_gk_porur() -> dict:
    bms_url = "https://in.bookmyshow.com/cinemas/chennai/gk-cinemas-rgb-laser-srl-4d-porur/buytickets/GKCP/"
    return check_bms_cinema(
        venue_code="GKCP",
        url=bms_url,
        theatre_name="GK Cinemas, Porur",
        primary_url=bms_url,
        links=(
            f"• [BookMyShow]({bms_url})\n"
            "• [GK Cinemas Official](https://www.gkcinemas.in/)"
        ),
    )


def check_sb_poonamallee() -> dict:
    bms_url = "https://in.bookmyshow.com/cinemas/chennai/sb-cinemas-sri-bhagavathi-4k-atmos-poonamallee/buytickets/SBTR/"
    return check_bms_cinema(
        venue_code="SBTR",
        url=bms_url,
        theatre_name="SB Cinemas, Poonamallee",
        primary_url=bms_url,
        links=f"• [BookMyShow]({bms_url})",
    )


CHECKERS = [
    ("INOX National, Arcot Road", "District", check_inox_arcot),
    ("Rakki Cinemas, Ambattur", "District", check_rakki_ambattur),
    ("GK Cinemas, Porur", "BookMyShow", check_gk_porur),
    ("SB Cinemas, Poonamallee", "BookMyShow", check_sb_poonamallee),
]


@app.get("/bg.jpg")
def serve_background():
    if os.path.exists("bg.jpg"):
        return FileResponse("bg.jpg", media_type="image/jpeg")
    return HTMLResponse(status_code=404, content="No bg.jpg uploaded")


@app.post("/telegram-webhook")
async def telegram_webhook(request: Request):
    update = await request.json()
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = str(chat.get("id") or "")
    first_name = chat.get("first_name") or "Friend"
    text = (message.get("text") or "").strip().lower()

    if not chat_id:
        return {"ok": True}

    if text.startswith("/start"):
        add_subscriber(chat_id)
        send_telegram_to(
            chat_id,
            f"🎯 *Welcome {first_name}!* You're subscribed to *Spiave Ticket Radar*.\n\n"
            f"Currently tracking: *{TARGET_KEYWORD}*\n"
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
    sub_count = len(get_subscribers())
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Spiave Radar • {TARGET_KEYWORD}</title>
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
      align-items: center;
      margin-bottom: 18px;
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
      font-size: 13px;
      margin-top: 4px;
      text-shadow: 0 1px 8px rgba(0, 0, 0, 0.95);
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
    .join-banner {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      background: rgba(16, 185, 129, 0.22);
      border: 1px solid rgba(16, 185, 129, 0.5);
      border-radius: 12px;
      padding: 12px 14px;
      margin-bottom: 16px;
      font-size: 13px;
      text-shadow: 0 1px 8px rgba(0, 0, 0, 0.95);
    }}
    .join-banner a {{
      background: var(--accent);
      color: #042f2e;
      text-decoration: none;
      font-weight: 700;
      padding: 7px 13px;
      border-radius: 8px;
      font-size: 12px;
      white-space: nowrap;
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
    button {{
      background: rgba(0, 0, 0, 0.42);
      color: white;
      border: 1px solid var(--border);
      padding: 8px 14px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }}
    button:hover {{ background: rgba(255, 255, 255, 0.25); }}
    button:disabled {{ opacity: 0.5; cursor: not-allowed; }}
  </style>
</head>
<body>
  <div class="bg-layer"></div>
  <div class="container">
    <div class="header">
      <div class="title-area">
        <h1>🎯 {TARGET_KEYWORD}</h1>
        <p>Chennai FDFS Radar • {sub_count} Subscriber(s)</p>
      </div>
      <div class="badge"><div class="dot"></div> LIVE 24/7</div>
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
          <span>District • Virugambakkam</span>
        </div>
        <span class="status-pill status-waiting">Loading...</span>
      </div>
      <div class="theatre-card">
        <div class="theatre-info">
          <h3>Rakki Cinemas, Ambattur</h3>
          <span>District • RGB Laser 4K</span>
        </div>
        <span class="status-pill status-waiting">Loading...</span>
      </div>
      <div class="theatre-card">
        <div class="theatre-info">
          <h3>GK Cinemas, Porur</h3>
          <span>BookMyShow • SRL 4D</span>
        </div>
        <span class="status-pill status-waiting">Loading...</span>
      </div>
      <div class="theatre-card">
        <div class="theatre-info">
          <h3>SB Cinemas, Poonamallee</h3>
          <span>BookMyShow • 4K Atmos</span>
        </div>
        <span class="status-pill status-waiting">Loading...</span>
      </div>
    </div>

    <div class="join-banner">
      <span>📲 Alerts: <b>@spiave_notifyme_bot</b></span>
      <a href="tg://resolve?domain=spiave_notifyme_bot&start=join">Open Telegram</a>
    </div>

    <div class="footer">
      <span id="last-checked">Last scan: syncing...</span>
      <button id="scan-btn" onclick="triggerScan(true)">Scan Now</button>
    </div>
  </div>

  <script>
    let seconds = 60;

    function renderResults(data) {{
      const container = document.getElementById("theatres");
      if (!data || !data.results) return;

      container.innerHTML = data.results.map(item => {{
        const open = item.matched === true;
        const hasErr = Boolean(item.error);
        const src = item.source ? `${{item.source}} • ` : "";
        let statusHtml = `<span class="status-pill status-waiting">NOT OPEN</span>`;
        let subText = src + "Monitoring active shows";

        if (hasErr) {{
          statusHtml = `<span class="status-pill status-err">⚠️ BLOCKED</span>`;
          subText = src + item.error;
        }} else if (open) {{
          statusHtml = `<a href="${{item.primary_url || '#'}}" target="_blank" class="status-pill status-open">🚨 BOOK NOW</a>`;
          subText = "Bookings live now!";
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
    raw = redis_get(f"last_scan:{TARGET_KEYWORD.lower()}")
    if raw:
        return json.loads(raw)
    return run_checks()


@app.get("/test-telegram")
def test_telegram():
    resp = broadcast_telegram("✅ *Test Alert:* Your Spiave Ticket Tracker is connected to all subscribers!")
    return {"subscribers": len(get_subscribers()), "telegram_responses": resp}


@app.get("/reset")
def reset_state():
    kw = TARGET_KEYWORD.lower()
    for cid in ["district_1020773", "district_1042635", "bms_gkcp", "bms_sbtr"]:
        clear_alerted(f"alerted:{cid}:{kw}")
    clear_alerted(f"last_scan:{kw}")
    return {"status": "cleared"}


@app.get("/check")
def run_checks():
    results = []
    for theatre_name, source_name, checker in CHECKERS:
        try:
            data = checker()
            state_key = f"alerted:{data['id']}:{TARGET_KEYWORD.lower()}"

            if data["matched"] and not already_alerted(state_key):
                msg = (
                    f"🚨 *BOOKINGS OPEN!* 🚨\n\n"
                    f"🎬 *Movie:* {TARGET_KEYWORD}\n"
                    f"📍 *Theatre:* {data['theatre']}\n\n"
                    f"🎟️ *Book Instantly:*\n{data['links']}"
                )
                tg_resps = broadcast_telegram(msg)
                any_ok = any(r.get("response", {}).get("ok") for r in tg_resps)
                if any_ok:
                    mark_alerted(state_key)
                    results.append({
                        "theatre": data["theatre"],
                        "source": source_name,
                        "status": "ALERT_SENT",
                        "matched": True,
                        "subscribers_notified": len(tg_resps),
                        "primary_url": data["primary_url"],
                    })
                else:
                    results.append({
                        "theatre": data["theatre"],
                        "source": source_name,
                        "status": "TELEGRAM_FAILED",
                        "matched": True,
                        "detail": tg_resps,
                    })
            else:
                results.append({
                    "theatre": data["theatre"],
                    "source": source_name,
                    "status": "CHECKED",
                    "matched": data["matched"],
                    "primary_url": data["primary_url"],
                })
        except Exception as e:
            results.append({
                "theatre": theatre_name,
                "source": source_name,
                "error": str(e),
            })

    payload = {
        "keyword": TARGET_KEYWORD,
        "checked_at": datetime.now(IST).strftime("%I:%M:%S %p IST"),
        "results": results,
    }
    redis_set(f"last_scan:{TARGET_KEYWORD.lower()}", json.dumps(payload))
    return payload