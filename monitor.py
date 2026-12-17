import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo
import requests

# Налаштування (краще передавати через змінні середовища)
API_URL = (
    "https://energy.uz.gov.ua/api/outages/search"
    "?type=all&region_id=4"
    "&city=%D0%BC.+%D0%9B%D1%8C%D0%B2%D1%96%D0%B2"
    "&street=%D0%A0%D0%BE%D0%BA%D1%81%D0%BE%D0%BB%D0%B0%D0%BD%D0%B8"
    "&house=%D0%91%2F%D0%9D"
)
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
STATE_FILE = "state.json"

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
    kyiv_dt = dt.astimezone(ZoneInfo("Europe/Kyiv"))
    return kyiv_dt.strftime("%d.%m.%Y %H:%M")

def send_telegram(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
    }
    resp = requests.post(url, json=payload, timeout=15)
    resp.raise_for_status()

def check_outages():
    headers = {"User-Agent": "Mozilla/5.0"}
    resp = requests.get(API_URL, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()

    queues = data.get("queues", [])
    if not queues:
        return

    queue = queues[0]
    current_state = {
        "number": queue.get("number"),
        "updated_at": queue.get("updated_at"),
        "schedule": queue.get("schedule", {}),
    }

    old_state = load_state()

    # Якщо стан змінився (оновився час або сам графік)
    if old_state != current_state:
        action = "Оновлено графік відключень" if old_state else "Створено графік відключень"
        lines = [
            f"⚡️ <b>{action}</b>",
            f"Черга: <b>{current_state['number']}</b>",
            f"Оновлено: {format_time(current_state['updated_at'])}\n",
        ]

        schedule = current_state["schedule"]
        if schedule:
            for day_en, hours in schedule.items():
                day_ua = DAYS_UA.get(day_en.lower(), day_en)
                hours_str = ", ".join(hours) if hours else "відключень немає"
                lines.append(f"• <b>{day_ua}:</b> {hours_str}")
        else:
            lines.append("✅ Відключення не заплановані")

        send_telegram("\n".join(lines))
        save_state(current_state)
        print("Знайдено зміни, сповіщення надіслано.")
    else:
        print("Змін немає.")

if __name__ == "__main__":
    check_outages()