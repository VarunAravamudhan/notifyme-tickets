from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
import re
import time
import requests
from curl_cffi import requests as curl_requests
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pywebpush import webpush, WebPushException

app = FastAPI()

VAPID_PUBLIC_KEY = (os.getenv("VAPID_PUBLIC_KEY") or "").strip()
VAPID_PRIVATE_KEY = (os.getenv("VAPID_PRIVATE_KEY") or "").strip()
VAPID_CLAIMS = {"sub": "mailto:admin@spiave.in"}
DEFAULT_KEYWORD = "DOOMSDAY"
DEFAULT_DATE = "2026-12-17"
IST = timezone(timedelta(hours=5, minutes=30))

WEB_PUSH_SUBS: set[str] = set()


def broadcast_web_push(title: str, body: str, url: str) -> list[dict]:
    if not VAPID_PRIVATE_KEY or not VAPID_PUBLIC_KEY:
        return [{"ok": False, "error": "VAPID keys missing"}]
    if not WEB_PUSH_SUBS:
        return [{"ok": False, "error": "No browser subscribed yet"}]

    results = []
    expired = []
    payload = json.dumps({"title": title, "body": body, "url": url})

    for raw_sub in list(WEB_PUSH_SUBS):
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
                expired.append(raw_sub)
            results.append({"ok": False, "error": str(ex)})
        except Exception as e:
            results.append({"ok": False, "error": str(e)})

    for raw_sub in expired:
        WEB_PUSH_SUBS.discard(raw_sub)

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
    cresp = curl_requests.get(url, headers=headers, impersonate="chrome", timeout=12)
    if cresp.status_code != 200:
        raise ValueError(f"HTTP {cresp.status_code}")
    return cresp.text


def check_district_cinema(keyword: str, target_date: str, cinema_id: str, base_url: str, theatre_name: str) -> dict:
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
        "theatre": theatre_name,
        "source": "District",
        "matched": show_count > 0,
        "show_count": show_count,
        "primary_url": dated_url,
        "note": "Direct District feed",
    }


def check_seats_movie_cinema(keyword: str, target_date: str, seats_url: str, theatre_name: str, primary_url: str, fallback_note: str = "") -> dict:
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
        "theatre": theatre_name,
        "source": "Seats.movie",
        "matched": matched,
        "show_count": show_count,
        "primary_url": primary_url,
        "note": fallback_note or "Seats.movie mirror",
    }


def is_cf_blocked(resp) -> bool:
    if resp.status_code != 200:
        return True
    txt = resp.text
    return (
        "Just a moment" in txt
        or "cf-browser-verification" in txt
        or "Attention Required! | Cloudflare" in txt
    )


def parse_bms_html(html: str, keyword: str, bms_date: str) -> int:
    event_blocks = re.split(r'(?="EventTitle"\s*:)', html)
    matched_showtimes = set()
    date_code_hit = False

    for block in event_blocks:
        if not block.startswith('"EventTitle"'):
            continue
        title_match = re.match(r'"EventTitle"\s*:\s*"([^"]+)"', block)
        event_names = re.findall(r'"EventName"\s*:\s*"([^"]+)"', block)
        titles = ([title_match.group(1)] if title_match else []) + event_names
        if any(keyword.lower() in t.lower() for t in titles):
            for st in re.findall(rf'"ShowDateTime"\s*:\s*"({bms_date}\d{{4}})"', block):
                matched_showtimes.add(st)
            if re.search(rf'"ShowDateCode"\s*:\s*"{bms_date}"', block):
                date_code_hit = True

    if matched_showtimes:
        return len(matched_showtimes)
    return 1 if date_code_hit else 0


