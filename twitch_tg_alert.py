import os
import json
import time
import threading
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
KYIV_TZ = ZoneInfo("Europe/Kyiv")

if not ENV_PATH.exists():
    ENV_PATH.write_text(
        "TWITCH_CLIENT_ID=\n"
        "TWITCH_CLIENT_SECRET=\n"
        "TG_BOT_TOKEN=\n"
        "TG_CHAT_ID=\n",
        encoding="utf-8",
    )
    print(f"[!] Создан шаблон {ENV_PATH}. Впиши туда ключи и перезапусти скрипт.")

load_dotenv(ENV_PATH)

TWITCH_CLIENT_ID = os.getenv("TWITCH_CLIENT_ID", "").strip()
TWITCH_CLIENT_SECRET = os.getenv("TWITCH_CLIENT_SECRET", "").strip()
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()

CHECK_INTERVAL = 60          # проверка раз в 60 секунд
OFFLINE_GRACE_SEC = 300      # 5 минут защиты от обрыва стрима
DAILY_REPORT_HOUR = 16       # час (по Киеву) для ежедневной сводки расписания
IMAGE_PATH = BASE_DIR / "polundra.jpg"
HISTORY_FILE = BASE_DIR / "history.json"
CHANNELS_FILE = BASE_DIR / "channels.json"

BTN_STATUS = "📊 Статус"
BTN_SCHEDULE = "📅 Расписание"

