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
STALE_THRESHOLD = timedelta(days=7)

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


def parse_iso_kyiv(iso_str):
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.astimezone(KYIV_TZ)
    except Exception:
        return None


def is_night_quiet_hours(now_kyiv=None):
    """Тихий режим без звуку сповіщень з 00:00 до 07:00 за Києвом."""
    dt = now_kyiv or datetime.now(KYIV_TZ)
    return 0 <= dt.hour < 7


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


def send_telegram(chat_id, text, silent=None):
    if silent is None:
        silent = is_night_quiet_hours()

    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_notification": bool(silent),
    }
    resp = telegram_post("sendMessage", payload)
    if resp is None:
        raise RuntimeError("Не вдалося підключитися до Telegram API після 3 спроб")
    resp.raise_for_status()
    return resp.json()["result"]["message_id"]


def edit_telegram(chat_id, message_id, text):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
    }
    return telegram_post("editMessageText", payload)


def delete_telegram(chat_id, message_id):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
    }
    return telegram_post("deleteMessage", payload)


def update_status_message(state, status_emoji, status_short):
    now_str = datetime.now(KYIV_TZ).strftime("%d.%m %H:%M")
    text = f"{status_emoji} <b>{now_str}</b> • {status_short}"

    msg_id = state.get("status_message_id")
    if msg_id:
        resp = edit_telegram(TELEGRAM_CHAT_ID, msg_id, text)
        if resp is None:
            return False
        if resp.ok or "message is not modified" in resp.text:
            return False
        if resp.status_code != 400:
            print(f"Не вдалося оновити статус ({resp.status_code}): {resp.text}")
            return False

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


def fetch_data(state, max_proxies=15):
    """Пробує спочатку збережений робочий проксі, а далі — випадкові зі списку."""
    headers = {"User-Agent": "Mozilla/5.0"}
    cached_proxy = state.get("last_good_proxy")

    if cached_proxy:
        try:
            resp = requests.get(
                API_URL,
                headers=headers,
                proxies={"http": cached_proxy, "https": cached_proxy},
                timeout=6,
            )
            resp.raise_for_status()
            print(f"Успішно через кешований проксі: {cached_proxy}")
            return resp.json(), False
        except requests.RequestException:
            print(f"Кешований проксі більше не відповідає: {cached_proxy}")

    proxies_list = [p for p in get_ua_proxies() if p != cached_proxy]
    print(f"Знайдено {len(proxies_list)} нових UA-проксі. Пробуємо підключитися...")

    for proxy in proxies_list[:max_proxies]:
        proxies = {"http": proxy, "https": proxy}
        try:
            resp = requests.get(API_URL, headers=headers, proxies=proxies, timeout=8)
            resp.raise_for_status()
            print(f"Успішно через новий проксі: {proxy}")
            proxy_changed = state.get("last_good_proxy") != proxy
            state["last_good_proxy"] = proxy
            return resp.json(), proxy_changed
        except requests.RequestException:
            continue

    return None, False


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


