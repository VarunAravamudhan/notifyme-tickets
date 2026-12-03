import json
import os
import re
from datetime import datetime, timezone, timedelta
import requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI()

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
CHAT_ID = (os.getenv("CHAT_ID") or "").strip()
UPSTASH_URL = (os.getenv("UPSTASH_REDIS_REST_URL") or "").strip()
UPSTASH_TOKEN = (os.getenv("UPSTASH_REDIS_REST_TOKEN") or "").strip()
TARGET_KEYWORD = (os.getenv("TARGET_KEYWORD") or "DOOMSDAY").strip()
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


def send_telegram(message: str) -> dict:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    res = requests.post(
        url,
        json={
            "chat_id": CHAT_ID,
            "text": message,
            "parse_mode": "Markdown",
            "disable_web_page_preview": True,
        },
        timeout=10,
    )
    return res.json()


def check_district_cinema(cinema_id: str, url: str, theatre_name: str, links: str, primary_url: str) -> dict:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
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


CHECKERS = [
    check_inox_arcot,
    check_rakki_ambattur,
]


@app.get("/", response_class=HTMLResponse)
def dashboard():
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Spiave Radar • {TARGET_KEYWORD}</title>
  <style>
    :root {{
      --bg: #090d16;
      --card: #111827;
      --border: #1f2937;
      --text: #f3f4f6;
      --muted: #9ca3af;
      --accent: #10b981;
      --warn: #ef4444;
      --blue: #3b82f6;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
    body {{
      background: radial-gradient(circle at top, #131c31 0%, var(--bg) 60%);
      color: var(--text);
      min-height: 100vh;
      display: flex;
      justify-content: center;
      align-items: center;
      padding: 20px;
    }}
    .container {{
      width: 100%;
      max-width: 540px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 28px;
      box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.6);
    }}
    .header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 22px;
    }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      background: rgba(16, 185, 129, 0.12);
      color: var(--accent);
      border: 1px solid rgba(16, 185, 129, 0.3);
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      letter-spacing: 0.5px;
    }}
    .dot {{
      width: 8px;
      height: 8px;
      background: var(--accent);
      border-radius: 50%;
      animation: pulse 1.5s infinite;
    }}
    @keyframes pulse {{
      0% {{ box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.7); }}
      70% {{ box-shadow: 0 0 0 8px rgba(16, 185, 129, 0); }}
      100% {{ box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }}
    }}
    .title-area h1 {{
      font-size: 24px;
      font-weight: 700;
      letter-spacing: -0.5px;
    }}
    .title-area p {{
      color: var(--muted);
      font-size: 14px;
      margin-top: 4px;
    }}
    .timer-box {{
      background: #0b1120;
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 20px;
      text-align: center;
      margin: 20px 0;
    }}
    .timer-label {{
      font-size: 12px;
      text-transform: uppercase;
      letter-spacing: 1px;
      color: var(--muted);
    }}
    .timer-value {{
      font-size: 44px;
      font-weight: 800;
      font-variant-numeric: tabular-nums;
      margin: 6px 0;
      color: #fff;
    }}
    .progress-bar {{
      width: 100%;
      height: 6px;
      background: #1f2937;
      border-radius: 999px;
      overflow: hidden;
      margin-top: 12px;
    }}
    .progress-fill {{
      height: 100%;
      width: 100%;
      background: linear-gradient(90deg, var(--blue), var(--accent));
      transition: width 1s linear;
    }}
    .theatres {{
      display: flex;
      flex-direction: column;
      gap: 12px;
      margin-bottom: 20px;
    }}
    .theatre-card {{
      background: #0b1120;
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 16px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }}
    .theatre-info h3 {{
      font-size: 15px;
      font-weight: 600;
    }}
    .theatre-info span {{
      font-size: 12px;
      color: var(--muted);
    }}
    .status-pill {{
      padding: 6px 12px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 700;
    }}
    .status-waiting {{
      background: rgba(156, 163, 175, 0.12);
      color: var(--muted);
    }}
    .status-open {{
      background: rgba(239, 68, 68, 0.18);
      color: #fca5a5;
      border: 1px solid rgba(239, 68, 68, 0.4);
      text-decoration: none;
    }}
    .footer {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 12px;
      color: var(--muted);
      border-top: 1px solid var(--border);
      padding-top: 16px;
    }}
    button {{
      background: var(--blue);
      color: white;
      border: none;
      padding: 8px 14px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }}
    button:disabled {{
      opacity: 0.5;
      cursor: not-allowed;
    }}
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <div class="title-area">
        <h1>🎯 {TARGET_KEYWORD}</h1>
        <p>Chennai FDFS Ticket Radar</p>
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
          <span>Virugambakkam • ID 1020773</span>
        </div>
        <span class="status-pill status-waiting">Loading...</span>
      </div>
      <div class="theatre-card">
        <div class="theatre-info">
          <h3>Rakki Cinemas, Ambattur</h3>
          <span>RGB Laser 4K • ID 1042635</span>
        </div>
        <span class="status-pill status-waiting">Loading...</span>
      </div>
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
        const statusHtml = open
          ? `<a href="${{item.primary_url || '#'}}" target="_blank" class="status-pill status-open">🚨 BOOK NOW</a>`
          : `<span class="status-pill status-waiting">NOT OPEN</span>`;

        return `
          <div class="theatre-card">
            <div class="theatre-info">
              <h3>${{item.theatre || item.checker}}</h3>
              <span>${{open ? 'Bookings live on District!' : 'Monitoring cinemaSessions'}}</span>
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
    resp = send_telegram("✅ *Test Alert:* Your Spiave Ticket Tracker is connected to Telegram!")
    return {"telegram_response": resp}


@app.get("/reset")
def reset_state():
    clear_alerted(f"alerted:district_1020773:{TARGET_KEYWORD.lower()}")
    clear_alerted(f"alerted:district_1042635:{TARGET_KEYWORD.lower()}")
    clear_alerted(f"last_scan:{TARGET_KEYWORD.lower()}")
    return {"status": "cleared"}


@app.get("/check")
def run_checks():
    results = []
    for checker in CHECKERS:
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
                tg_resp = send_telegram(msg)
                if tg_resp.get("ok"):
                    mark_alerted(state_key)
                    results.append({
                        "theatre": data["theatre"],
                        "status": "ALERT_SENT",
                        "matched": True,
                        "primary_url": data["primary_url"],
                    })
                else:
                    results.append({
                        "theatre": data["theatre"],
                        "status": "TELEGRAM_FAILED",
                        "matched": True,
                        "detail": tg_resp,
                    })
            else:
                results.append({
                    "theatre": data["theatre"],
                    "status": "CHECKED",
                    "matched": data["matched"],
                    "primary_url": data["primary_url"],
                })
        except Exception as e:
            results.append({"checker": checker.__name__, "error": str(e)})

    payload = {
        "keyword": TARGET_KEYWORD,
        "checked_at": datetime.now(IST).strftime("%I:%M:%S %p IST"),
        "results": results,
    }
    redis_set(f"last_scan:{TARGET_KEYWORD.lower()}", json.dumps(payload))
    return payload