def check_bms_group_sequential(keyword: str, target_date: str) -> list[dict]:
    bms_date = target_date.replace("-", "")
    venues = [
        {
            "theatre": "GK Cinemas, Porur",
            "bms_url": f"https://in.bookmyshow.com/cinemas/chennai/gk-cinemas-rgb-laser-srl-4d-porur/buytickets/GKCP/{bms_date}",
            "seats_url": "https://seats.movie/chennai/cinemas/gk-cinemas-rgb-laser-srl-4d-porur-gkcp",
        },
        {
            "theatre": "SB Cinemas, Poonamallee",
            "bms_url": f"https://in.bookmyshow.com/cinemas/chennai/sb-cinemas-sri-bhagavathi-4k-atmos-poonamallee/buytickets/SBTR/{bms_date}",
            "seats_url": "https://seats.movie/chennai/cinemas/sb-cinemas-sri-bhagavathi-4k-atmos-poonamallee-sbtr",
        },
    ]
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-IN,en;q=0.9",
        "Upgrade-Insecure-Requests": "1",
    }

    working_session = None
    working_profile = ""
    last_err = "BMS unavailable"
    first_html = ""

    for profile in ["safari", "safari17_0", "chrome"]:
        s = None
        try:
            s = curl_requests.Session(impersonate=profile)
            s.get("https://in.bookmyshow.com/explore/home/chennai", headers=headers, timeout=8)
            resp = s.get(
                venues[0]["bms_url"],
                headers={**headers, "Referer": "https://in.bookmyshow.com/explore/home/chennai"},
                timeout=10,
            )
            if not is_cf_blocked(resp):
                working_session = s
                working_profile = profile
                first_html = resp.text
                break
            last_err = f"BMS HTTP {resp.status_code} ({profile})"
            s.close()
        except Exception as e:
            last_err = f"BMS error ({profile}): {str(e)[:45]}"
            if s is not None:
                s.close()

    results = []

    try:
        for idx, venue in enumerate(venues):
            html = ""
            bms_reason = last_err

            if working_session is not None:
                if idx == 0:
                    html = first_html
                else:
                    time.sleep(1.2)
                    try:
                        resp = working_session.get(
                            venue["bms_url"],
                            headers={**headers, "Referer": "https://in.bookmyshow.com/explore/home/chennai"},
                            timeout=10,
                        )
                        if not is_cf_blocked(resp):
                            html = resp.text
                        else:
                            bms_reason = f"BMS HTTP {resp.status_code} ({working_profile})"
                    except Exception as e:
                        bms_reason = f"BMS error: {str(e)[:45]}"

            if html:
                show_count = parse_bms_html(html, keyword, bms_date)
                results.append({
                    "theatre": venue["theatre"],
                    "source": "BookMyShow",
                    "matched": show_count > 0,
                    "show_count": show_count,
                    "primary_url": venue["bms_url"],
                    "note": f"Direct BookMyShow ({working_profile})",
                })
            else:
                try:
                    results.append(
                        check_seats_movie_cinema(
                            keyword=keyword,
                            target_date=target_date,
                            seats_url=venue["seats_url"],
                            theatre_name=venue["theatre"],
                            primary_url=venue["bms_url"],
                            fallback_note=f"Fallback after {bms_reason}",
                        )
                    )
                except Exception as e:
                    results.append({
                        "theatre": venue["theatre"],
                        "source": "BookMyShow / Seats.movie",
                        "matched": False,
                        "show_count": 0,
                        "error": f"{bms_reason} | Seats.movie: {e}",
                    })
    finally:
        if working_session is not None:
            working_session.close()

    return results


def run_inox(keyword: str, target_date: str) -> dict:
    try:
        return check_district_cinema(
            keyword=keyword,
            target_date=target_date,
            cinema_id="1020773",
            base_url="https://www.district.in/movies/inox-national-virugambakkam-chennai-CD1020773",
            theatre_name="INOX National, Arcot Road",
        )
    except Exception as e:
        return {"theatre": "INOX National, Arcot Road", "source": "District", "matched": False, "show_count": 0, "error": str(e)}


def run_rakki(keyword: str, target_date: str) -> dict:
    try:
        return check_district_cinema(
            keyword=keyword,
            target_date=target_date,
            cinema_id="1042635",
            base_url="https://www.district.in/movies/rakki-rgb-laser-4k-ambattur-CD1042635",
            theatre_name="Rakki Cinemas, Ambattur",
        )
    except Exception as e:
        return {"theatre": "Rakki Cinemas, Ambattur", "source": "District", "matched": False, "show_count": 0, "error": str(e)}


@app.get("/sw.js")
def service_worker():
    js = """
self.addEventListener("push", function(event) {
  let data = { title: "Spiave BMS Test", body: "Show found!", url: self.location.origin };
  if (event.data) {
    try { data = Object.assign(data, event.data.json()); } catch (e) {}
  }
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      vibrate: [200, 100, 200],
      data: { url: data.url }
    })
  );
});

self.addEventListener("notificationclick", function(event) {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || self.location.origin;
  event.waitUntil(clients.openWindow(targetUrl));
});
"""
    return Response(content=js, media_type="application/javascript")


@app.post("/push/subscribe")
async def push_subscribe(request: Request):
    body = await request.json()
    if not body or not body.get("endpoint"):
        raise HTTPException(status_code=400, detail="Invalid push subscription")
    WEB_PUSH_SUBS.add(json.dumps(body, sort_keys=True))
    return {"ok": True, "subscribers": len(WEB_PUSH_SUBS)}