def get_slot_minutes(slot_str, ref_date=None):
    base_date = ref_date or datetime(2026, 1, 1).date()
    start_dt, end_dt = parse_slot_times(base_date, slot_str)
    if not start_dt or not end_dt:
        return 0
    return max(0, int((end_dt - start_dt).total_seconds() // 60))


def format_duration_short(minutes, signed=False):
    """Форматує хвилини компактно: 90 -> '1.5 год', 45 -> '45 хв', 120 -> '2 год'."""
    sign = ""
    if signed:
        if minutes > 0:
            sign = "+"
        elif minutes < 0:
            sign = "-"
    mins = abs(int(minutes))

    if mins == 0:
        return "0 год"
    if mins < 60:
        return f"{sign}{mins} хв"
    if mins % 60 == 0:
        return f"{sign}{mins // 60} год"
    if mins % 30 == 0:
        return f"{sign}{mins / 60:.1f} год"
    h, m = divmod(mins, 60)
    return f"{sign}{h} год {m} хв"


def build_live_pin_status(schedules, now_kyiv):
    """
    Повертає короткий живий статус світла для закріпленого повідомлення
    (щоб уміщався в один рядок на екрані телефона).
    """
    intervals = []
    for d_offset in (-1, 0, 1):
        d_obj = now_kyiv.date() + timedelta(days=d_offset)
        d_str = d_obj.strftime("%d.%m.%Y")
        for slot in schedules.get(d_str, []):
            start_dt, end_dt = parse_slot_times(d_obj, slot)
            if start_dt and end_dt:
                intervals.append((start_dt, end_dt))

    intervals.sort(key=lambda x: x[0])

    # Склеюємо суміжні слоти (на випадок 22:00-00:00 + 00:00-02:00), щоб показати реальний час увімкнення
    merged = []
    for s_dt, e_dt in intervals:
        if merged and s_dt <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e_dt))
        else:
            merged.append((s_dt, e_dt))

    # 1. Якщо прямо зараз триває планове відключення
    for s_dt, e_dt in merged:
        if s_dt <= now_kyiv < e_dt:
            return "🔴", f"Відключення (увімкн. о {e_dt.strftime('%H:%M')})"

    # 2. Шукаємо наступне вимкнення сьогодні або завтра
    for s_dt, _ in merged:
        if s_dt > now_kyiv:
            if s_dt.date() == now_kyiv.date():
                return "🟢", f"Світло є (вимкн. о {s_dt.strftime('%H:%M')})"
            if s_dt.date() == now_kyiv.date() + timedelta(days=1):
                return "🟢", f"Світло є (завтра о {s_dt.strftime('%H:%M')})"

    # 3. Більше відключень за відомими графіками немає
    today_str = now_kyiv.strftime("%d.%m.%Y")
    if today_str in schedules:
        if not schedules[today_str]:
            return "🟢", "Сьогодні без відключень"
        return "🟢", "Сьогодні більше без відключень"

    return "ℹ️", "Без змін в графіку"


def format_countdown_text(kind, step_mins, t_str, slot=None):
    if kind == "off":
        return (
            f"⚠️ <b>За ~{step_mins} хв планове вимкнення світла</b> (о <code>{t_str}</code>)\n"
            f"🔴 Слот: <code>{slot}</code>"
        )
    return f"💡 <b>За ~{step_mins} хв планове увімкнення світла</b> (о <code>{t_str}</code>)"


def get_countdown_step(mins_left):
    """Визначає крок зворотного відліку для 5-хвилинного інтервалу перевірок."""
    if 12.5 < mins_left <= 18.0:
        return 15
    if 7.5 < mins_left <= 12.5:
        return 10
    if 2.0 < mins_left <= 7.5:
        return 5
    return None


def check_emergency(state, data, now_kyiv):
    """Перевіряє введення або скасування екстрених/аварійних відключень."""
    queue = (data.get("queues") or [{}])[0]
    is_emergency = bool(
        data.get("region_emergency")
        or data.get("status") == "emergency"
        or data.get("queue_status") == "emergency"
        or queue.get("outage_type") == "emergency"
    )
    prev_emergency = bool(state.get("region_emergency", False))

    if is_emergency == prev_emergency:
        return False

    if is_emergency:
        msg = (
            "🚨 <b>У регіоні введено екстрені / аварійні відключення!</b>\n"
            "⚠️ Планові графіки тимчасово не діють."
        )
    else:
        msg = (
            "✅ <b>Екстрені відключення скасовано</b>\n"
            "📅 Повернення до планових графіків."
        )

    try:
        send_telegram(TELEGRAM_CHAT_ID, msg, silent=is_night_quiet_hours(now_kyiv))
        state["region_emergency"] = is_emergency
        print(f"Зміна статусу екстрених відключень: {is_emergency}")
        return True
    except Exception as e:
        print(f"Не вдалося надіслати сповіщення про екстрені відключення: {e}")
        return False


