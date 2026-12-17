import json
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import requests

API_URL = (
    "https://energy.uz.gov.ua/api/outages/search"
    "?type=all&region_id=4"
    "&city=%D0%BC.+%D0%9B%D1%8C%D0%B2%D1%96%D0%B2"
    "&street=%D0%A0%D0%BE%D0%BA%D1%81%D0%BE%D0%BB%D0%B0%D0%BD%D0%B8"
    "&house=%D0%91%2F%D0%9D"
)
ADDRESS = "м. Львів, вул. Роксолани, Б/Н"
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
STATE_FILE = "state.json"

KYIV_TZ = ZoneInfo("Europe/Kyiv")
WEEKDAYS_EN = [
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"
]
DAYS_UA = {
    "monday": "Понеділок",
    "tuesday": "Вівторок",
    "wednesday": "Середа",
    "thursday": "Четвер",
    "friday": "П'ятниця",
    "saturday": "Субота",
    "sunday": "Неділя",
}

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return None

def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

def format_time(iso_str):
    if not iso_str:
        return "невідомо"
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    return dt.astimezone(KYIV_TZ).strftime("%d.%m.%Y %H:%M")

def send_telegram(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
    }
    resp = requests.post(url, json=payload, timeout=15)
    resp.raise_for_status()

def fetch_data(retries=3, delay=5):
    headers = {"User-Agent": "Mozilla/5.0"}
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(API_URL, headers=headers, timeout=15)
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as e:
            print(f"Спроба {attempt}/{retries} не вдалася: {e}")
            if attempt < retries:
                time.sleep(delay)
    return None

def check_outages():
    data = fetch_data()
    if data is None:
        print("Сервер energy.uz.gov.ua тимчасово недоступний. Пропускаємо цей цикл.")
        return

    queues = data.get("queues", [])
    if not queues:
        print("Черги не знайдено.")
        return

    queue = queues[0]
    now_kyiv = datetime.now(KYIV_TZ)
    today_str = now_kyiv.strftime("%d.%m.%Y")
    today_en = WEEKDAYS_EN[now_kyiv.weekday()]
    today_ua = DAYS_UA[today_en]

    full_schedule = queue.get("schedule") or {}
    today_hours = full_schedule.get(today_en, [])

    current_state = {
        "date": today_str,
        "number": queue.get("number"),
        "hours": today_hours,
    }

    old_state = load_state()

    if old_state != current_state:
        is_updated = bool(old_state and old_state.get("date") == today_str)
        timestamp = format_time(queue.get("updated_at") or queue.get("created_at"))

        if is_updated:
            header = "🔄 <b>Оновлено графік відключень</b>"
            time_line = f"🕒 Оновлено: {timestamp}"
        else:
            header = "⚡️ <b>Створено графік відключень</b>"
            time_line = f"🕒 Створено: {timestamp}"

        lines = [
            header,
            time_line,
            "",
            f"🔢 <b>Черга:</b> {current_state['number']}",
            f"📍 <b>Адреса:</b> {ADDRESS}",
            "",
            f"📅 <b>Графік на {today_str} ({today_ua}):</b>",
        ]

        if today_hours:
            for slot in today_hours:
                lines.append(f"🔴 <code>{slot}</code>")
        else:
            lines.append("🟢 Відключення не заплановані")

        send_telegram("\n".join(lines))
        save_state(current_state)
        print("Знайдено зміни на сьогодні, сповіщення надіслано.")
    else:
        print("Змін на сьогодні немає.")

if __name__ == "__main__":
    check_outages()