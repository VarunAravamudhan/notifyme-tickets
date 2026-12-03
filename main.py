import os
import re
import requests
from fastapi import FastAPI

app = FastAPI()

BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
UPSTASH_URL = os.getenv("UPSTASH_REDIS_REST_URL")
UPSTASH_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN")
TARGET_KEYWORD = os.getenv("TARGET_KEYWORD", "DOOMSDAY")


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


def send_telegram(message: str):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    requests.post(
        url,
        json={
            "chat_id": CHAT_ID,
            "text": message,
            "parse_mode": "Markdown",
            "disable_web_page_preview": True,
        },
        timeout=10,
    )


def check_inox_arcot() -> dict:
    url = "https://api3.pvrcinemas.com/api/v1/booking/content/cinemas"
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer ",
        "chain": "PVR",
        "city": "Chennai",
        "country": "INDIA",
        "appVersion": "1.0",
        "platform": "WEBSITE",
        "flow": "PVRINOX",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    payload = {"city": "Chennai", "lat": "13.0489", "lng": "80.1762", "text": ""}
    res = requests.post(url, json=payload, headers=headers, timeout=15).json()

    movies = []
    for cinema in res.get("output", {}).get("c", []):
        if str(cinema.get("theatreId")) == "28":
            movies = [m.get("n", "") for m in cinema.get("movieRes", [])]
            break

    return {
        "id": "inox_arcot",
        "theatre": "INOX National, Arcot Road",
        "movies": movies,
        "links": (
            "• [PVR INOX Official](https://www.pvrcinemas.com/cinemasessions/Chennai/INOX-National,Virugambakkam-Chennai/28)\n"
            "• [BookMyShow](https://in.bookmyshow.com/cinemas/chennai/inox-national-arcot-road/buytickets/FMCN/)\n"
            "• [District](https://www.district.in/movies/inox-national-virugambakkam-chennai-CD1020773)"
        ),
    }


def check_rakki_ambattur() -> dict:
    url = "https://www.district.in/movies/rakki-rgb-laser-4k-ambattur-CD1042635"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    html = requests.get(url, headers=headers, timeout=15).text
    found = [TARGET_KEYWORD] if TARGET_KEYWORD.lower() in html.lower() else []

    return {
        "id": "rakki_ambattur",
        "theatre": "Rakki Cinemas, Ambattur",
        "movies": found,
        "links": (
            "• [District by Zomato](https://www.district.in/movies/rakki-rgb-laser-4k-ambattur-CD1042635)\n"
            "• [Rakki Official](https://rakkicinemas.com/)"
        ),
    }


CHECKERS = [
    check_inox_arcot,
    check_rakki_ambattur,
]


@app.get("/")
def home():
    return {"status": "running", "tracking": TARGET_KEYWORD}


@app.get("/check")
def run_checks():
    results = []
    for checker in CHECKERS:
        try:
            data = checker()
            matched = [m for m in data["movies"] if TARGET_KEYWORD.lower() in m.lower()]
            state_key = f"alerted:{data['id']}:{TARGET_KEYWORD.lower()}"

            if matched and not already_alerted(state_key):
                msg = (
                    f"🚨 *BOOKINGS OPEN!* 🚨\n\n"
                    f"🎬 *Movie:* {matched[0]}\n"
                    f"📍 *Theatre:* {data['theatre']}\n\n"
                    f"🎟️ *Book Instantly:*\n{data['links']}"
                )
                send_telegram(msg)
                mark_alerted(state_key)
                results.append({"theatre": data["theatre"], "status": "ALERT_SENT"})
            else:
                results.append({"theatre": data["theatre"], "status": "CHECKED", "matched": bool(matched)})
        except Exception as e:
            results.append({"checker": checker.__name__, "error": str(e)})

    return {"keyword": TARGET_KEYWORD, "results": results}