def clear_active_alerts(state):
    """Видаляє всі активні таймери зворотного відліку (наприклад, коли графік визнано застарілим)."""
    active_alerts = state.get("active_alerts", {})
    if not active_alerts:
        return False

    changed = False
    for key, info in list(active_alerts.items()):
        msg_id = info.get("message_id")
        resp = delete_telegram(TELEGRAM_CHAT_ID, msg_id)
        if resp is not None and (resp.ok or resp.status_code == 400):
            del active_alerts[key]
            changed = True
            print(f"Видалено неактуальне попередження: {key}")

    if changed:
        state["active_alerts"] = active_alerts
    return changed


def process_countdown_alerts(state, now_kyiv):
    """
    Керує життєвим циклом попереджень перед вимкненням/увімкненням:
    створює за ~15 хв -> оновлює на 'за ~10 хв' -> оновлює на 'за ~5 хв' -> видаляє.
    Також видаляє активне попередження, якщо графік щойно змінили й подію скасували.
    """
    if state.get("region_emergency") or state.get("stale_notified_for"):
        return False

    schedules = state.get("schedules", {})
    if not schedules and state.get("date") and state.get("hours") is not None:
        schedules = {state["date"]: state["hours"]}

    active_alerts = state.get("active_alerts", {})
    sent_alerts = state.get("sent_alerts", [])
    changed = False

    # 1. Збираємо всі актуальні події за вчора / сьогодні / завтра
    upcoming_events = {}
    for d_offset in (-1, 0, 1):
        check_date = now_kyiv.date() + timedelta(days=d_offset)
        date_str = check_date.strftime("%d.%m.%Y")
        slots = schedules.get(date_str, [])

        for slot in slots:
            start_dt, end_dt = parse_slot_times(check_date, slot)
            if not start_dt or not end_dt:
                continue

            off_key = f"off_{start_dt.strftime('%Y-%m-%d_%H:%M')}"
            upcoming_events[off_key] = {
                "kind": "off",
                "dt": start_dt,
                "t_str": start_dt.strftime("%H:%M"),
                "slot": slot,
            }

            on_key = f"on_{end_dt.strftime('%Y-%m-%d_%H:%M')}"
            upcoming_events[on_key] = {
                "kind": "on",
                "dt": end_dt,
                "t_str": end_dt.strftime("%H:%M"),
                "slot": slot,
            }

    # 2. Оновлюємо або видаляємо вже надіслані активні попередження
    for key, info in list(active_alerts.items()):
        msg_id = info.get("message_id")
        event = upcoming_events.get(key)

        if event is None:
            resp = delete_telegram(TELEGRAM_CHAT_ID, msg_id)
            if resp is not None and (resp.ok or resp.status_code == 400):
                del active_alerts[key]
                changed = True
                print(f"Видалено попередження скасованої події: {key}")
            continue

        mins_left = (event["dt"] - now_kyiv).total_seconds() / 60
        step = get_countdown_step(mins_left)

        if step is None and mins_left <= 2.0:
            resp = delete_telegram(TELEGRAM_CHAT_ID, msg_id)
            if resp is not None:
                if resp.ok or resp.status_code == 400:
                    del active_alerts[key]
                    changed = True
                    print(f"Видалено завершене попередження: {key}")
                else:
                    print(
                        f"Не вдалося видалити попередження ({resp.status_code}): {resp.text}. "
                        "Перевірте право бота 'Видаляти повідомлення інших'!"
                    )
                    if mins_left < -30:
                        del active_alerts[key]
                        changed = True
        elif step is not None and step != info.get("last_step"):
            new_text = format_countdown_text(
                event["kind"], step, event["t_str"], event["slot"]
            )
            resp = edit_telegram(TELEGRAM_CHAT_ID, msg_id, new_text)
            if resp is not None and (resp.ok or "message is not modified" in resp.text):
                info["last_step"] = step
                changed = True
                print(f"Оновлено попередження {key} -> за ~{step} хв")

    # 3. Створюємо нові попередження для подій у вікні 15..5 хв
    quiet_now = is_night_quiet_hours(now_kyiv)
    for key, event in upcoming_events.items():
        if key in active_alerts or key in sent_alerts:
            continue

        mins_left = (event["dt"] - now_kyiv).total_seconds() / 60
        step = get_countdown_step(mins_left)
        if step is not None:
            text = format_countdown_text(
                event["kind"], step, event["t_str"], event["slot"]
            )
            try:
                msg_id = send_telegram(TELEGRAM_CHAT_ID, text, silent=quiet_now)
                active_alerts[key] = {"message_id": msg_id, "last_step": step}
                sent_alerts.append(key)
                changed = True
                print(f"Надіслано нове попередження {key} (за ~{step} хв, silent={quiet_now})")
            except Exception as e:
                print(f"Не вдалося надіслати попередження {key}: {e}")

    if changed:
        state["active_alerts"] = active_alerts
        state["sent_alerts"] = sent_alerts[-50:]

    return changed


