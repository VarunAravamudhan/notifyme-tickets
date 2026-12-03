import json
import os
import re
import requests
from fastapi import FastAPI

app = FastAPI()

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
CHAT_ID = (os.getenv("CHAT_ID") or "").strip()
UPSTASH_URL = (os.getenv("UPSTASH_REDIS_REST_URL") or "").strip()
UPSTASH_TOKEN = (os.getenv("UPSTASH_REDIS_REST_TOKEN") or "").strip()
TARGET_KEYWORD = (os.getenv("TARGET_KEYWORD") or "DOOMSDAY").strip()


def already_alerted(key: str) -> bool:
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return False
    res = requests.get(
        f"{UPSTASH_URL}/get/{key}",
        headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
        timeout=10,
    ).json()
    return res.get("result") == "1"


def mark_alerted(key: str):
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return
    requests.get(
        f"{UPSTASH_URL}/set/{key}/1",
        headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
        timeout=10,
    )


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


def check_district_cinema(cinema_id: str, url: str, theatre_name: str, links: str) -> dict:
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

    # Search ONLY inside this specific cinema's active session data (ignores SEO footer!)
    session_blob = json.dumps(cinema_sessions)
    matched = TARGET_KEYWORD.lower() in session_blob.lower()

    return {
        "id": f"district_{cinema_id}",
        "theatre": theatre_name,
        "matched": matched,
        "links": links,
    }


def check_inox_arcot() -> dict:
    return check_district_cinema(
        cinema_id="1020773",
        url="https://www.district.in/movies/inox-national-virugambakkam-chennai-CD1020773",
        theatre_name="INOX National, Arcot Road",
        links=(
            "• [District by Zomato](https://www.district.in/movies/inox-national-virugambakkam-chennai-CD1020773)\n"
            "• [PVR INOX Official](https://www.pvrcinemas.com/cinemasessions/Chennai/INOX-National,Virugambakkam-Chennai/28)\n"
            "• [BookMyShow](https://in.bookmyshow.com/cinemas/chennai/inox-national-arcot-road/buytickets/FMCN/)"
        ),
    )


def check_rakki_ambattur() -> dict:
    return check_district_cinema(
        cinema_id="1042635",
        url="https://www.district.in/movies/rakki-rgb-laser-4k-ambattur-CD1042635",
        theatre_name="Rakki Cinemas, Ambattur",
        links=(
            "• [District by Zomato](https://www.district.in/movies/rakki-rgb-laser-4k-ambattur-CD1042635)\n"
            "• [Rakki Official](https://rakkicinemas.com/)"
        ),
    )


CHECKERS = [
    check_inox_arcot,
    check_rakki_ambattur,
]


@app.get("/")
def home():
    return {"status": "running", "tracking": TARGET_KEYWORD}


@app.get("/test-telegram")
def test_telegram():
    resp = send_telegram("✅ *Test Alert:* Your Spiave Ticket Tracker is connected to Telegram!")
    return {"telegram_response": resp}


@app.get("/reset")
def reset_state():
    clear_alerted(f"alerted:district_1020773:{TARGET_KEYWORD.lower()}")
    clear_alerted(f"alerted:district_1042635:{TARGET_KEYWORD.lower()}")
    clear_alerted(f"alerted:rakki_ambattur:{TARGET_KEYWORD.lower()}")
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
                    results.append({"theatre": data["theatre"], "status": "ALERT_SENT"})
                else:
                    results.append({"theatre": data["theatre"], "status": "TELEGRAM_FAILED", "detail": tg_resp})
            else:
                results.append({"theatre": data["theatre"], "status": "CHECKED", "matched": data["matched"]})
        except Exception as e:
            results.append({"checker": checker.__name__, "error": str(e)})

    return {"keyword": TARGET_KEYWORD, "results": results}