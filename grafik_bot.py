#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Light_HOME — графік відключень у хмарі (GitHub Actions).
Запускається кожні ~5 хв, читає графік черги з miyinvertor.com.ua (джерело — ДТЕК КРЕМ)
і надсилає в Telegram:
  ⏰ нагадування перед відключенням
  📅 / 🔄 публікацію і зміни графіка
  ☀️ ранкове повідомлення з графіком на день
Стан між запусками зберігається у state.json.
Токен і chat_id беруться із секретів репозиторію (BOT_TOKEN, CHAT_ID).
"""

import html as htmllib
import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

try:
    from zoneinfo import ZoneInfo
    try:
        TZ = ZoneInfo("Europe/Kyiv")
    except Exception:
        TZ = ZoneInfo("Europe/Kiev")
except ImportError:  # дуже старий Python
    TZ = None

# ===================== НАЛАШТУВАННЯ =====================
SCHEDULE_URL = "https://miyinvertor.com.ua/grafik/kyiv-region"
MY_QUEUE = "1.1"
REMIND_MINUTES = 40          # GitHub запускає із затримкою, тому з запасом
QUIET_START_HOUR = 2         # тихі години: з 02:00
QUIET_END_HOUR = 9           # до 09:00
MORNING_SCHEDULE = True      # о 09:00 надсилати графік на сьогодні
FAIL_ALERT_RUNS = 12         # після стількох невдалих запусків поспіль (~1 год) — попередження
# ========================================================

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT_ID = os.environ.get("CHAT_ID", "")
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")


def now():
    return datetime.now(TZ).replace(tzinfo=None) if TZ else datetime.now()


def is_quiet(t=None):
    h = (t or now()).hour
    if QUIET_START_HOUR <= QUIET_END_HOUR:
        return QUIET_START_HOUR <= h < QUIET_END_HOUR
    return h >= QUIET_START_HOUR or h < QUIET_END_HOUR


def tg_send(text):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": CHAT_ID, "text": text}).encode()
    try:
        urllib.request.urlopen(url, data=data, timeout=20).read()
        print("Надіслано:", text.replace("\n", " | "))
        return True
    except Exception as e:
        print("Помилка Telegram:", e)
        return False


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)


# ---------- графік ----------
def fetch_text():
    req = urllib.request.Request(SCHEDULE_URL, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
        "Accept-Language": "uk-UA,uk;q=0.9"})
    raw = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", errors="ignore")
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    text = htmllib.unescape(re.sub(r"<[^>]+>", " ", raw)).replace(" ", " ")
    return re.sub(r"\s+", " ", text)


def parse_intervals(part):
    """'02:00–02:30, 15:30–22:00' -> [["02:00","02:30"], ["15:30","22:00"]]"""
    return [[a.zfill(5), b.zfill(5)] for a, b in
            re.findall(r"(\d{1,2}:\d{2})\s*[–—-]\s*(\d{1,2}:\d{2})", part)]


def parse_schedule(text):
    """{'2026-12-15': [[start, end], ...] | None (не опубліковано)}"""
    m = re.search(r"Черга\s+" + re.escape(MY_QUEUE) + r"\b(.*?)(?:Черга\s+\d+\.\d+\b|$)", text, re.S)
    if not m:
        raise ValueError("не знайдено блок черги " + MY_QUEUE)
    block = m.group(1)
    today = now().date()
    days = [("Сьогодні", today), ("Завтра", today + timedelta(days=1))]
    res = {}
    for i, (label, day) in enumerate(days):
        pos = block.find(label)
        if pos < 0:
            continue
        nxt = block.find(days[i + 1][0], pos) if i + 1 < len(days) else -1
        part = block[pos: nxt if nxt > 0 else len(block)]
        if "не опублік" in part:
            res[day.isoformat()] = None
        elif "Без світла" in part:
            res[day.isoformat()] = parse_intervals(part.split("Без світла", 1)[1])
        else:
            res[day.isoformat()] = []
    if today.isoformat() not in res:
        raise ValueError("не знайдено графік на сьогодні")
    return res


def fmt(iv):
    if iv is None:
        return "ще не опублікований"
    if not iv:
        return "відключень немає ✅"
    return ", ".join(f"{a}–{b}" for a, b in iv)


def day_label(day_iso):
    d = datetime.fromisoformat(day_iso).date()
    t = now().date()
    if d == t:
        return "сьогодні"
    if d == t + timedelta(days=1):
        return "завтра"
    return d.strftime("%d.%m")


def to_dt(day_iso, hhmm):
    d = datetime.fromisoformat(day_iso)
    h, m = map(int, hhmm.split(":"))
    return d + timedelta(hours=h, minutes=m)


# ---------- основна логіка ----------
def main():
    if not BOT_TOKEN or not CHAT_ID:
        raise SystemExit("Не задано секрети BOT_TOKEN / CHAT_ID")

    st = load_state()
    st.setdefault("reminded", [])
    st.setdefault("pending", [])
    t = now()
    quiet = is_quiet(t)

    def notify(text):
        if quiet:
            st["pending"].append(text)   # уночі — відкласти до ранку
        else:
            tg_send(text)

    # 1. отримати графік
    try:
        new = parse_schedule(fetch_text())
        if st.get("fail_alerted"):
            notify("✅ Графік відключень знову отримується")
        st["fails"] = 0
        st["fail_alerted"] = False
    except Exception as e:
        print("Не вдалося отримати графік:", e)
        st["fails"] = st.get("fails", 0) + 1
        if st["fails"] >= FAIL_ALERT_RUNS and not st.get("fail_alerted"):
            notify("⚠️ Хмарний бот не може отримати графік з сайту вже ~1 год. "
                   "Нагадування можуть не прийти.")
            st["fail_alerted"] = True
        new = None

    old = st.get("schedule")
    if new is not None:
        if old is None:
            tg_send(f"✅ Хмарний графік-бот запущено (черга {MY_QUEUE}).\n"
                    f"Сьогодні: {fmt(new.get(t.date().isoformat()))}")
            st["morning_sent"] = t.date().isoformat()
        else:
            for day, iv in new.items():
                if day in old and old[day] != iv:
                    if old[day] is None:
                        notify(f"📅 Опубліковано графік на {day_label(day)} (черга {MY_QUEUE}):\n{fmt(iv)}")
                    else:
                        notify(f"🔄 Графік на {day_label(day)} змінився (черга {MY_QUEUE}):\n"
                               f"було: {fmt(old[day])}\nстало: {fmt(iv)}")
        # графік на завтра, що став "сьогодні", переносимо без повідомлень
        st["schedule"] = new

    sched = st.get("schedule") or {}

    # 2. нагадування перед відключенням
    for day, iv in sched.items():
        for a, b in iv or []:
            start = to_dt(day, a)
            key = start.isoformat()
            if key in st["reminded"]:
                continue
            left = (start - t).total_seconds() / 60
            if 0 < left <= REMIND_MINUTES:
                st["reminded"].append(key)
                if is_quiet(t):
                    continue  # уночі не будимо
                tg_send(f"⏰ Через {int(round(left))} хв за графіком відключення ({a}–{b})\n"
                        "Вимкніть бойлер і не запускайте насос.")
    # прибрати старі ключі
    cutoff = (t - timedelta(days=2)).isoformat()
    st["reminded"] = [k for k in st["reminded"] if k > cutoff]

    # 3. ранок: відкладене за ніч + графік на сьогодні
    today_iso = t.date().isoformat()
    if not quiet and t.hour >= QUIET_END_HOUR and st.get("morning_sent") != today_iso:
        parts = []
        if st["pending"]:
            parts.append("🌙 За ніч:\n\n" + "\n\n".join(st["pending"]))
        if MORNING_SCHEDULE and today_iso in sched:
            parts.append(f"☀️ Графік на сьогодні (черга {MY_QUEUE}):\n{fmt(sched[today_iso])}")
        if not parts or tg_send("\n\n".join(parts)):
            st["pending"] = []
            st["morning_sent"] = today_iso
    elif not quiet and st["pending"]:
        if tg_send("\n\n".join(st["pending"])):
            st["pending"] = []

    st["last_run_day"] = today_iso  # 1 коміт на день мінімум, щоб GitHub не вимкнув розклад
    save_state(st)


if __name__ == "__main__":
    main()