def format_schedule_message(date_str, day_ua, new_hours, old_hours=None):
    """Формує повідомлення про створення або оновлення графіка з Diff та підрахунком годин."""
    is_update = old_hours is not None
    header = (
        "🔄 <b>Оновлено графік відключень</b>"
        if is_update
        else "⚡️ <b>Створено графік відключень</b>"
    )

    lines = [
        header,
        "",
        f"📅 <b>Графік на {date_str} ({day_ua}):</b>",
    ]

    old_list = old_hours or []
    old_set = set(old_list)
    new_set = set(new_hours)

    def slot_sort_key(item):
        slot_str = item[1]
        try:
            sh, sm = map(int, slot_str.split("-")[0].strip().split(":"))
            order = 0 if item[0] == "removed" else 1
            return (sh * 60 + sm, order)
        except Exception:
            return (9999, 0)

    if not is_update:
        if new_hours:
            for slot in new_hours:
                dur = format_duration_short(get_slot_minutes(slot))
                lines.append(f"🔴 <code>{slot}</code> <i>({dur})</i>")
        else:
            lines.append("🟢 Відключення не заплановані")
    else:
        combined = []
        for slot in old_list:
            if slot not in new_set:
                combined.append(("removed", slot))
        for slot in new_hours:
            status = "added" if slot not in old_set else "kept"
            combined.append((status, slot))

        combined.sort(key=slot_sort_key)

        for status, slot in combined:
            dur = format_duration_short(get_slot_minutes(slot))
            if status == "removed":
                lines.append(f"<s>{slot}</s> <i>(скасовано)</i>")
            elif status == "added" and old_list:
                lines.append(f"🔴 <code>{slot}</code> <i>({dur}, новий)</i>")
            else:
                lines.append(f"🔴 <code>{slot}</code> <i>({dur})</i>")

        if not new_hours:
            lines.append("🟢 Відключення скасовано")

    new_total = sum(get_slot_minutes(s) for s in new_hours)
    old_total = sum(get_slot_minutes(s) for s in old_list)

    if new_hours or (is_update and old_list):
        lines.append("")
        total_str = format_duration_short(new_total)
        if is_update:
            diff = new_total - old_total
            if diff != 0:
                diff_str = format_duration_short(diff, signed=True)
                lines.append(f"⏱ Разом без світла: <b>{total_str}</b> <i>({diff_str})</i>")
            else:
                lines.append(f"⏱ Разом без світла: <b>{total_str}</b> <i>(без змін тривалості)</i>")
        else:
            lines.append(f"⏱ Разом без світла: <b>{total_str}</b>")

    return "\n".join(lines)


def publish_schedule_if_needed(schedules, date_str, day_ua, hours, now_kyiv):
    """Надсилає графік, якщо день новий або години змінилися. Повертає True при зміні."""
    is_known_day = date_str in schedules
    old_hours = schedules.get(date_str) if is_known_day else None

    if is_known_day and old_hours == hours:
        return False

    msg_text = format_schedule_message(date_str, day_ua, hours, old_hours=old_hours)
    send_telegram(
        TELEGRAM_CHAT_ID,
        msg_text,
        silent=is_night_quiet_hours(now_kyiv),
    )
    schedules[date_str] = hours
    print(f"Надіслано графік на {date_str}.")
    return True