@app.post("/scan")
async def manual_scan(request: Request):
    body = await request.json()
    keyword = str(body.get("keyword") or DEFAULT_KEYWORD).strip()
    target_date = str(body.get("date") or DEFAULT_DATE).strip()
    if not keyword:
        raise HTTPException(status_code=400, detail="Keyword cannot be empty")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", target_date):
        raise HTTPException(status_code=400, detail="Date must be YYYY-MM-DD")

    with ThreadPoolExecutor(max_workers=3) as executor:
        f_inox = executor.submit(run_inox, keyword, target_date)
        f_rakki = executor.submit(run_rakki, keyword, target_date)
        f_bms = executor.submit(check_bms_group_sequential, keyword, target_date)
        results = [f_inox.result(), f_rakki.result()] + f_bms.result()

    notifications = []
    for item in results:
        if item.get("matched"):
            source = item.get("source", "Unknown")
            count = item.get("show_count", 1)
            push_res = broadcast_web_push(
                title=f"🚨 {keyword} OPEN at {item['theatre']}",
                body=f"Source: {source} • {target_date} ({count} show{'s' if count != 1 else ''}) • Tap to book",
                url=item.get("primary_url") or "https://in.bookmyshow.com",
            )
            notifications.append({"theatre": item["theatre"], "source": source, "push": push_res})

    return {
        "keyword": keyword,
        "date": target_date,
        "checked_at": datetime.now(IST).strftime("%I:%M:%S %p IST"),
        "web_subscribers": len(WEB_PUSH_SUBS),
        "results": results,
        "notifications_sent": notifications,
    }


