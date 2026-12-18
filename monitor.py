import json
import os
import random
import time as time_module
from datetime import datetime, time, timedelta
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
    return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def telegram_post(endpoint, payload, retries=3):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{endpoint}"
    for attempt in range(1, retries + 1):
        try:
            return requests.post(url, json=payload, timeout=15)
        except requests.RequestException as e:
            print(f"Помилка з'єднання з Telegram ({endpoint}, спроба {attempt}/{retries}): {e}")
            if attempt < retries:
                time_module.sleep(2)
    return None


def send_telegram(chat_id, text, silent=False):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_notification": silent,
    }
    resp = telegram_post("sendMessage", payload)
    if resp is None:
        raise RuntimeError("Не вдалося підключитися до Telegram API після 3 спроб")
    resp.raise_for_status()
    return resp.json()["result"]["message_id"]


def update_status_message(state, status_emoji, status_short):
    now_str = datetime.now(KYIV_TZ).strftime("%d.%m %H:%M")
    text = f"{status_emoji} <b>{now_str}</b> • {status_short}"

    msg_id = state.get("status_message_id")
    if msg_id:
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "message_id": msg_id,
            "text": text,
            "parse_mode": "HTML",
        }
        resp = telegram_post("editMessageText", payload)
        if resp is None:
            # Тимчасовий збій мережі — не падаємо і не створюємо дубль закріпу
            return False
        if resp.ok or "message is not modified" in resp.text:
            return False
        if resp.status_code != 400:
            print(f"Не вдалося оновити статус ({resp.status_code}): {resp.text}")
            return False

    # Створюємо і закріплюємо нове повідомлення лише якщо його ще немає або воно було видалене (400)
    try:
        new_msg_id = send_telegram(TELEGRAM_CHAT_ID, text, silent=True)
        telegram_post(
            "pinChatMessage",
            {
                "chat_id": TELEGRAM_CHAT_ID,
                "message_id": new_msg_id,
                "disable_notification": True,
            },
        )
        state["status_message_id"] = new_msg_id
        return True
    except Exception as e:
        print(f"Не вдалося створити статусне повідомлення: {e}")
        return False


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


def parse_slot_times(date_obj, slot_str):
    """Перетворює рядок слоту (напр. '14:00-17:30' або '23:00-00:00') у два datetime."""
    try:
        start_s, end_s = [s.strip() for s in slot_str.split("-")]
        sh, sm = map(int, start_s.split(":"))
        eh, em = map(int, end_s.split(":"))

        start_dt = datetime.combine(date_obj, time(sh, sm), tzinfo=KYIV_TZ)
        if eh == 24 or (eh == 0 and em == 0):
            end_dt = datetime.combine(
                date_obj + timedelta(days=1), time(0, 0), tzinfo=KYIV_TZ
            )
        else:
            end_dt = datetime.combine(date_obj, time(eh, em), tzinfo=KYIV_TZ)
            if end_dt <= start_dt:
                end_dt += timedelta(days=1)

        return start_dt, end_dt
    except Exception as e:
        print(f"Помилка парсингу слоту '{slot_str}': {e}")
        return None, None


def check_15min_alerts(state, now_kyiv):
    """
    Перевіряє збережені графіки і надсилає попередження за ~15 хв до події.
    Працює навіть якщо в цьому циклі не відповіли проксі.
    """
    schedules = state.get("schedules", {})
    if not schedules and state.get("date") and state.get("hours") is not None:
        schedules = {state["date"]: state["hours"]}

    sent_alerts = state.get("sent_alerts", [])
    changed = False

    for d_offset in (-1, 0, 1):
        check_date = now_kyiv.date() + timedelta(days=d_offset)
        date_str = check_date.strftime("%d.%m.%Y")
        slots = schedules.get(date_str, [])

        for slot in slots:
            start_dt, end_dt = parse_slot_times(check_date, slot)
            if not start_dt or not end_dt:
                continue

            # За ~15 хв до вимкнення
            mins_to_off = (start_dt - now_kyiv).total_seconds() / 60
            off_key = f"off_{start_dt.strftime('%Y-%m-%d_%H:%M')}"
            if 5 <= mins_to_off <= 18 and off_key not in sent_alerts:
                t_str = start_dt.strftime("%H:%M")
                msg = (
                    f"⚠️ <b>Через ~15 хв планове вимкнення світла</b> (о <code>{t_str}</code>)\n"
                    f"🔴 Слот: <code>{slot}</code>"
                )
                try:
                    send_telegram(TELEGRAM_CHAT_ID, msg)
                    sent_alerts.append(off_key)
                    changed = True
                    print(f"Надіслано попередження про вимкнення: {off_key}")
                except Exception as e:
                    print(f"Не вдалося надіслати попередження про вимкнення: {e}")

            # За ~15 хв до увімкнення
            mins_to_on = (end_dt - now_kyiv).total_seconds() / 60
            on_key = f"on_{end_dt.strftime('%Y-%m-%d_%H:%M')}"
            if 5 <= mins_to_on <= 18 and on_key not in sent_alerts:
                t_str = end_dt.strftime("%H:%M")
                msg = f"💡 <b>Через ~15 хв планове увімкнення світла</b> (о <code>{t_str}</code>)"
                try:
                    send_telegram(TELEGRAM_CHAT_ID, msg)
                    sent_alerts.append(on_key)
                    changed = True
                    print(f"Надіслано попередження про увімкнення: {on_key}")
                except Exception as e:
                    print(f"Не вдалося надіслати попередження про увімкнення: {e}")

    if changed:
        state["sent_alerts"] = sent_alerts[-40:]

    return changed


