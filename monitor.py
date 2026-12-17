import json
import os
import random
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
PROXY_API_URL = (
    "https://api.proxyscrape.com/v4/free-proxy-list/get"
    "?request=display_proxies&proxy_format=protocolipport&format=text&country=ua&protocol=all"
)
ADDRESS = "м. Львів, вул. Роксолани, Б/Н"
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID")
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
    return {}

def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

def format_time(iso_str):
    if not iso_str:
        return "невідомо"
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    return dt.astimezone(KYIV_TZ).strftime("%d.%m.%Y %H:%M")

def send_telegram(chat_id, text, silent=False):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_notification": silent,
    }
    resp = requests.post(url, json=payload, timeout=15)
    resp.raise_for_status()
    return resp.json()["result"]["message_id"]

def update_status_message(state, status_text):
    now_str = datetime.now(KYIV_TZ).strftime("%d.%m.%Y %H:%M")
    text = (
        f"🤖 <b>Статус моніторингу</b>\n"
        f"🕒 Остання перевірка: <code>{now_str}</code>\n"
        f"📊 Стан: {status_text}"
    )

    msg_id = state.get("status_message_id")
    if msg_id:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/editMessageText"
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "message_id": msg_id,
            "text": text,
            "parse_mode": "HTML",
        }
        resp = requests.post(url, json=payload, timeout=15)
        if resp.ok:
            return False

    # Якщо повідомлення ще немає — надсилаємо тихо і закріплюємо
    new_msg_id = send_telegram(TELEGRAM_CHAT_ID, text, silent=True)
    requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/pinChatMessage",
        json={
            "chat_id": TELEGRAM_CHAT_ID,
            "message_id": new_msg_id,
            "disable_notification": True,
        },
        timeout=15,
    )
    state["status_message_id"] = new_msg_id
    return True

def get_ua_proxies():
    try:
        resp = requests.get(PROXY_API_URL, timeout=10)
        resp.raise_for_status()
        proxies = [line.strip() for line in resp.text.splitlines() if line.strip()]
        random.shuffle(proxies)
        return proxies
    except requests.RequestException as e:
        print(f"Не вдалося отримати список проксі: {e}")
        return []

def fetch_data(max_proxies=15):
    headers = {"User-Agent": "Mozilla/5.0"}
    proxies_list = get_ua_proxies()
    print(f"Знайдено {len(proxies_list)} UA-проксі. Пробуємо підключитися...")

    for proxy in proxies_list[:max_proxies]:
        proxies = {"http": proxy, "https": proxy}
        try:
            resp = requests.get(API_URL, headers=headers, proxies=proxies, timeout=8)
            resp.raise_for_status()
            print(f"Успішно через проксі: {proxy}")
            return resp.json()
        except requests.RequestException:
            continue

    return None

def check_outages():
    state = load_state()
    state_changed = False

    data = fetch_data()
    if data is None:
        print("Не вдалося отримати дані через жоден із проксі.")
        if update_status_message(state, "🟡 Проксі не відповіли (пропуск циклу)"):
            save_state(state)
        return

    queues = data.get("queues", [])
    if not queues:
        print("Черги не знайдено.")
        if update_status_message(state, "⚠️ API не повернуло черги"):
            save_state(state)
        return

    queue = queues[0]
    now_kyiv = datetime.now(KYIV_TZ)
    today_str = now_kyiv.strftime("%d.%m.%Y")
    today_en = WEEKDAYS_EN[now_kyiv.weekday()]
    today_ua = DAYS_UA[today_en]

    full_schedule = queue.get("schedule") or {}
    today_hours = full_schedule.get(today_en, [])

    current_schedule = {
        "date": today_str,
        "number": queue.get("number"),
        "hours": today_hours,
    }

    old_schedule = {
        "date": state.get("date"),
        "number": state.get("number"),
        "hours": state.get("hours"),
    }

    if old_schedule != current_schedule:
        is_updated = bool(state.get("date") == today_str)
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
            f"🔢 <b>Черга:</b> {current_schedule['number']}",
            f"📍 <b>Адреса:</b> {ADDRESS}",
            "",
            f"📅 <b>Графік на {today_str} ({today_ua}):</b>",
        ]

        if today_hours:
            for slot in today_hours:
                lines.append(f"🔴 <code>{slot}</code>")
        else:
            lines.append("🟢 Відключення не заплановані")

        send_telegram(TELEGRAM_CHAT_ID, "\n".join(lines))
        state.update(current_schedule)
        state_changed = True
        status_text = "⚡️ Знайдено зміни, надіслано в канал"
        print("Знайдено зміни на сьогодні, сповіщення надіслано.")
    else:
        status_text = "🟢 Змін немає"
        print("Змін на сьогодні немає.")

    if update_status_message(state, status_text):
        state_changed = True

    if state_changed:
        save_state(state)

if __name__ == "__main__":
    check_outages()