@app.get("/", response_class=HTMLResponse)
def test_dashboard():
    html = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Spiave Isolated BMS Test Lab</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
    body {
      background: #0b1120;
      color: #f8fafc;
      min-height: 100vh;
      display: flex;
      justify-content: center;
      align-items: center;
      padding: 20px;
    }
    .card {
      width: 100%;
      max-width: 560px;
      background: #111827;
      border: 1px solid #334155;
      border-radius: 18px;
      padding: 24px;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.5);
    }
    .top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 18px;
    }
    h1 { font-size: 20px; font-weight: 800; }
    .tag {
      font-size: 11px;
      font-weight: 700;
      background: rgba(59, 130, 246, 0.2);
      color: #93c5fd;
      border: 1px solid rgba(59, 130, 246, 0.5);
      padding: 4px 10px;
      border-radius: 999px;
    }
    .controls {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      margin-bottom: 14px;
    }
    label {
      display: block;
      font-size: 11px;
      color: #94a3b8;
      margin-bottom: 5px;
      text-transform: uppercase;
      letter-spacing: 0.6px;
    }
    input {
      width: 100%;
      padding: 10px 12px;
      border-radius: 10px;
      border: 1px solid #334155;
      background: #0f172a;
      color: #ffffff;
      font-size: 14px;
    }
    .actions {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      margin-bottom: 18px;
    }
    button {
      padding: 12px;
      border-radius: 10px;
      border: none;
      font-size: 13px;
      font-weight: 700;
      cursor: pointer;
    }
    .btn-web {
      background: #10b981;
      color: #022c22;
    }
    .btn-scan {
      background: #3b82f6;
      color: #ffffff;
    }
    button:disabled { opacity: 0.5; cursor: not-allowed; }
    .list {
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .row {
      background: #0f172a;
      border: 1px solid #1e293b;
      border-radius: 12px;
      padding: 14px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
    }
    .row h3 { font-size: 15px; margin-bottom: 4px; }
    .meta { font-size: 12px; color: #cbd5e1; }
    .note { font-size: 11px; color: #94a3b8; margin-top: 3px; }
    .pill {
      padding: 6px 11px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 700;
      white-space: nowrap;
      text-decoration: none;
    }
    .pill-open { background: rgba(239, 68, 68, 0.25); color: #fecaca; border: 1px solid #ef4444; }
    .pill-wait { background: #1e293b; color: #e2e8f0; border: 1px solid #334155; }
    .pill-err { background: rgba(245, 158, 11, 0.25); color: #fde68a; border: 1px solid #f59e0b; }
    .src-bms { color: #34d399; font-weight: 700; }
    .src-seats { color: #fbbf24; font-weight: 700; }
    .src-dist { color: #60a5fa; font-weight: 700; }
    .footer {
      margin-top: 16px;
      padding-top: 12px;
      border-top: 1px solid #1e293b;
      font-size: 12px;
      color: #94a3b8;
      display: flex;
      justify-content: space-between;
    }
  </style>
</head>
<body>
  <div class="card">
    <div class="top">
      <h1>🧪 BMS Test Sandbox</h1>
      <span class="tag">WEB ONLY • NO TELEGRAM</span>
    </div>

    <div class="controls">
      <div>
        <label for="kw">Movie Keyword</label>
        <input id="kw" type="text" value="__DEFAULT_KEYWORD__" />
      </div>
      <div>
        <label for="dt">Show Date (YYYY-MM-DD)</label>
        <input id="dt" type="text" value="__DEFAULT_DATE__" />
      </div>
    </div>

    <div class="actions">
      <button class="btn-web" id="push-btn" onclick="enablePush(false)">🔔 Enable Web Alerts</button>
      <button class="btn-scan" id="scan-btn" onclick="scanNow()">🔍 Scan Me</button>
    </div>

    <div class="list" id="results">
      <div class="row">
        <div>
          <h3>Ready to test</h3>
          <div class="meta">Enable Web Alerts, then click Scan Me.</div>
        </div>
        <span class="pill pill-wait">IDLE</span>
      </div>
    </div>

    <div class="footer">
      <span id="status-time">Last scan: never</span>
      <span id="sub-status">Push: checking...</span>
    </div>
  </div>

  <script>
    const VAPID_PUBLIC_KEY = "__VAPID_PUBLIC_KEY__";

    function urlBase64ToUint8Array(base64String) {
      const padding = "=".repeat((4 - base64String.length % 4) % 4);
      const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
      const rawData = window.atob(base64);
      const outputArray = new Uint8Array(rawData.length);
      for (let i = 0; i < rawData.length; ++i) {
        outputArray[i] = rawData.charCodeAt(i);
      }
      return outputArray;
    }

    async function enablePush(silent) {
      const btn = document.getElementById("push-btn");
      const subEl = document.getElementById("sub-status");
      if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
        if (!silent) alert("Web Push is not supported in this browser.");
        subEl.textContent = "Push: unsupported";
        return;
      }
      if (!VAPID_PUBLIC_KEY) {
        if (!silent) alert("Add VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY in Render Environment.");
        subEl.textContent = "Push: VAPID missing";
        return;
      }
      try {
        if (!silent) {
          const perm = await Notification.requestPermission();
          if (perm !== "granted") {
            btn.textContent = "🔕 Permission Denied";
            subEl.textContent = "Push: blocked";
            return;
          }
        } else if (Notification.permission !== "granted") {
          subEl.textContent = "Push: not enabled";
          return;
        }
        const reg = await navigator.serviceWorker.register("/sw.js");
        await navigator.serviceWorker.ready;
        let sub = await reg.pushManager.getSubscription();
        if (!sub) {
          sub = await reg.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey: urlBase64ToUint8Array(VAPID_PUBLIC_KEY)
          });
        }
        const res = await fetch("/push/subscribe", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(sub)
        });
        if (res.ok) {
          btn.textContent = "✅ Web Alerts Ready";
          subEl.textContent = "Push: connected";
        }
      } catch (e) {
        if (!silent) alert("Push error: " + e.message);
        subEl.textContent = "Push: error";
      }
    }

    async function scanNow() {
      const btn = document.getElementById("scan-btn");
      const kw = document.getElementById("kw").value.trim();
      const dt = document.getElementById("dt").value.trim();
      btn.disabled = true;
      btn.textContent = "Scanning...";
      try {
        const res = await fetch("/scan", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ keyword: kw, date: dt })
        });
        const data = await res.json();
        if (!res.ok) {
          alert(data.detail || "Scan failed");
          return;
        }
        render(data);
      } catch (e) {
        alert("Request error: " + e.message);
      } finally {
        btn.disabled = false;
        btn.textContent = "🔍 Scan Me";
      }
    }

    function sourceClass(src) {
      if (src === "BookMyShow") return "src-bms";
      if (src === "Seats.movie") return "src-seats";
      return "src-dist";
    }

    function render(data) {
      const box = document.getElementById("results");
      box.innerHTML = data.results.map(item => {
        const srcCls = sourceClass(item.source || "");
        let pill = `<span class="pill pill-wait">NOT OPEN</span>`;
        if (item.error) {
          pill = `<span class="pill pill-err">⚠️ ERROR</span>`;
        } else if (item.matched) {
          pill = `<a class="pill pill-open" href="${item.primary_url || '#'}" target="_blank">🚨 BOOK (${item.show_count})</a>`;
        }
        return `
          <div class="row">
            <div>
              <h3>${item.theatre}</h3>
              <div class="meta">Source: <span class="${srcCls}">${item.source}</span> • ${data.date}</div>
              <div class="note">${item.error ? item.error : (item.note || "")}</div>
            </div>
            ${pill}
          </div>
        `;
      }).join("");
      document.getElementById("status-time").textContent = "Last scan: " + data.checked_at;
    }

    enablePush(true);
  </script>
</body>
</html>"""
    html = (
        html.replace("__VAPID_PUBLIC_KEY__", VAPID_PUBLIC_KEY)
        .replace("__DEFAULT_KEYWORD__", DEFAULT_KEYWORD)
        .replace("__DEFAULT_DATE__", DEFAULT_DATE)
    )
    return HTMLResponse(content=html)