def check_outages():
    state = load_state()
    state_changed = False
    now_kyiv = datetime.now(KYIV_TZ)

    data = fetch_data()
    if data is None:
        print("Не вдалося отримати дані через жоден із проксі.")
        if check_15min_alerts(state, now_kyiv):
            state_changed = True
        if update_status_message(state, "🟡", "Помилка підключення"):
            state_changed = True
        if state_changed:
            save_state(state)
        return

    queues = data.get("queues", [])
    if not queues:
        print("Черги не знайдено.")
        if check_15min_alerts(state, now_kyiv):
            state_changed = True
        if update_status_message(state, "⚠️", "Немає даних про графіки"):
            state_changed = True
        if state_changed:
            save_state(state)
        return

    queue = queues[0]
    full_schedule = queue.get("schedule") or {}

    # Зміщення на +1 годину: з 23:00 вже моніторимо графік наступного дня
    target_dt = now_kyiv + timedelta(hours=1)
    target_date_str = target_dt.strftime("%d.%m.%Y")
    target_en = WEEKDAYS_EN[target_dt.weekday()]
    target_ua = DAYS_UA[target_en]
    target_hours = full_schedule.get(target_en, [])

    # Також беремо поточний день, щоб о 23:00–00:00 не загубити 15-хв сповіщення сьогоднішнього вечора
    today_date_str = now_kyiv.strftime("%d.%m.%Y")
    today_en = WEEKDAYS_EN[now_kyiv.weekday()]
    today_hours = full_schedule.get(today_en, [])

    schedules = state.get("schedules", {})
    if not schedules and state.get("date") and state.get("hours") is not None:
        schedules[state["date"]] = state["hours"]

    is_known_day = target_date_str in schedules
    old_target_hours = schedules.get(target_date_str)

    if not is_known_day or old_target_hours != target_hours:
        if is_known_day:
            header = "🔄 <b>Оновлено графік відключень</b>"
        else:
            header = "⚡️ <b>Створено графік відключень</b>"

        lines = [
            header,
            "",
            f"📅 <b>Графік на {target_date_str} ({target_ua}):</b>",
        ]

        if target_hours:
            for slot in target_hours:
                lines.append(f"🔴 <code>{slot}</code>")
        else:
            lines.append("🟢 Відключення не заплановані")

        try:
            send_telegram(TELEGRAM_CHAT_ID, "\n".join(lines))
            schedules[target_date_str] = target_hours
            state_changed = True
            status_emoji, status_short = "⚡️", "Графік щойно оновлено"
            print(f"Надіслано графік на {target_date_str}.")
        except Exception as e:
            print(f"Не вдалося надіслати графік у Telegram (повторимо в наступному циклі): {e}")
            status_emoji, status_short = "🟡", "Помилка підключення"
    else:
        status_emoji, status_short = "ℹ️", "Без змін в графіку"
        print("Змін немає.")

    # Підтримуємо актуальним і сьогоднішній день для 15-хв попереджень о 23:00–00:00
    if today_date_str in schedules and schedules[today_date_str] != today_hours:
        schedules[today_date_str] = today_hours
        state_changed = True

    # Зберігаємо в state.json лише останні 3 дні
    keep_dates = {
        (now_kyiv.date() + timedelta(days=offset)).strftime("%d.%m.%Y")
        for offset in (-1, 0, 1)
    }
    cleaned_schedules = {k: v for k, v in schedules.items() if k in keep_dates}
    if cleaned_schedules != state.get("schedules"):
        state["schedules"] = cleaned_schedules
        state_changed = True

    # Перевіряємо нагадування за ~15 хв до вимкнення / увімкнення
    if check_15min_alerts(state, now_kyiv):
        state_changed = True

    if update_status_message(state, status_emoji, status_short):
        state_changed = True

    if state_changed:
        save_state(state)


if __name__ == "__main__":
    check_outages()