MAIN_KEYBOARD = {
    "keyboard": [
        [{"text": BTN_STATUS}, {"text": BTN_SCHEDULE}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

# Стартовая база каналов (без РФ и РБ): логин -> цена росписи в баллах
DEFAULT_CHANNELS = {
    "demqqqqq": "неизвестно",
    "scouter": "неизвестно",
    "staminaw0w": "неизвестно",
    "inscsgo": "10 000 pts",
    "adamsen_": "10 000 pts",
    "tapewaare": "7 500 pts",
    "natosaphix": "7 500 pts",
    "favencs_": "15 000 pts",
    "leniniw": "неизвестно",
    "tabsen_cs": "30 000 pts",
    "yxngstxr": "20 000 pts",
    "yekindar": "25 000 pts",
    "kscerato": "15 000 pts",
    "w0nderfulof": "100 000 pts",
    "faveny": "15 000 pts",
    "astramcs": "5 000 pts",
    "axechoo": "10 000 pts",
    "nayomy_cs": "25 000 pts",
    "qiyarah": "25 000 pts",
    "jkaem": "25 000 pts",
    "xkacperskycs": "20 000 pts",
    "dav1gcs": "10 000 pts",
}

REMOVED_LOGINS = {"sstinix", "sstiniks", "xkacpersky", "davidg"}

DAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

state_lock = threading.Lock()
current_live_cache = {}  # login -> stream_info


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass


def start_health_server():
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()


def check_credentials():
    missing = [
        name for name, val in [
            ("TWITCH_CLIENT_ID", TWITCH_CLIENT_ID),
            ("TWITCH_CLIENT_SECRET", TWITCH_CLIENT_SECRET),
            ("TG_BOT_TOKEN", TG_BOT_TOKEN),
            ("TG_CHAT_ID", TG_CHAT_ID),
        ] if not val
    ]
    if missing:
        raise RuntimeError(
            f"Заполни в файле {ENV_PATH} (или в Env Vars на хостинге): {', '.join(missing)}"
        )


def save_channels(channels):
    try:
        with open(CHANNELS_FILE, "w", encoding="utf-8") as f:
            json.dump(channels, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[!] Ошибка записи channels.json: {e}")


def load_channels():
    if CHANNELS_FILE.exists():
        try:
            with open(CHANNELS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data:
                cleaned = {
                    str(k).lower().strip(): str(v).strip()
                    for k, v in data.items()
                    if str(k).lower().strip() not in REMOVED_LOGINS
                }
                changed = len(cleaned) != len(data)
                for login, default_cost in [("xkacperskycs", "20 000 pts"), ("dav1gcs", "10 000 pts")]:
                    if login not in cleaned:
                        cleaned[login] = default_cost
                        changed = True
                if changed:
                    save_channels(cleaned)
                return cleaned
        except Exception as e:
            print(f"[!] Ошибка чтения channels.json: {e}")
    channels = dict(DEFAULT_CHANNELS)
    save_channels(channels)
    return channels


def load_history():
    if HISTORY_FILE.exists():
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_history(history):
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[!] Ошибка записи history.json: {e}")


def to_kyiv_dt(started_at_iso):
    dt_utc = datetime.fromisoformat(started_at_iso.replace("Z", "+00:00"))
    return dt_utc.astimezone(KYIV_TZ)


def record_stream_start(history, login, started_at_iso):
    history.setdefault(login, [])
    if any(s.get("started_at") == started_at_iso for s in history[login]):
        return
    dt_kyiv = to_kyiv_dt(started_at_iso)
    history[login].append({
        "started_at": started_at_iso,
        "weekday": dt_kyiv.weekday(),
        "hour_kyiv": dt_kyiv.hour,
        "minute": dt_kyiv.minute,
    })
    history[login] = history[login][-30:]
    save_history(history)


def get_session_weekday_and_hour(session):
    if "hour_kyiv" in session:
        return session["weekday"], session["hour_kyiv"]
    if "started_at" in session:
        dt_kyiv = to_kyiv_dt(session["started_at"])
        return dt_kyiv.weekday(), dt_kyiv.hour
    dt_kyiv = datetime(
        2026, 1, 1, session.get("hour_utc", 0), session.get("minute", 0), tzinfo=ZoneInfo("UTC")
    ).astimezone(KYIV_TZ)
    return session.get("weekday", 0), dt_kyiv.hour


def build_schedule_summary(history, channels):
    lines = ["📅 <b>Статистика подрубов (по Киеву) для стриков:</b>\n"]
    has_data = False
    for login in channels:
        sessions = history.get(login, [])
        if not sessions:
            continue
        has_data = True
        days_count = defaultdict(int)
        hours = []
        for s in sessions:
            weekday, hour = get_session_weekday_and_hour(s)
            days_count[DAYS_RU[weekday]] += 1
            hours.append(hour)
        top_days = ", ".join(
            f"{d}({c})" for d, c in sorted(days_count.items(), key=lambda x: -x[1])[:3]
        )
        avg_hour = round(sum(hours) / len(hours))
        lines.append(
            f"• <b>{login}</b>: {top_days} | ~{avg_hour:02d}:00 Киев ({len(sessions)} эфиров)"
        )
    if not has_data:
        return "📅 Статистика подрубов пока копится."
    return "\n".join(lines)


def build_status_summary(channels, history):
    with state_lock:
        live_snapshot = dict(current_live_cache)

    now_kyiv = datetime.now(KYIV_TZ).strftime("%H:%M")
    total_sessions = sum(len(v) for v in history.values() if isinstance(v, list))
    lines = [
        f"📡 <b>Статус мониторинга</b> (Киев: <b>{now_kyiv}</b>):",
        f"• Каналов в базе: <b>{len(channels)}</b>",
        f"• Записано эфиров в истории: <b>{total_sessions}</b>",
        f"• Сейчас в эфире: <b>{len(live_snapshot)}</b>\n",
    ]

    if live_snapshot:
        for login, info in live_snapshot.items():
            game = info.get("game_name", "—")
            viewers = info.get("viewer_count", 0)
            cost = channels.get(login, "неизвестно")
            lines.append(f"🟢 <b>{login}</b> — {game} | {viewers} зрит. | роспись: <b>{cost}</b>")
    else:
        lines.append("😴 Сейчас никто из списка не стримит.")

    return "\n".join(lines)


def format_price_arg(raw_price):
    cleaned = raw_price.strip()
    if not cleaned:
        return "неизвестно"
    lower = cleaned.lower().replace(" ", "")
    if lower.endswith("k") and lower[:-1].replace(".", "", 1).isdigit():
        num = int(float(lower[:-1]) * 1000)
        return f"{num:,} pts".replace(",", " ")
    if lower.isdigit():
        return f"{int(lower):,} pts".replace(",", " ")
    return cleaned


def handle_add_command(text, channels):
    parts = text.strip().split(maxsplit=2)
    if len(parts) < 2 or not parts[1].strip():
        return "⚠️ Формат: <code>/add ник [цена]</code>\nПример: <code>/add some_player 15k</code>"

    login = parts[1].strip().lower().lstrip("@")
    price = format_price_arg(parts[2]) if len(parts) == 3 else "неизвестно"

    with state_lock:
        existed = login in channels
        channels[login] = price
        save_channels(channels)

    action = "Обновлён" if existed else "Добавлен"
    return f"✅ {action} канал <b>{login}</b> (роспись: <b>{price}</b>). Всего каналов: <b>{len(channels)}</b>."


def send_tg_alert(login, stream_info, channels):
    title = stream_info.get("title", "Без названия")
    game = stream_info.get("game_name", "Не указана")
    viewers = stream_info.get("viewer_count", 0)
    sign_cost = channels.get(login, "неизвестно")
    url = f"https://www.twitch.tv/{login}"

    caption = (
        f"🚨 <b>ПОЛУНДРА! {login} В ЭФИРЕ!</b>\n\n"
        f"🎮 Категория: <b>{game}</b>\n"
        f"📝 Стрим: {title}\n"
        f"👥 Зрителей: {viewers}\n"
        f"✍️ Роспись: <b>{sign_cost}</b>\n\n"
        f"👉 <a href='{url}'>Залететь на стрим</a>"
    )

    if IMAGE_PATH.exists():
        with open(IMAGE_PATH, "rb") as photo:
            requests.post(
                f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendPhoto",
                data={
                    "chat_id": TG_CHAT_ID,
                    "caption": caption,
                    "parse_mode": "HTML",
                    "reply_markup": json.dumps(MAIN_KEYBOARD),
                },
                files={"photo": photo},
                timeout=20,
            )
    else:
        send_tg_text(caption, chat_id=TG_CHAT_ID)


def send_tg_text(text, chat_id=None, with_keyboard=True):
    target_chat = chat_id or TG_CHAT_ID
    payload = {
        "chat_id": target_chat,
        "text": text,
        "parse_mode": "HTML",
    }
    if with_keyboard:
        payload["reply_markup"] = json.dumps(MAIN_KEYBOARD)
    requests.post(
        f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
        data=payload,
        timeout=20,
    )


def telegram_command_loop(channels, history):
    offset = None
    allowed_chat = str(TG_CHAT_ID).strip()

    while True:
        try:
            params = {"timeout": 10}
            if offset is not None:
                params["offset"] = offset

            resp = requests.get(
                f"https://api.telegram.org/bot{TG_BOT_TOKEN}/getUpdates",
                params=params,
                timeout=20,
            )
            resp.raise_for_status()
            updates = resp.json().get("result", [])

            for upd in updates:
                offset = upd["update_id"] + 1
                msg = upd.get("message") or upd.get("edited_message")
                if not msg:
                    continue

                chat_id = str(msg.get("chat", {}).get("id", "")).strip()
                text = (msg.get("text") or "").strip()

                if chat_id != allowed_chat or not text:
                    continue

                cmd = text.split()[0].lower().split("@")[0]

                if text == BTN_STATUS or cmd == "/status":
                    with state_lock:
                        ch_copy = dict(channels)
                        hist_copy = json.loads(json.dumps(history))
                    send_tg_text(build_status_summary(ch_copy, hist_copy), chat_id=chat_id)

                elif text == BTN_SCHEDULE or cmd == "/schedule":
                    with state_lock:
                        ch_copy = dict(channels)
                        hist_copy = json.loads(json.dumps(history))
                    send_tg_text(build_schedule_summary(hist_copy, ch_copy), chat_id=chat_id)

                elif cmd == "/start":
                    send_tg_text("Бот запущен. Жми кнопки внизу 👇", chat_id=chat_id)

                elif cmd == "/add":
                    reply = handle_add_command(text, channels)
                    send_tg_text(reply, chat_id=chat_id)

        except Exception as e:
            print(f"[!] Ошибка в цикле команд TG: {e}")
            time.sleep(5)


def get_twitch_token():
    resp = requests.post(
        "https://id.twitch.tv/oauth2/token",
        params={
            "client_id": TWITCH_CLIENT_ID,
            "client_secret": TWITCH_CLIENT_SECRET,
            "grant_type": "client_credentials",
        },
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def get_live_streams(token, logins):
    url = "https://api.twitch.tv/helix/streams"
    headers = {
        "Client-ID": TWITCH_CLIENT_ID,
        "Authorization": f"Bearer {token}",
    }
    live_map = {}
    for i in range(0, len(logins), 100):
        chunk = logins[i:i + 100]
        params = [("user_login", login) for login in chunk]
        resp = requests.get(url, headers=headers, params=params, timeout=15)
        if resp.status_code == 401:
            raise PermissionError("Twitch token expired")
        resp.raise_for_status()
        for item in resp.json().get("data", []):
            live_map[item["user_login"].lower()] = item
    return live_map


def main():
    check_credentials()
    threading.Thread(target=start_health_server, daemon=True).start()
    print("[*] Health-сервер запущен.")

    token = get_twitch_token()
    with state_lock:
        channels = load_channels()
        history = load_history()

    threading.Thread(
        target=telegram_command_loop,
        args=(channels, history),
        daemon=True,
    ).start()
    print("[*] Обработчик команд Telegram запущен (время: Europe/Kyiv).")

    active_streams = {}
    last_report_date = None

    while True:
        try:
            now_ts = time.time()
            now_kyiv = datetime.now(KYIV_TZ)

            with state_lock:
                ch_snapshot = dict(channels)

            logins = list(ch_snapshot.keys())

            if now_kyiv.hour == DAILY_REPORT_HOUR and last_report_date != now_kyiv.date():
                with state_lock:
                    hist_snapshot = json.loads(json.dumps(history))
                send_tg_text(build_schedule_summary(hist_snapshot, ch_snapshot))
                last_report_date = now_kyiv.date()

            try:
                live_map = get_live_streams(token, logins)
            except PermissionError:
                token = get_twitch_token()
                live_map = get_live_streams(token, logins)

            with state_lock:
                current_live_cache.clear()
                current_live_cache.update(live_map)

            for login, info in live_map.items():
                started_at = info.get("started_at")
                if login not in active_streams:
                    print(f"[+] Новый стрим: {login}")
                    send_tg_alert(login, info, ch_snapshot)
                    if started_at:
                        with state_lock:
                            record_stream_start(history, login, started_at)

                active_streams[login] = {
                    "stream_id": info.get("id"),
                    "last_seen": now_ts,
                }

            for login in list(active_streams.keys()):
                if login not in live_map:
                    if now_ts - active_streams[login]["last_seen"] > OFFLINE_GRACE_SEC:
                        print(f"[-] Стрим завершён: {login}")
                        del active_streams[login]

        except Exception as e:
            print(f"[!] Ошибка в цикле: {e}")

        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