def handle_stale_schedule(state, raw_updated_str, updated_dt, now_kyiv):
    """
    Обробляє ситуацію, коли API не оновлювалося понад 7 днів:
    надсилає одноразове повідомлення в канал, очищує застарілі розклади та таймери.
    """
    changed = False
    stale_key = raw_updated_str or updated_dt.isoformat()

    if state.get("stale_notified_for") != stale_key:
        days_ago = int((now_kyiv - updated_dt).total_seconds() // 86400)
        upd_str = updated_dt.strftime("%d.%m.%Y %H:%M")
        msg = (
            "⏸ <b>Оновлень графіка немає понад 7 днів</b>\n\n"
            f"Останнє оновлення в базі УЗ було <code>{upd_str}</code> ({days_ago} дн. тому). "
            "Дні тижня у відповіді API стосуються минулого тижня, тому цей графік вважається неактуальним.\n\n"
            "🤖 Моніторинг працює у штатному режимі — щойно з'явиться новий графік, сповіщення надійдуть автоматично."
        )
        try:
            send_telegram(
                TELEGRAM_CHAT_ID,
                msg,
                silent=is_night_quiet_hours(now_kyiv),
            )
            state["stale_notified_for"] = stale_key
            changed = True
            print(f"Надіслано повідомлення про застарілий графік (updated_at={upd_str}).")
        except Exception as e:
            print(f"Не вдалося надіслати повідомлення про застарілий графік: {e}")

    # Очищуємо збережені слоти й активні 15-хв таймери, щоб не надсилати хибні сповіщення
    if state.get("schedules"):
        state["schedules"] = {}
        changed = True
    if "date" in state or "hours" in state:
        state.pop("date", None)
        state.pop("hours", None)
        changed = True
    if clear_active_alerts(state):
        changed = True

    return changed


def check_outages():
    state = load_state()
    state_changed = False
    now_kyiv = datetime.now(KYIV_TZ)

    data, proxy_changed = fetch_data(state)
    if proxy_changed:
        state_changed = True

    if data is None:
        print("Не вдалося отримати дані через жоден із проксі.")
        if process_countdown_alerts(state, now_kyiv):
            state_changed = True
        if update_status_message(state, "🟡", "Помилка підключення"):
            state_changed = True
        if state_changed:
            save_state(state)
        return

    # 1. Перевірка екстрених відключень (працює завжди, навіть якщо плановий графік старий)
    if check_emergency(state, data, now_kyiv):
        state_changed = True

    queues = data.get("queues", [])
    if not queues:
        print("Черги не знайдено.")
        if process_countdown_alerts(state, now_kyiv):
            state_changed = True
        status_e = "🚨" if state.get("region_emergency") else "⚠️"
        status_t = (
            "Екстрені відключення"
            if state.get("region_emergency")
            else "Немає даних про графіки"
        )
        if update_status_message(state, status_e, status_t):
            state_changed = True
        if state_changed:
            save_state(state)
        return

    queue = queues[0]
    raw_updated_str = queue.get("updated_at") or queue.get("created_at")
    updated_dt = parse_iso_kyiv(raw_updated_str)

    # 2. Перевірка на застарілий графік (> 7 днів з моменту останнього updated_at)
    if updated_dt and (now_kyiv - updated_dt) >= STALE_THRESHOLD:
        print(
            f"Графік застарілий: останнє оновлення {raw_updated_str} "
            f"(понад 7 днів тому). Нові слоти не публікуються."
        )
        if handle_stale_schedule(state, raw_updated_str, updated_dt, now_kyiv):
            state_changed = True

        if state.get("region_emergency"):
            status_emoji, status_short = "🚨", "Екстрені відключення"
        else:
            status_emoji, status_short = "⏸", "Немає оновлень >7 дн."

        if update_status_message(state, status_emoji, status_short):
            state_changed = True

        if state_changed:
            save_state(state)
        return

    # Якщо з'явилося свіже оновлення після періоду >7 днів — скидаємо прапорець застарілості
    if state.get("stale_notified_for"):
        state.pop("stale_notified_for", None)
        state_changed = True

    full_schedule = queue.get("schedule") or {}

    schedules = state.get("schedules", {})
    if not schedules and state.get("date") and state.get("hours") is not None:
        schedules[state["date"]] = state["hours"]

    schedule_updated_now = False
    send_error = False

    # 3. Завжди перевіряємо поточний день (щоб між 20:00 і 00:00 не пропустити вечірні зміни)
    today_date_str = now_kyiv.strftime("%d.%m.%Y")
    today_en = WEEKDAYS_EN[now_kyiv.weekday()]
    today_ua = DAYS_UA[today_en]
    today_hours = full_schedule.get(today_en, [])

    try:
        if publish_schedule_if_needed(
            schedules, today_date_str, today_ua, today_hours, now_kyiv
        ):
            schedule_updated_now = True
            state_changed = True
    except Exception as e:
        print(f"Помилка відправки графіка на сьогодні: {e}")
        send_error = True

    # 4. З 20:00 додатково перевіряємо графік на завтра
    if now_kyiv.hour >= 20:
        tomorrow_dt = now_kyiv + timedelta(days=1)
        tomorrow_date_str = tomorrow_dt.strftime("%d.%m.%Y")
        tomorrow_en = WEEKDAYS_EN[tomorrow_dt.weekday()]
        tomorrow_ua = DAYS_UA[tomorrow_en]
        tomorrow_hours = full_schedule.get(tomorrow_en, [])

        is_fresh_api = bool(
            updated_dt
            and updated_dt.date() == now_kyiv.date()
            and updated_dt.hour >= 12
        )
        can_publish_tomorrow = (
            (tomorrow_date_str in schedules)
            or (now_kyiv.hour >= 23)
            or is_fresh_api
        )

        if can_publish_tomorrow:
            try:
                if publish_schedule_if_needed(
                    schedules, tomorrow_date_str, tomorrow_ua, tomorrow_hours, now_kyiv
                ):
                    schedule_updated_now = True
                    state_changed = True
            except Exception as e:
                print(f"Помилка відправки графіка на завтра: {e}")
                send_error = True
        else:
            print(
                f"Очікуємо свіжий графік на завтра ({tomorrow_date_str}): "
                f"updated_at ще старий ({queue.get('updated_at')})."
            )

    # 5. Очищення старих дат у state.json (тримаємо лише вчора, сьогодні, завтра)
    keep_dates = {
        (now_kyiv.date() + timedelta(days=offset)).strftime("%d.%m.%Y")
        for offset in (-1, 0, 1)
    }
    cleaned_schedules = {k: v for k, v in schedules.items() if k in keep_dates}
    if cleaned_schedules != state.get("schedules"):
        state["schedules"] = cleaned_schedules
        state_changed = True

    # 6. Зворотний відлік 15 -> 10 -> 5 хв -> видалення
    if process_countdown_alerts(state, now_kyiv):
        state_changed = True

    # 7. Живий статус у закріпленому повідомленні
    if send_error:
        status_emoji, status_short = "🟡", "Помилка підключення"
    elif state.get("region_emergency"):
        status_emoji, status_short = "🚨", "Екстрені відключення"
    elif schedule_updated_now:
        status_emoji, status_short = "⚡️", "Графік щойно оновлено"
    else:
        status_emoji, status_short = build_live_pin_status(cleaned_schedules, now_kyiv)

    if update_status_message(state, status_emoji, status_short):
        state_changed = True

    if state_changed:
        save_state(state)


if __name__ == "__main__":
    check_outages()
