import os
import io
import csv
import html
import json
import random
import logging
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timedelta, date
import pytz
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

# Logging setup
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# Timezone setup
SGT = pytz.timezone('Asia/Singapore')

# 1. Dummy Web Server to keep Render's Free Web Service happy
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is online.")

    def log_message(self, format, *args):
        pass  # Keep Render logs clean from health check pings

def run_health_check_server():
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(('0.0.0.0', port), HealthCheckHandler)
    server.serve_forever()

threading.Thread(target=run_health_check_server, daemon=True).start()

# 2. Configuration & State Management
BOT_TOKEN = os.getenv("BOT_TOKEN")
TARGET_CHAT_ID = int(os.getenv("TARGET_CHAT_ID", "0"))
BACKUP_ADMIN_ID = 6298329418  # Receives automatic backups in DM

# Official 16-Pax Roster (Canonical display names)
ROSTER = [
    "Kenneth",
    "Zane",
    "Andi",
    "Gregory",
    "Frederic",
    "Aliff",
    "Aniq",
    "Terry",
    "Lionel",
    "Gerard",
    "Junyu",
    "Arthur",
    "Weipeng",
    "Adriel",
    "Monnappa",
    "Thalmus Puar",
]

# Paste the output of /getids here so IDs survive fresh Render deploys
USER_ID_MAP = {
    6298329418: "Kenneth",
}

# Optional hardcoded ORD dates ("YYYY-MM-DD") - also saved dynamically via /setord
DEFAULT_ORD_DATES = {
    # Example: "Kenneth": "2027-06-19",
}

# Singapore Public Holidays (YYYY-MM-DD) - Skips poll, reminder & summary automatically
SG_PUBLIC_HOLIDAYS = {
    # 2026
    "2026-01-01", "2026-02-17", "2026-02-18", "2026-03-21", "2026-04-03",
    "2026-05-01", "2026-05-27", "2026-05-31", "2026-06-01", "2026-08-09",
    "2026-08-10", "2026-11-08", "2026-11-09", "2026-12-25",
    # 2027
    "2027-01-01", "2027-02-06", "2027-02-07", "2027-02-08", "2027-03-10",
    "2027-03-26", "2027-05-01", "2027-05-16", "2027-05-20", "2027-08-09",
    "2027-10-29", "2027-12-25",
}

# Attendance Status Options
STATUS_CONFIG = {
    "PRESENT":  {"emoji": "🟢", "category": "present"},
    "AM OFF":   {"emoji": "🌅", "category": "leave"},
    "PM OFF":   {"emoji": "🌇", "category": "leave"},
    "TIME OFF": {"emoji": "⏱️", "category": "leave"},
    "OFF":      {"emoji": "🌴", "category": "leave"},
    "MC":       {"emoji": "🤒", "category": "medical"},
    "RSO":      {"emoji": "🏥", "category": "medical"},
    "RSI":      {"emoji": "🩺", "category": "medical"},
    "MA":       {"emoji": "💉", "category": "medical"},
    "LL":       {"emoji": "📝", "category": "leave"},
    "OL":       {"emoji": "📄", "category": "leave"},
    "OS":       {"emoji": "✈️", "category": "leave"},
    "OC":       {"emoji": "🌊", "category": "leave"},
    "CCL/CSL":  {"emoji": "🎓", "category": "leave"},
    "CL":       {"emoji": "🏠", "category": "leave"},
    "PL":       {"emoji": "👶", "category": "leave"},
    "OML":      {"emoji": "🎖️", "category": "leave"},
    "Others":   {"emoji": "❓", "category": "leave"},
    "Late":     {"emoji": "⏰", "category": "medical"},
}

TIME_OFF_PRESETS = ["Until 10 AM", "Until 11 AM", "Until 12 PM", "Until 2 PM", "Until 4 PM", "Until 5 PM"]
MEDICAL_STATUS_PRESETS = ["LD", "Excused RMJ", "Excused Stay-In", "Excused Upper Limb"]

# Active daily poll state (keyed by canonical roster name)
attendance_records = {}
awaiting_custom_time = set()
awaiting_custom_others = set()
awaiting_ma_details = set()
awaiting_custom_med_status = set()
pending_med_status_label = {}  # { user_id: "LD" } when picking number of days

current_poll_message_id = None
current_poll_date = None  # datetime.date object for the active poll
current_poll_sent_ts = None  # float timestamp when the active poll was posted
summary_sent_for_current_poll = False
announcement_sent = False  # Ensures the one-time update notice is only sent once

MONTHLY_DB_FILE = "monthly_attendance.json"

def load_monthly_records():
    if os.path.exists(MONTHLY_DB_FILE):
        try:
            with open(MONTHLY_DB_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception as e:
            logger.warning(f"Could not load {MONTHLY_DB_FILE}: {e}")
    return {}

def save_monthly_records():
    try:
        with open(MONTHLY_DB_FILE, "w", encoding="utf-8") as f:
            json.dump(monthly_records, f, indent=2)
    except Exception as e:
        logger.warning(f"Could not save {MONTHLY_DB_FILE}: {e}")

monthly_records = load_monthly_records()

# Persistent sub-stores inside monthly_attendance.json
ROSTER_USER_INFO = monthly_records.setdefault("_user_info", {})
PREBOOKED_LEAVES = monthly_records.setdefault("_prebooked_leaves", {})
MEDICAL_STATUSES = monthly_records.setdefault("_medical_statuses", {})
ORD_DATES = monthly_records.setdefault("_ord_dates", {})
VOTE_SPEED_LOG = monthly_records.setdefault("_vote_speeds", {})  # { "YYYY-MM": { "Kenneth": [12.4, 8.1] } }

for uid, r_name in USER_ID_MAP.items():
    ROSTER_USER_INFO.setdefault(r_name, {"id": uid, "username": None})
for r_name, ord_str in DEFAULT_ORD_DATES.items():
    ORD_DATES.setdefault(r_name, ord_str)

def escape_md(text: str) -> str:
    """Strips Markdown control characters from user-entered strings so Telegram never rejects messages."""
    return text.replace("*", "").replace("_", " ").replace("`", "'")

def save_user_info(roster_name: str, user_id: int, username: str | None):
    USER_ID_MAP[user_id] = roster_name
    ROSTER_USER_INFO[roster_name] = {"id": user_id, "username": username}
    monthly_records["_user_info"] = ROSTER_USER_INFO
    save_monthly_records()

async def trigger_silent_cloud_backup(bot, reason: str = "Auto-Sync"):
    """Silently sends and pins the latest JSON backup to Admin DM whenever critical data changes."""
    if not BACKUP_ADMIN_ID:
        return
    save_monthly_records()
    try:
        prev_dm_pin = monthly_records.get("_admin_backup_pin_id")
        if prev_dm_pin:
            try:
                await bot.unpin_chat_message(chat_id=BACKUP_ADMIN_ID, message_id=prev_dm_pin)
            except TelegramError:
                pass

        with open(MONTHLY_DB_FILE, "rb") as f:
            doc_msg = await bot.send_document(
                chat_id=BACKUP_ADMIN_ID,
                document=f,
                filename=f"attendance_backup_{datetime.now(SGT).strftime('%Y%m%d_%H%M')}.json",
                caption=f"💾 *Auto-Backup ({escape_md(reason)})*\n_Forward this file back here if Render restarts._",
                disable_notification=True,
                parse_mode="Markdown"
            )
        monthly_records["_admin_backup_pin_id"] = doc_msg.message_id
        save_monthly_records()
        try:
            await bot.pin_chat_message(
                chat_id=BACKUP_ADMIN_ID,
                message_id=doc_msg.message_id,
                disable_notification=True
            )
        except TelegramError:
            pass
    except Exception as e:
        logger.warning(f"Silent cloud backup failed: {e}")

def match_roster_by_text(name_input: str) -> str | None:
    """Finds canonical roster name from a typed string (case-insensitive, supports first name or full name)."""
    cleaned = name_input.strip().lower()
    for r_name in ROSTER:
        if r_name.lower() == cleaned or r_name.split()[0].lower() == cleaned:
            return r_name
    return None

def parse_member_prefix(args: list[str]) -> tuple[str | None, list[str]]:
    """Checks if args start with a multi-word (e.g. 'Thalmus Puar') or single-word roster name."""
    if len(args) >= 2:
        two_word = match_roster_by_text(f"{args[0]} {args[1]}")
        if two_word:
            return two_word, args[2:]
    if len(args) >= 1:
        one_word = match_roster_by_text(args[0])
        if one_word:
            return one_word, args[1:]
    return None, args

def resolve_roster_name(user) -> str | None:
    """Matches a Telegram user to one of the 16 roster names. Also caches user IDs and usernames."""
    if user.id in USER_ID_MAP:
        roster_name = USER_ID_MAP[user.id]
        save_user_info(roster_name, user.id, user.username)
        return roster_name

    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip().lower()
    username = (user.username or "").strip().lower()
    compact_name = full_name.replace(" ", "")
    compact_user = username.replace("_", "").replace(" ", "")

    for roster_name in ROSTER:
        target = roster_name.lower()
        first_token = roster_name.split()[0].lower()
        compact_target = target.replace(" ", "")
        if (
            target in full_name
            or compact_target in compact_name
            or first_token in full_name
            or (username and (target in username or compact_target in compact_user or first_token in username))
        ):
            save_user_info(roster_name, user.id, user.username)
            return roster_name

    return None

def get_active_med_badge(roster_name: str, ref_date: date = None) -> str:
    """Returns ' [LD]' if member has an active medical status on ref_date, else ''."""
    check_dt = ref_date or current_poll_date or datetime.now(SGT).date()
    info = MEDICAL_STATUSES.get(roster_name)
    if not info or not isinstance(info, dict):
        return ""
    if check_dt.strftime("%Y-%m-%d") <= info.get("until", ""):
        return f" [{escape_md(info.get('label', 'LD'))}]"
    return ""

def get_prebooked_status_for_date(roster_name: str, target_date: date):
    """Returns (status_key, status_display) if the member has pre-booked leave covering target_date."""
    target_str = target_date.strftime("%Y-%m-%d")
    entries = PREBOOKED_LEAVES.get(roster_name, [])
    for entry in entries:
        if entry["start"] <= target_str <= entry["end"]:
            return entry["status_key"], entry["status_display"]
    return None

def cleanup_expired_records(today_date: date):
    """Removes expired pre-booked leave entries and expired medical statuses."""
    today_str = today_date.strftime("%Y-%m-%d")
    changed = False
    for name in list(PREBOOKED_LEAVES.keys()):
        active = [e for e in PREBOOKED_LEAVES[name] if e.get("end", "") >= today_str]
        if len(active) != len(PREBOOKED_LEAVES[name]):
            changed = True
            if active:
                PREBOOKED_LEAVES[name] = active
            else:
                del PREBOOKED_LEAVES[name]

    for name in list(MEDICAL_STATUSES.keys()):
        if MEDICAL_STATUSES[name].get("until", "") < today_str:
            del MEDICAL_STATUSES[name]
            changed = True

    if changed:
        save_monthly_records()

def add_working_days(start_dt: date, extra_days: int) -> date:
    """Advances start_dt by extra_days skipping Saturdays, Sundays, and SG Public Holidays."""
    curr = start_dt
    added = 0
    while added < extra_days:
        curr += timedelta(days=1)
        if curr.weekday() < 5 and curr.strftime("%Y-%m-%d") not in SG_PUBLIC_HOLIDAYS:
            added += 1
    return curr

def count_working_days_between(start_dt: date, end_dt: date) -> int:
    """Counts working days strictly after start_dt up to end_dt."""
    if end_dt <= start_dt:
        return 0
    curr = start_dt
    count = 0
    while curr < end_dt:
        curr += timedelta(days=1)
        if curr.weekday() < 5 and curr.strftime("%Y-%m-%d") not in SG_PUBLIC_HOLIDAYS:
            count += 1
    return count

def compute_current_streaks() -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    """Scans chronological logs across all saved months to find consecutive PRESENT and MC/RSO/RSI streaks."""
    all_days = {}
    for m_key, m_val in monthly_records.items():
        if m_key.startswith("_") or not isinstance(m_val, dict):
            continue
        for d_str, day_map in m_val.items():
            if isinstance(day_map, dict):
                all_days[d_str] = day_map

    sorted_dates = sorted(all_days.keys())
    present_streaks = []
    mc_streaks = []

    for person in ROSTER:
        p_streak = 0
        m_streak = 0
        for d_str in reversed(sorted_dates):
            disp = all_days[d_str].get(person)
            if not disp or disp in ("-", "PH"):
                continue
            base_key = disp.split(" (")[0]
            if base_key == "PRESENT":
                if m_streak > 0:
                    break
                p_streak += 1
            elif base_key in ("MC", "RSO", "RSI"):
                if p_streak > 0:
                    break
                m_streak += 1
            else:
                break

        if p_streak >= 5:
            present_streaks.append((p_streak, person))
        if m_streak >= 3:
            mc_streaks.append((m_streak, person))

    present_streaks.sort(key=lambda x: (-x[0], x[1]))
    mc_streaks.sort(key=lambda x: (-x[0], x[1]))
    return present_streaks, mc_streaks

async def record_vote(roster_name: str, status_key: str, status_display: str, bot=None, is_admin_override: bool = False):
    """Saves a roster member's vote, records reaction speed, handles post-7:30 AM late lock, and sends alerts."""
    now_sgt = datetime.now(SGT)
    prev_entry = attendance_records.get(roster_name)
    prev_status = prev_entry["status_display"] if prev_entry else "NO RESPONSE"
    is_first_vote_today = prev_entry is None

    # If summary was already sent (past 7:30 AM) and user taps PRESENT, auto-log as Late with timestamp
    if summary_sent_for_current_poll and not is_admin_override and status_key == "PRESENT":
        time_voted = now_sgt.strftime("%I:%M %p").lstrip("0")
        status_key = "Late"
        status_display = f"Late (Voted {time_voted})"

    attendance_records[roster_name] = {
        "name": roster_name,
        "status_key": status_key,
        "status_display": status_display,
    }

    poll_dt = current_poll_date or now_sgt.date()
    month_key = poll_dt.strftime("%Y-%m")
    day_key = poll_dt.strftime("%Y-%m-%d")

    monthly_records.setdefault(month_key, {}).setdefault(day_key, {})[roster_name] = status_display

    # Record voting reaction speed (in seconds) on first manual vote for the active poll
    if is_first_vote_today and not is_admin_override and current_poll_sent_ts:
        elapsed = max(0.5, round(now_sgt.timestamp() - current_poll_sent_ts, 1))
        VOTE_SPEED_LOG.setdefault(month_key, {}).setdefault(roster_name, []).append(elapsed)

    save_monthly_records()

    # Alert group if someone changes/submits status AFTER the 7:30 AM summary was sent
    if bot and summary_sent_for_current_poll and not is_admin_override and prev_status != status_display:
        try:
            await bot.send_message(
                chat_id=TARGET_CHAT_ID,
                text=f"🔄 *Late Update:* `{roster_name}` changed status from `{escape_md(prev_status)}` → `{escape_md(status_display)}`",
                parse_mode="Markdown"
            )
        except TelegramError:
            pass

    return status_key, status_display

def build_poll_text() -> str:
    """Builds the poll message text including the live real-time status board and [LD] badges."""
    poll_dt = current_poll_date or (datetime.now(SGT) + timedelta(days=1)).date()
    target_date_str = poll_dt.strftime("%A, %d %b %Y").upper()

    grouped = {}
    for name in ROSTER:
        if name in attendance_records:
            disp = attendance_records[name]["status_display"]
            base_key = attendance_records[name]["status_key"]
            badge = get_active_med_badge(name, poll_dt)
            grouped.setdefault((base_key, disp), []).append(f"{name}{badge}")

    pending_names = [f"{name}{get_active_med_badge(name, poll_dt)}" for name in ROSTER if name not in attendance_records]

    lines = [
        f"📌 *DAILY ATTENDANCE DECLARATION*",
        f"📅 *FOR: {target_date_str}*",
        f"═══════════════════════════",
    ]

    if grouped:
        lines.append(f"📋 *LIVE RESPONSES ({len(attendance_records)}/{len(ROSTER)}):*")
        for (base_key, disp), names in grouped.items():
            emoji = STATUS_CONFIG.get(base_key, {}).get("emoji", "🔹")
            safe_disp = escape_md(disp)
            lines.append(f"{emoji} *{safe_disp}* ({len(names)}): {', '.join(names)}")
        lines.append("")

    if pending_names:
        lines.append(f"⏳ *Pending ({len(pending_names)}):* {', '.join(pending_names)}")
    else:
        lines.append(f"✅ *All {len(ROSTER)} personnel have responded!*")

    lines.append("───────────────────────────")
    lines.append("Tap an option below to declare or update your status:")
    return "\n".join(lines)

def build_poll_keyboard():
    """Generates inline buttons in a clean 2-column layout with live counters."""
    counts = {}
    for record in attendance_records.values():
        st = record["status_key"]
        counts[st] = counts.get(st, 0) + 1

    keyboard = []
    items = list(STATUS_CONFIG.items())

    for i in range(0, len(items), 2):
        row = []
        key1, cfg1 = items[i]
        c1 = counts.get(key1, 0)
        row.append(
            InlineKeyboardButton(
                f"{cfg1['emoji']} {key1} ({c1})" if c1 > 0 else f"{cfg1['emoji']} {key1}",
                callback_data=f"att_{key1}"
            )
        )
        if i + 1 < len(items):
            key2, cfg2 = items[i + 1]
            c2 = counts.get(key2, 0)
            row.append(
                InlineKeyboardButton(
                    f"{cfg2['emoji']} {key2} ({c2})" if c2 > 0 else f"{cfg2['emoji']} {key2}",
                    callback_data=f"att_{key2}"
                )
            )
        keyboard.append(row)

    return InlineKeyboardMarkup(keyboard)

def build_time_off_keyboard():
    """Generates quick selection buttons for private Time Off selection."""
    keyboard = []
    for i in range(0, len(TIME_OFF_PRESETS), 2):
        row = [InlineKeyboardButton(TIME_OFF_PRESETS[i], callback_data=f"timeoff_{TIME_OFF_PRESETS[i]}")]
        if i + 1 < len(TIME_OFF_PRESETS):
            row.append(InlineKeyboardButton(TIME_OFF_PRESETS[i+1], callback_data=f"timeoff_{TIME_OFF_PRESETS[i+1]}"))
        keyboard.append(row)

    keyboard.append([InlineKeyboardButton("✍️ Custom Time", callback_data="timeoff_custom")])
    return InlineKeyboardMarkup(keyboard)

def build_mc_duration_keyboard(med_type: str):
    """Quick buttons to pre-book multi-day MC / RSO via DM."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("1 Day (Today Only)", callback_data=f"mcdays_{med_type}_1"),
            InlineKeyboardButton("2 Days", callback_data=f"mcdays_{med_type}_2"),
        ],
        [
            InlineKeyboardButton("3 Days", callback_data=f"mcdays_{med_type}_3"),
            InlineKeyboardButton("4 Days", callback_data=f"mcdays_{med_type}_4"),
            InlineKeyboardButton("5 Days", callback_data=f"mcdays_{med_type}_5"),
        ],
    ])

def build_med_status_keyboard():
    """Prompts RSI/RSO users in DM if they were given LD or an excuse."""
    keyboard = [
        [InlineKeyboardButton("✅ None (No Status)", callback_data="medstat_NONE")],
    ]
    for i in range(0, len(MEDICAL_STATUS_PRESETS), 2):
        row = [InlineKeyboardButton(f"🩺 {MEDICAL_STATUS_PRESETS[i]}", callback_data=f"medstat_{MEDICAL_STATUS_PRESETS[i]}")]
        if i + 1 < len(MEDICAL_STATUS_PRESETS):
            row.append(InlineKeyboardButton(f"🩺 {MEDICAL_STATUS_PRESETS[i+1]}", callback_data=f"medstat_{MEDICAL_STATUS_PRESETS[i+1]}"))
        keyboard.append(row)
    keyboard.append([InlineKeyboardButton("✍️ Other Status", callback_data="medstat_CUSTOM")])
    return InlineKeyboardMarkup(keyboard)

def build_med_status_days_keyboard():
    """Duration picker for LD / Excused status."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("3 Days", callback_data="meddays_3"),
            InlineKeyboardButton("5 Days", callback_data="meddays_5"),
            InlineKeyboardButton("7 Days", callback_data="meddays_7"),
        ],
        [
            InlineKeyboardButton("14 Days", callback_data="meddays_14"),
            InlineKeyboardButton("30 Days", callback_data="meddays_30"),
            InlineKeyboardButton("84 Days", callback_data="meddays_84"),
        ],
    ])

def build_report_keyboard():
    """Adds Monthly Sheet, Personal Stats, and ORD Countdown buttons below the daily report."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Generate Monthly Attendance Sheet", callback_data="gen_monthly_sheet")],
        [
            InlineKeyboardButton("👤 My Stats", callback_data="my_personal_stats"),
            InlineKeyboardButton("🎖️ ORD Countdown", callback_data="view_ord_board"),
        ],
    ])

async def refresh_group_poll_message(bot):
    """Updates both the live status text and button counters on the active poll message."""
    if not current_poll_message_id:
        return
    try:
        await bot.edit_message_text(
            chat_id=TARGET_CHAT_ID,
            message_id=current_poll_message_id,
            text=build_poll_text(),
            reply_markup=build_poll_keyboard(),
            parse_mode="Markdown"
        )
    except TelegramError:
        pass

async def send_attendance_poll(context: ContextTypes.DEFAULT_TYPE, force: bool = False):
    """Sends the daily attendance poll, unpins the previous day's poll, and pins the new poll."""
    global current_poll_message_id, current_poll_date, current_poll_sent_ts, summary_sent_for_current_poll, announcement_sent

    now_sgt = datetime.now(SGT)
    target_dt = now_sgt + timedelta(days=1)
    target_date = target_dt.date()
    target_iso = target_date.strftime("%Y-%m-%d")

    # One-time "What's New" announcement ONLY for tonight (2026-11-29) using HTML so it cannot fail
    if now_sgt.strftime("%Y-%m-%d") == "2026-11-29" and not announcement_sent:
        announcement_sent = True
        update_notice = (
            "📢 <b>ATTENDANCE BOT UPDATES — WHAT'S NEW</b>\n\n"
            "We’ve upgraded the attendance bot with new tools for daily reporting, medical statuses, and ORD tracking:\n\n"
            "1. <b>Real-Time Live Board in the Poll</b>\n"
            "   • See <b>who has voted for what</b> and <b>who is still pending</b> directly inside the poll message as people click.\n\n"
            "2. <b>Working 7:15 AM Ping Reminders</b>\n"
            "   • Anyone who hasn't voted by <b>7:15 AM</b> will get properly tagged/notified 15 minutes before the poll closes.\n\n"
            "3. <b>Smarter Medical Tracking (MC, RSO, RSI &amp; MA)</b>\n"
            "   • <b>MC / RSO:</b> Prompts you in DM for <b>1–5 days</b> and auto-fills upcoming polls.\n"
            "   • <b>RSI / RSO:</b> Asks if you got <b>LD / Excused RMJ</b> and displays an <code>[LD]</code> badge next to your name until it expires (or set manually via <code>/status LD 7</code>).\n"
            "   • <b>MA:</b> Prompts you in DM for your appointment time &amp; clinic (e.g., <code>10:30 AM @ CGH</code>).\n\n"
            "4. <b>Pre-Book Multi-Day Leave / Courses (<code>/leave</code>)</b>\n"
            "   • Book block leave/courses once: <code>/leave 2026-12-01 to 2026-12-05 OS</code> (cancel via <code>/cancelleave</code>).\n\n"
            "5. <b>Post-7:30 AM Late Cutoff &amp; Admin Override (<code>/mark</code>)</b>\n"
            "   • Tapping <b>PRESENT</b> after 7:30 AM auto-logs as <b>Late (with timestamp)</b> and notifies the group.\n\n"
            "6. <b>ORD Countdown, Streaks &amp; Month-End Awards</b>\n"
            "   • Set your ORD date with <code>/setord YYYY-MM-DD</code> and view the leaderboard anytime via <code>/ord</code> or the <b>🎖️ ORD Countdown</b> button.\n"
            "   • Check active streaks anytime via <code>/streaks</code>, and look out for the month-end awards (<b>Chao Keng King</b>, <b>Ghost of the Month</b>, <b>Monday Blues</b>, and <b>Fastest Fingers</b>)!"
        )
        try:
            await context.bot.send_message(
                chat_id=TARGET_CHAT_ID,
                text=update_notice,
                parse_mode="HTML"
            )
        except TelegramError as e:
            logger.warning(f"Announcement failed: {e}")

    # Skip Singapore Public Holidays unless manually forced via /poll
    if not force and target_iso in SG_PUBLIC_HOLIDAYS:
        month_key = target_date.strftime("%Y-%m")
        for person in ROSTER:
            monthly_records.setdefault(month_key, {}).setdefault(target_iso, {})[person] = "PH"
        save_monthly_records()
        await context.bot.send_message(
            chat_id=TARGET_CHAT_ID,
            text=f"🇸🇬 *Public Holiday Tomorrow ({target_date.strftime('%d %b %Y')})* — No attendance poll needed!",
            parse_mode="Markdown"
        )
        return

    # Unpin previous day's poll before posting the new day's poll
    prev_pinned_id = current_poll_message_id or monthly_records.get("_pinned_poll_id")
    if prev_pinned_id:
        try:
            await context.bot.unpin_chat_message(
                chat_id=TARGET_CHAT_ID,
                message_id=prev_pinned_id
            )
        except TelegramError:
            pass

    attendance_records.clear()
    awaiting_custom_time.clear()
    awaiting_custom_others.clear()
    awaiting_ma_details.clear()
    awaiting_custom_med_status.clear()
    current_poll_date = target_date
    current_poll_sent_ts = now_sgt.timestamp()
    summary_sent_for_current_poll = False

    cleanup_expired_records(now_sgt.date())

    # Auto-fill anyone who has pre-booked leave/MC for tomorrow
    for person in ROSTER:
        prebooked = get_prebooked_status_for_date(person, target_date)
        if prebooked:
            st_key, st_disp = prebooked
            await record_vote(person, st_key, st_disp)

    msg = await context.bot.send_message(
        chat_id=TARGET_CHAT_ID,
        text=build_poll_text(),
        reply_markup=build_poll_keyboard(),
        parse_mode="Markdown"
    )
    current_poll_message_id = msg.message_id
    monthly_records["_pinned_poll_id"] = msg.message_id
    save_monthly_records()

    # Auto-pin the new day's poll silently
    try:
        await context.bot.pin_chat_message(
            chat_id=TARGET_CHAT_ID,
            message_id=msg.message_id,
            disable_notification=True
        )
    except TelegramError as e:
        logger.warning(f"Could not pin poll message (ensure bot has Pin Messages permission): {e}")

def get_personal_monthly_stats(roster_name: str, target_dt: datetime = None) -> str:
    """Computes a member's attendance breakdown for the current month."""
    now_sgt = target_dt or datetime.now(SGT)
    month_key = now_sgt.strftime("%Y-%m")
    month_label = now_sgt.strftime("%B %Y")
    month_data = monthly_records.get(month_key, {})

    p_count = 0
    l_count = 0
    m_count = 0
    late_count = 0
    nr_count = 0
    status_breakdown = {}

    for d_str in sorted(month_data.keys()):
        day_map = month_data[d_str]
        if not isinstance(day_map, dict):
            continue
        status_disp = day_map.get(roster_name)
        if not status_disp or status_disp in ("-", "PH"):
            continue
        if status_disp == "NO RESPONSE":
            nr_count += 1
            continue

        base_key = status_disp.split(" (")[0]
        status_breakdown[base_key] = status_breakdown.get(base_key, 0) + 1

        if base_key == "Late":
            late_count += 1
        cat = STATUS_CONFIG.get(base_key, {}).get("category", "leave")
        if cat == "present":
            p_count += 1
        elif cat == "medical":
            m_count += 1
        else:
            l_count += 1

    active_med = MEDICAL_STATUSES.get(roster_name)
    med_line = f"\n🩺 Active Status: {active_med['label']} (until {active_med['until']})" if isinstance(active_med, dict) else ""
    details = ", ".join(f"{k}: {v}" for k, v in status_breakdown.items()) or "None yet"

    return (
        f"👤 {roster_name} — {month_label}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🟢 Present: {p_count} day(s)\n"
        f"🌴 Leave / Off: {l_count} day(s)\n"
        f"🏥 Medical: {m_count} day(s)\n"
        f"⏰ Late: {late_count} day(s)\n"
        f"⚠️ No Response: {nr_count} day(s){med_line}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Breakdown: {details}"
    )

def build_ord_leaderboard_text() -> str:
    """Builds the ranked ORD countdown message with milestone celebrations."""
    today_dt = datetime.now(SGT).date()
    entries = []
    missing = []

    for name in ROSTER:
        ord_str = ORD_DATES.get(name)
        if not ord_str:
            missing.append(name)
            continue
        try:
            ord_dt = datetime.strptime(ord_str, "%Y-%m-%d").date()
            cal_days = (ord_dt - today_dt).days
            work_days = count_working_days_between(today_dt, ord_dt)
            entries.append((cal_days, work_days, name, ord_dt))
        except ValueError:
            missing.append(name)

    if not entries:
        return (
            "🎖️ *ORD COUNTDOWN LEADERBOARD*\n"
            "═══════════════════════════\n"
            "No ORD dates set yet!\n"
            "Set yours with: `/setord YYYY-MM-DD`\n"
            "Example: `/setord 2027-06-19`"
        )

    entries.sort(key=lambda x: x[0])
    lines = [
        f"🎖️ *ORD COUNTDOWN LEADERBOARD*",
        f"📅 *As of {today_dt.strftime('%d %b %Y')}*",
        f"═══════════════════════════\n",
    ]

    for idx, (cal_days, work_days, name, ord_dt) in enumerate(entries, start=1):
        date_lbl = ord_dt.strftime("%d %b %Y")
        if cal_days < 0:
            lines.append(f"🎉 *{name}* — *ALREADY ORD'D!* (`{date_lbl}`)")
        elif cal_days == 0:
            lines.append(f"🥳🔥 *{name}* — *HAPPY ORD TODAY!!* (`{date_lbl}`)")
        else:
            milestone = ""
            if cal_days == 100:
                milestone = " 💯 *100 DAYS TO ORD!*"
            elif cal_days == 50:
                milestone = " 🔥 *50 DAYS LEFT!*"
            elif cal_days == 30:
                milestone = " ⚡ *1 MONTH LEFT!*"
            elif cal_days <= 7:
                milestone = " 🚀 *FINAL WEEK!*"
            lines.append(
                f"{idx}. *{name}* (`{date_lbl}`)\n"
                f"    └ `{cal_days}` days (`{work_days}` working days){milestone}"
            )

    if missing:
        lines.append(f"\n❓ *Not Set:* {', '.join(missing)}")
        lines.append("_(Use `/setord YYYY-MM-DD` to add yours)_")

    return "\n".join(lines)

def build_month_end_awards_text(target_dt: datetime) -> str:
    """Builds the extra-sarcastic month-end awards with rotating random joke pools for every category."""
    month_key = target_dt.strftime("%Y-%m")
    month_label = target_dt.strftime("%B %Y")
    month_data = monthly_records.get(month_key, {})

    if not month_data:
        return ""

    perfect_legends = []
    chao_keng_list = []    # (med_days, name) -> Purely MC / RSO / RSI
    ghost_list = []        # (nr_days, name)  -> Purely NO RESPONSE
    late_list = []         # (late_days, name) -> Purely Late
    monday_blues_list = [] # (mon_mc, name)   -> MCs/RSOs/RSIs on Mondays
    friday_keng_list = []  # (fri_keng, name) -> MCs/Offs/Time Offs on Fridays

    for person in ROSTER:
        present_days = 0
        med_days = 0
        late_days = 0
        nr_days = 0
        mon_mc = 0
        fri_keng = 0
        active_days = 0

        for d_str, day_map in month_data.items():
            if not isinstance(day_map, dict):
                continue
            disp = day_map.get(person)
            if not disp or disp in ("-", "PH"):
                continue
            active_days += 1

            try:
                weekday = datetime.strptime(d_str, "%Y-%m-%d").weekday()  # 0=Mon, 4=Fri
            except ValueError:
                weekday = -1

            if disp == "NO RESPONSE":
                nr_days += 1
                continue

            base_key = disp.split(" (")[0]
            if base_key == "Late":
                late_days += 1
            elif base_key in ("MC", "RSO", "RSI"):
                med_days += 1
                if weekday == 0:
                    mon_mc += 1
                if weekday == 4:
                    fri_keng += 1
            elif base_key in ("PM OFF", "TIME OFF", "OFF", "AM OFF") and weekday == 4:
                fri_keng += 1
            elif STATUS_CONFIG.get(base_key, {}).get("category") == "present":
                present_days += 1

        if active_days == 0:
            continue

        if late_days == 0 and nr_days == 0 and med_days == 0:
            perfect_legends.append(f"`{person}` ({present_days}d)")

        if med_days > 0:
            chao_keng_list.append((med_days, person))
        if nr_days > 0:
            ghost_list.append((nr_days, person))
        if late_days > 0:
            late_list.append((late_days, person))
        if mon_mc > 0:
            monday_blues_list.append((mon_mc, person))
        if fri_keng > 0:
            friday_keng_list.append((fri_keng, person))

    chao_keng_list.sort(key=lambda x: (-x[0], x[1]))
    ghost_list.sort(key=lambda x: (-x[0], x[1]))
    late_list.sort(key=lambda x: (-x[0], x[1]))
    monday_blues_list.sort(key=lambda x: (-x[0], x[1]))
    friday_keng_list.sort(key=lambda x: (-x[0], x[1]))

    # Fastest Fingers First calculation
    speed_rankings = []
    month_speeds = VOTE_SPEED_LOG.get(month_key, {})
    for person, times in month_speeds.items():
        if isinstance(times, list) and len(times) >= 2:
            avg_sec = round(sum(times) / len(times), 1)
            speed_rankings.append((avg_sec, len(times), person))
    speed_rankings.sort(key=lambda x: (x[0], -x[1], x[2]))

    # Random joke pools for every single category
    ironman_success_pool = [
        "_Zero MCs, zero lates, zero ghosting. Please collect your Good Citizen Award at the gate._ 🫡",
        "_Do you guys even know where the polyclinic is, or are you built different?_ 🦾",
        "_Single-handedly carrying the entire section's attendance rate._ 🏆",
        "_Immune system powered by sheer willpower and kopi peng._ ☕",
    ]

    ironman_empty_pool = [
        "_0 survivors. Truly an inspiration to future generations._ 💀",
        "_Not a single survivor left standing. World-class section._ 🪦",
        "_Everyone took at least one L this month. Better luck next month!_ 😅",
    ]

    chao_keng_podium = [
        "🥇 *CHAO KENG KING*",
        "🥈 *MINISTER OF MC*",
        "🥉 *APPRENTICE SKIVER*",
    ]

    chao_keng_pools = [
        [
            "🏥 _Polyclinic Platinum Member — the MO already pre-signs his MC before he even sits down._",
            "🚑 _Single-handedly keeping SingHealth's GDP alive this month._",
            "👑 _Undefeated. Even the polyclinic queue number machine greets him by name._",
            "💉 _His HealthHub app has more check-ins than his actual attendance._",
        ],
        [
            "💊 _Collecting MCs like Pokémon cards. One more and he unlocks a free Panadol hamper._",
            "🩺 _So close to the throne, yet so far. Needs 2 more headaches next month._",
            "📋 _Knows the MO's lunch break timing better than his own timetable._",
            "🤒 _Silver medalist in tactical illness — still practicing for the gold._",
        ],
        [
            "🩹 _Still in training, but showing strong potential for next month's polyclinic speedrun._",
            "🌡️ _Bronze medalist in the art of strategic MC. Respectable effort._",
            "🧪 _Just warming up. Watch out for his comeback tour next month._",
            "🩹 _Rookie numbers compared to 1st place, but a solid podium finish._",
        ],
    ]

    zero_mc_pool = [
        "_Zero MCs all month — did SingHealth servers go down?!_ 🙌",
        "_Not a single MC taken! Did everyone suddenly become immortal?_ 🦸",
        "_Polyclinic doctors wondering where everybody went this month._ 🎉",
    ]

    ghost_roast_pool = [
        "_Allergic to clicking 1 button before 7:30 AM. Someone send a search party to check his pulse._",
        "_Uses Telegram strictly for decoration. Thumbs stop functioning every morning._",
        "_Witness Protection Program MVP — nobody knows if he's awake until 8:00 AM._",
        "_Phone permanently on Airplane Mode from 7:30 PM to 7:31 AM._",
    ]

    zero_ghost_pool = [
        "_Everyone actually used their thumbs this month! Unbelievable!_ 🎉",
        "_Zero ghosts! Nobody went MIA before 7:30 AM!_ 👏",
        "_100% voting discipline — even the chronic sleepers remembered to click!_ 🙌",
    ]

    late_roast_pool = [
        "_Treats 7:30 AM like a flexible advisory guideline. Phone alarm fighting for its life every morning._",
        "_Set 15 alarms and still lost to the snooze button._",
        "_Operates strictly on his own timezone (GMT +30 minutes)._",
        "_Wakes up at 7:31 AM just to test if the bot's Late detector still works._",
    ]

    monday_blues_pool = [
        "_Sudden mysterious fever every Sunday night around 9:00 PM._",
        "_Immune system officially clocks out every weekend and refuses to work Mondays._",
        "_Allergic to Monday morning parade._",
    ]

    friday_keng_pool = [
        "_Master of turning a 2-day weekend into a 3-day staycation._",
        "_Book-out starts early when you're a tactical genius._",
        "_Treats Friday like an optional bonus day._",
    ]

    speed_roast_pool = [
        "_Camp Wayang Speedrunner — finger literally hovering over Telegram at 7:29:59 PM._",
        "_Faster than a 5G connection. Did you even read the options before clicking?_ ⚡",
        "_Bot barely finished sending the message and he already voted._",
    ]

    lines = [
        f"🏅 *MONTHLY ATTENDANCE AWARDS — {month_label.upper()}*",
        f"═══════════════════════════\n",
        f"🏆 *100% IRONMAN LEGENDS (WAYANG / TRYHARD DIVISION):*",
    ]

    if perfect_legends:
        lines.append("    └ " + ", ".join(perfect_legends))
        lines.append(f"    {random.choice(ironman_success_pool)}")
    else:
        lines.append(f"    └ {random.choice(ironman_empty_pool)}")

    # 1. Purely MC / RSO / RSI
    lines.append("\n👑 *CHAO KENG HALL OF FAME (MC / RSO / RSI):*")
    if chao_keng_list:
        for i, (med_d, name) in enumerate(chao_keng_list[:3]):
            chosen_roast = random.choice(chao_keng_pools[i])
            lines.append(
                f"{chao_keng_podium[i]}: *{name}* ({med_d} MC/RSO/RSI days)\n"
                f"    └ {chosen_roast}"
            )
    else:
        lines.append(f"    └ {random.choice(zero_mc_pool)}")

    # 2. Purely NO RESPONSE (MIA / Ghost)
    lines.append("\n👻 *MISSING IN ACTION / GHOST AWARD (NO RESPONSE):*")
    if ghost_list:
        top_ghost_days, top_ghost_name = ghost_list[0]
        others = [f"`{n}` ({d}x)" for d, n in ghost_list[1:3]]
        lines.append(
            f"💀 *CHIEF PARANORMAL OFFICER:* *{top_ghost_name}* ({top_ghost_days}x MIA)\n"
            f"    └ {random.choice(ghost_roast_pool)}"
        )
        if others:
            lines.append(f"    └ *Fellow Ghosts:* {', '.join(others)}")
    else:
        lines.append(f"    └ {random.choice(zero_ghost_pool)}")

    # 3. Bonus: Monday Blues & Friday Keng Specialists
    if monday_blues_list:
        m_cnt, m_name = monday_blues_list[0]
        lines.append(
            f"\n😩 *MONDAY BLUES KING:* *{m_name}* ({m_cnt}x Monday MC/RSO/RSI)\n"
            f"    └ {random.choice(monday_blues_pool)}"
        )

    if friday_keng_list:
        f_cnt, f_name = friday_keng_list[0]
        lines.append(
            f"\n🌴 *TGIF WEEKEND EXTENDER:* *{f_name}* ({f_cnt}x Friday MC/Off)\n"
            f"    └ {random.choice(friday_keng_pool)}"
        )

    # 4. Bonus: Snooze Button Champion
    if late_list:
        top_late_days, top_late_name = late_list[0]
        lines.append(
            f"\n⏰ *NATIONAL SNOOZE BUTTON CHAMPION:* *{top_late_name}* ({top_late_days}x Late)\n"
            f"    └ {random.choice(late_roast_pool)}"
        )

    # 5. Bonus: Fastest Fingers First Speed Award
    if speed_rankings:
        best_sec, votes_cnt, fast_name = speed_rankings[0]
        lines.append(
            f"\n⚡ *FASTEST FINGERS ALIVE:* *{fast_name}* (Avg `{best_sec}s` across {votes_cnt} polls)\n"
            f"    └ {random.choice(speed_roast_pool)}"
        )

    return "\n".join(lines)

async def generate_and_send_monthly_sheet(bot, chat_id: int, target_dt: datetime = None, is_auto_month_end: bool = False):
    """Builds a clean CSV spreadsheet for the month's attendance across all 16 personnel."""
    now_sgt = target_dt or datetime.now(SGT)
    month_key = now_sgt.strftime("%Y-%m")
    month_label = now_sgt.strftime("%B %Y")
    filename = f"Attendance_{now_sgt.strftime('%B_%Y')}.csv"

    month_data = monthly_records.get(month_key, {})
    sorted_dates = sorted(k for k, v in month_data.items() if isinstance(v, dict))

    date_headers = []
    for d_str in sorted_dates:
        try:
            d_obj = datetime.strptime(d_str, "%Y-%m-%d")
            date_headers.append(d_obj.strftime("%d %b"))
        except ValueError:
            date_headers.append(d_str)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Name", "Present", "Leave / Off", "Medical", "No Response"] + date_headers)

    for person in ROSTER:
        p_count = 0
        l_count = 0
        m_count = 0
        nr_count = 0
        daily_cells = []

        for d_str in sorted_dates:
            status_disp = month_data.get(d_str, {}).get(person, "-")
            daily_cells.append(status_disp)

            if status_disp in ("-", "PH"):
                continue
            elif status_disp == "NO RESPONSE":
                nr_count += 1
            else:
                base_key = status_disp.split(" (")[0]
                cat = STATUS_CONFIG.get(base_key, {}).get("category", "leave")
                if cat == "present":
                    p_count += 1
                elif cat == "medical":
                    m_count += 1
                else:
                    l_count += 1

        writer.writerow([person, p_count, l_count, m_count, nr_count] + daily_cells)

    csv_bytes = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    csv_bytes.name = filename

    prefix = "🗓️ *AUTO MONTH-END REPORT*\n" if is_auto_month_end else ""
    caption = (
        f"{prefix}📊 *Monthly Attendance Sheet — {month_label}*\n"
        f"• *Strength:* {len(ROSTER)} Personnel\n"
        f"• *Days Logged:* {len(sorted_dates)} day(s)\n"
        f"_(Open in Excel or Google Sheets for full table view)_"
    )

    await bot.send_document(
        chat_id=chat_id,
        document=csv_bytes,
        filename=filename,
        caption=caption,
        parse_mode="Markdown"
    )

    awards_text = build_month_end_awards_text(now_sgt)
    if awards_text:
        await bot.send_message(
            chat_id=chat_id,
            text=awards_text,
            parse_mode="Markdown"
        )

async def check_and_send_month_end_report(context: ContextTypes.DEFAULT_TYPE):
    """Runs daily at 6:00 PM SGT; sends finalized monthly CSV & awards on the last day of the month."""
    now_sgt = datetime.now(SGT)
    tomorrow_sgt = now_sgt + timedelta(days=1)
    if tomorrow_sgt.day == 1:
        await generate_and_send_monthly_sheet(context.bot, TARGET_CHAT_ID, target_dt=now_sgt, is_auto_month_end=True)

async def handle_button_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles button clicks cleanly without freezing on rate limits."""
    query = update.callback_query
    user = query.from_user
    data = query.data

    if data == "gen_monthly_sheet":
        await query.answer("⏳ Generating monthly attendance sheet...", show_alert=False)
        target_chat = query.message.chat_id if query.message else TARGET_CHAT_ID
        await generate_and_send_monthly_sheet(context.bot, target_chat)
        return

    if data == "view_ord_board":
        await query.answer()
        target_chat = query.message.chat_id if query.message else TARGET_CHAT_ID
        await context.bot.send_message(
            chat_id=target_chat,
            text=build_ord_leaderboard_text(),
            parse_mode="Markdown"
        )
        return

    roster_name = resolve_roster_name(user)
    if not roster_name:
        await query.answer(
            f"⚠️ You are not in the {len(ROSTER)}-pax attendance roster.",
            show_alert=True
        )
        return

    if data == "my_personal_stats":
        stats_text = get_personal_monthly_stats(roster_name)
        await query.answer(stats_text, show_alert=True)
        return

    # Handle MC / RSO multi-day selection from DM
    if data.startswith("mcdays_"):
        parts = data.split("_")
        if len(parts) == 3:
            med_type = parts[1]
            num_days = int(parts[2])
            base_date = current_poll_date or datetime.now(SGT).date()

            if num_days == 1:
                await query.answer("Logged for 1 day only.")
                await query.edit_message_text(f"✅ *Confirmed:* `{med_type}` for 1 day (`{base_date.strftime('%d %b')}`).", parse_mode="Markdown")
            else:
                end_dt = add_working_days(base_date, num_days - 1)
                start_str = base_date.strftime("%Y-%m-%d")
                end_str = end_dt.strftime("%Y-%m-%d")

                PREBOOKED_LEAVES.setdefault(roster_name, []).append({
                    "start": start_str,
                    "end": end_str,
                    "status_key": med_type,
                    "status_display": med_type,
                })
                save_monthly_records()
                await trigger_silent_cloud_backup(context.bot, f"{roster_name} {num_days}d {med_type}")

                await query.answer(f"Pre-booked {med_type} for {num_days} days!")
                await query.edit_message_text(
                    f"✅ *{num_days}-Day {med_type} Pre-Booked!*\n"
                    f"• *Dates:* `{start_str}` to `{end_str}`\n"
                    f"_(Future polls will auto-fill {med_type} and skip morning reminders)_",
                    parse_mode="Markdown"
                )

            if med_type == "RSO":
                await context.bot.send_message(
                    chat_id=user.id,
                    text="🩺 *Did the doctor give you any Medical Status (e.g. LD / Excused RMJ)?*",
                    reply_markup=build_med_status_keyboard(),
                    parse_mode="Markdown"
                )
        return

    # Handle Medical Status selection (LD / Excused RMJ / etc.)
    if data.startswith("medstat_"):
        chosen = data.replace("medstat_", "")
        if chosen == "NONE":
            await query.answer("No medical status logged.")
            await query.edit_message_text("👍 Got it — no LD/excuse status logged.")
            return
        if chosen == "CUSTOM":
            awaiting_custom_med_status.add(user.id)
            await query.answer()
            await query.edit_message_text(
                "✍️ Please type your medical status (e.g., `Excused Boots` or `Light Duty`):",
                parse_mode="Markdown"
            )
            return

        pending_med_status_label[user.id] = chosen
        await query.answer()
        await query.edit_message_text(
            f"📅 How many days is your *{chosen}* valid for?",
            reply_markup=build_med_status_days_keyboard(),
            parse_mode="Markdown"
        )
        return

    if data.startswith("meddays_"):
        days_valid = int(data.replace("meddays_", ""))
        label = pending_med_status_label.pop(user.id, "LD")
        start_dt = current_poll_date or datetime.now(SGT).date()
        until_dt = start_dt + timedelta(days=days_valid - 1)
        until_str = until_dt.strftime("%Y-%m-%d")

        MEDICAL_STATUSES[roster_name] = {"label": label, "until": until_str}
        save_monthly_records()
        await trigger_silent_cloud_backup(context.bot, f"{roster_name} {label}")

        await query.answer(f"Logged {label} until {until_str}")
        await query.edit_message_text(
            f"✅ *Medical Status Recorded:* `{label}`\n"
            f"• *Valid Until:* `{until_str}` ({days_valid} days)\n"
            f"_(A `[{label}]` badge will show next to your name until expiry)_",
            parse_mode="Markdown"
        )
        await refresh_group_poll_message(context.bot)
        return

    # User clicked "TIME OFF" -> Send DM
    if data == "att_TIME OFF":
        try:
            await context.bot.send_message(
                chat_id=user.id,
                text="⏱️ *Select your Time Off duration:*",
                reply_markup=build_time_off_keyboard(),
                parse_mode="Markdown"
            )
            await query.answer("📩 Sent options to your private chat with the bot!", show_alert=True)
        except Exception:
            await query.answer(
                "⚠️ Bot couldn't DM you! Please tap the bot's profile and press Start.\nAlternatively, reply here with: /time 11 AM",
                show_alert=True
            )
        return

    # User clicked "MA" -> Prompt for Time & Location in DM
    if data == "att_MA":
        awaiting_ma_details.add(user.id)
        try:
            await context.bot.send_message(
                chat_id=user.id,
                text=(
                    f"💉 *Medical Appointment (MA) for {roster_name}:*\n\n"
                    f"Please reply with your *appointment time & location* (e.g. `10:30 AM @ CGH` or `2:00 PM @ Polyclinic`)."
                ),
                parse_mode="Markdown"
            )
            await query.answer("📩 Sent MA prompt to your private chat with the bot!", show_alert=True)
        except Exception:
            await query.answer(
                "⚠️ Bot couldn't DM you! Please tap the bot's profile and press Start.\nAlternatively, reply here with: /ma 10:30 AM @ CGH",
                show_alert=True
            )
        return

    # User clicked "Others" -> Prompt via DM
    if data == "att_Others":
        awaiting_custom_others.add(user.id)
        try:
            await context.bot.send_message(
                chat_id=user.id,
                text=(
                    f"❓ *Custom Status for {roster_name}:*\n\n"
                    f"Please reply with *ANY reason* you want (e.g. `In-Camp Training`, `Off-in-Lieu`, `Personal Matters`)."
                ),
                parse_mode="Markdown"
            )
            await query.answer("📩 Sent prompt to your private chat with the bot!", show_alert=True)
        except Exception:
            await query.answer(
                "⚠️ Bot couldn't DM you! Please tap the bot's profile and press Start.\nAlternatively, reply here with: /other Your Reason",
                show_alert=True
            )
        return

    # Handle Private Time Off selection
    if data.startswith("timeoff_"):
        sub_action = data.replace("timeoff_", "")

        if sub_action == "custom":
            awaiting_custom_time.add(user.id)
            await query.answer()
            await query.edit_message_text(
                text=(
                    f"⏱️ *Custom Time Off for {roster_name}:*\n\n"
                    f"Please reply here or in the group with your time (e.g., `11:30 AM` or `/time 10:00`)."
                ),
                parse_mode="Markdown"
            )
            return

        time_detail = f"TIME OFF ({sub_action})"
        await record_vote(roster_name, "TIME OFF", time_detail, bot=context.bot)
        await query.answer(text=f"⏱️ Logged: {time_detail}", show_alert=False)
        await query.edit_message_text(f"✅ *Recorded:* `{time_detail}`", parse_mode="Markdown")
        await refresh_group_poll_message(context.bot)
        return

    # Standard Button Click in Group
    raw_status = data.replace("att_", "")
    final_key, final_disp = await record_vote(roster_name, raw_status, raw_status, bot=context.bot)

    emoji = STATUS_CONFIG.get(final_key, {}).get("emoji", "👍")
    if final_key == "Late" and raw_status == "PRESENT":
        await query.answer(
            text=f"⏰ Past 7:30 AM cutoff — Logged as: {final_disp}",
            show_alert=True
        )
    else:
        await query.answer(text=f"{emoji} Logged: {final_disp} ({roster_name})", show_alert=False)

    await refresh_group_poll_message(context.bot)

    if raw_status in ("MC", "RSO"):
        try:
            await context.bot.send_message(
                chat_id=user.id,
                text=(
                    f"🤒 *Get well soon, {roster_name}!*\n"
                    f"How many working days is your *{raw_status}* for? (Select 2+ days to auto-fill upcoming polls):"
                ),
                reply_markup=build_mc_duration_keyboard(raw_status),
                parse_mode="Markdown"
            )
        except Exception:
            pass

    elif raw_status == "RSI":
        try:
            await context.bot.send_message(
                chat_id=user.id,
                text=(
                    f"🩺 *RSI Logged for {roster_name}*\n"
                    f"Did the MO give you any Medical Status (e.g. LD / Excused RMJ)?"
                ),
                reply_markup=build_med_status_keyboard(),
                parse_mode="Markdown"
            )
        except Exception:
            pass

async def handle_private_text_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles direct plain-text messages sent to the bot for MA, custom status, Others, or Time Off."""
    user = update.message.from_user
    roster_name = resolve_roster_name(user)
    if not roster_name:
        return

    text = escape_md(update.message.text.strip())

    if user.id in awaiting_ma_details:
        ma_detail = f"MA ({text})"
        await record_vote(roster_name, "MA", ma_detail, bot=context.bot)
        awaiting_ma_details.remove(user.id)

        await update.message.reply_text(
            f"✅ *Recorded for {roster_name}:* `{ma_detail}`",
            parse_mode="Markdown"
        )
        await refresh_group_poll_message(context.bot)
        return

    if user.id in awaiting_custom_med_status:
        awaiting_custom_med_status.remove(user.id)
        pending_med_status_label[user.id] = text
        await update.message.reply_text(
            f"📅 How many days is your *{text}* valid for?",
            reply_markup=build_med_status_days_keyboard(),
            parse_mode="Markdown"
        )
        return

    if user.id in awaiting_custom_time:
        time_detail = f"TIME OFF (Until {text})"
        await record_vote(roster_name, "TIME OFF", time_detail, bot=context.bot)
        awaiting_custom_time.remove(user.id)

        await update.message.reply_text(
            f"✅ *Recorded for {roster_name}:* `{time_detail}`",
            parse_mode="Markdown"
        )
        await refresh_group_poll_message(context.bot)
        return

    if user.id in awaiting_custom_others or update.message.chat.type == "private":
        other_detail = f"Others ({text})"
        await record_vote(roster_name, "Others", other_detail, bot=context.bot)
        if user.id in awaiting_custom_others:
            awaiting_custom_others.remove(user.id)

        await update.message.reply_text(
            f"✅ *Recorded for {roster_name}:* `{other_detail}`",
            parse_mode="Markdown"
        )
        await refresh_group_poll_message(context.bot)

async def handle_backup_restore_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Restores monthly_attendance.json when a backup JSON file is uploaded in DM."""
    if update.message.chat.type != "private":
        return
    doc = update.message.document
    if not doc or not doc.file_name.endswith(".json"):
        return

    try:
        tg_file = await context.bot.get_file(doc.file_id)
        raw_bytes = await tg_file.download_as_bytearray()
        restored = json.loads(raw_bytes.decode("utf-8"))

        if not isinstance(restored, dict):
            raise ValueError("Invalid JSON format")

        monthly_records.clear()
        monthly_records.update(restored)
        save_monthly_records()

        global ROSTER_USER_INFO, PREBOOKED_LEAVES, MEDICAL_STATUSES, ORD_DATES, VOTE_SPEED_LOG
        ROSTER_USER_INFO = monthly_records.setdefault("_user_info", {})
        PREBOOKED_LEAVES = monthly_records.setdefault("_prebooked_leaves", {})
        MEDICAL_STATUSES = monthly_records.setdefault("_medical_statuses", {})
        ORD_DATES = monthly_records.setdefault("_ord_dates", {})
        VOTE_SPEED_LOG = monthly_records.setdefault("_vote_speeds", {})
        for name, info in ROSTER_USER_INFO.items():
            if isinstance(info, dict) and info.get("id"):
                USER_ID_MAP[info["id"]] = name

        await update.message.reply_text(
            f"✅ *Backup Restored!*\n"
            f"• User IDs loaded: `{len(ROSTER_USER_INFO)}`\n"
            f"• ORD dates loaded: `{len(ORD_DATES)}`\n"
            f"• Active leave bookings: `{sum(len(v) for v in PREBOOKED_LEAVES.values())}`",
            parse_mode="Markdown"
        )
    except Exception as e:
        await update.message.reply_text(f"⚠️ Failed to restore backup: `{e}`", parse_mode="Markdown")

async def handle_custom_time_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    roster_name = resolve_roster_name(user)
    if not roster_name:
        return

    if not context.args:
        await update.message.reply_text("⚠️ Please specify a time. Example: `/time 11:30 AM`", parse_mode="Markdown")
        return

    time_str = escape_md(" ".join(context.args))
    time_detail = f"TIME OFF (Until {time_str})"
    await record_vote(roster_name, "TIME OFF", time_detail, bot=context.bot)

    if user.id in awaiting_custom_time:
        awaiting_custom_time.remove(user.id)

    await update.message.reply_text(
        f"✅ *Recorded for {roster_name}:* `{time_detail}`",
        parse_mode="Markdown"
    )
    await refresh_group_poll_message(context.bot)

async def handle_ma_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Fallback group/DM command for MA: /ma 10:30 AM @ CGH"""
    user = update.message.from_user
    roster_name = resolve_roster_name(user)
    if not roster_name:
        return

    if not context.args:
        await update.message.reply_text("⚠️ Please specify time & clinic. Example: `/ma 10:30 AM @ CGH`", parse_mode="Markdown")
        return

    ma_str = escape_md(" ".join(context.args))
    ma_detail = f"MA ({ma_str})"
    await record_vote(roster_name, "MA", ma_detail, bot=context.bot)

    if user.id in awaiting_ma_details:
        awaiting_ma_details.remove(user.id)

    await update.message.reply_text(
        f"✅ *Recorded for {roster_name}:* `{ma_detail}`",
        parse_mode="Markdown"
    )
    await refresh_group_poll_message(context.bot)

async def handle_custom_other_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    roster_name = resolve_roster_name(user)
    if not roster_name:
        return

    if not context.args:
        await update.message.reply_text("⚠️ Please specify your status. Example: `/other Off-in-Lieu`", parse_mode="Markdown")
        return

    other_reason = escape_md(" ".join(context.args))
    other_detail = f"Others ({other_reason})"
    await record_vote(roster_name, "Others", other_detail, bot=context.bot)

    if user.id in awaiting_custom_others:
        awaiting_custom_others.remove(user.id)

    await update.message.reply_text(
        f"✅ *Recorded for {roster_name}:* `{other_detail}`",
        parse_mode="Markdown"
    )
    await refresh_group_poll_message(context.bot)

# Manual Medical Status commands (/status, /ld, /clearstatus)
async def set_med_status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text(
            "⚠️ *Usage:* `/status <StatusLabel> <Days>`\n"
            "Example: `/status LD 7` or `/status Zane Excused RMJ 14`",
            parse_mode="Markdown"
        )
        return

    maybe_member, rem_args = parse_member_prefix(args)
    if maybe_member:
        target_person = maybe_member
    else:
        target_person = resolve_roster_name(user)
        rem_args = args

    if not target_person or len(rem_args) < 2 or not rem_args[-1].isdigit():
        await update.message.reply_text("⚠️ End the command with the number of days (e.g. `/status LD 7`).", parse_mode="Markdown")
        return

    days_valid = int(rem_args[-1])
    label = escape_md(" ".join(rem_args[:-1]).strip())
    start_dt = current_poll_date or datetime.now(SGT).date()
    until_dt = start_dt + timedelta(days=max(1, days_valid) - 1)
    until_str = until_dt.strftime("%Y-%m-%d")

    MEDICAL_STATUSES[target_person] = {"label": label, "until": until_str}
    save_monthly_records()
    await refresh_group_poll_message(context.bot)
    await trigger_silent_cloud_backup(context.bot, f"Status {target_person}")

    await update.message.reply_text(
        f"🩺 *Medical Status Updated:* `{target_person}` → `[{label}]` (until `{until_str}`)",
        parse_mode="Markdown"
    )

async def clear_med_status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    target_person = match_roster_by_text(" ".join(context.args)) if context.args else resolve_roster_name(update.message.from_user)
    if not target_person:
        return
    if target_person in MEDICAL_STATUSES:
        del MEDICAL_STATUSES[target_person]
        save_monthly_records()
        await refresh_group_poll_message(context.bot)
        await trigger_silent_cloud_backup(context.bot, f"ClearStatus {target_person}")
        await update.message.reply_text(f"🗑️ Cleared medical status badge for `{target_person}`.", parse_mode="Markdown")
    else:
        await update.message.reply_text(f"ℹ️ No active medical status found for `{target_person}`.", parse_mode="Markdown")

# ORD Countdown Commands (/setord, /ord)
async def set_ord_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    if not args:
        await update.message.reply_text(
            "⚠️ *Usage:* `/setord YYYY-MM-DD` or `/setord Name YYYY-MM-DD`\nExample: `/setord 2027-06-19`",
            parse_mode="Markdown"
        )
        return

    maybe_member, rem_args = parse_member_prefix(args)
    if maybe_member and len(rem_args) >= 1:
        target_person = maybe_member
        date_str = rem_args[0]
    else:
        target_person = resolve_roster_name(update.message.from_user)
        date_str = args[0]

    if not target_person:
        await update.message.reply_text("⚠️ Could not identify roster member.", parse_mode="Markdown")
        return

    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        await update.message.reply_text("⚠️ Invalid date format. Use `YYYY-MM-DD` (e.g. `2027-06-19`).", parse_mode="Markdown")
        return

    ORD_DATES[target_person] = date_str
    save_monthly_records()
    await trigger_silent_cloud_backup(context.bot, f"ORD {target_person}")
    await update.message.reply_text(
        f"🎖️ *ORD Date Saved:* `{target_person}` → `{date_str}`",
        parse_mode="Markdown"
    )

async def ord_leaderboard_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(build_ord_leaderboard_text(), parse_mode="Markdown")

async def prebook_leave_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.message.from_user
    args = context.args or []

    if len(args) < 4:
        await update.message.reply_text(
            "⚠️ *Usage:*\n"
            "`/leave YYYY-MM-DD to YYYY-MM-DD STATUS`\n"
            "Example: `/leave 2026-12-01 to 2026-12-05 OS`\n"
            "Or for someone else: `/leave Zane 2026-12-01 to 2026-12-05 OC`",
            parse_mode="Markdown"
        )
        return

    maybe_member, date_args = parse_member_prefix(args)
    if maybe_member:
        target_person = maybe_member
    else:
        target_person = resolve_roster_name(user)
        date_args = args

    if not target_person:
        await update.message.reply_text("⚠️ Could not identify roster member.", parse_mode="Markdown")
        return

    if len(date_args) < 4 or date_args[1].lower() != "to":
        await update.message.reply_text("⚠️ Format must be: `YYYY-MM-DD to YYYY-MM-DD STATUS`", parse_mode="Markdown")
        return

    start_str, end_str = date_args[0], date_args[2]
    raw_status = escape_md(" ".join(date_args[3:]).strip())

    try:
        start_dt = datetime.strptime(start_str, "%Y-%m-%d").date()
        end_dt = datetime.strptime(end_str, "%Y-%m-%d").date()
        if end_dt < start_dt:
            raise ValueError("End date is before start date")
    except ValueError:
        await update.message.reply_text("⚠️ Invalid dates. Use `YYYY-MM-DD` (e.g. `2026-12-01`).", parse_mode="Markdown")
        return

    matched_key = next((k for k in STATUS_CONFIG if k.lower() == raw_status.lower()), None)
    if matched_key:
        status_key = matched_key
        status_display = matched_key
    else:
        status_key = "Others"
        status_display = f"Others ({raw_status})"

    PREBOOKED_LEAVES.setdefault(target_person, []).append({
        "start": start_str,
        "end": end_str,
        "status_key": status_key,
        "status_display": status_display,
    })
    save_monthly_records()

    if current_poll_date and start_dt <= current_poll_date <= end_dt:
        await record_vote(target_person, status_key, status_display, is_admin_override=True)
        await refresh_group_poll_message(context.bot)

    await trigger_silent_cloud_backup(context.bot, f"Leave {target_person}")

    await update.message.reply_text(
        f"✅ *Pre-booked Leave Saved*\n"
        f"• *Personnel:* `{target_person}`\n"
        f"• *Dates:* `{start_str}` to `{end_str}`\n"
        f"• *Status:* `{status_display}`\n"
        f"_(Will auto-fill daily polls and skip 7:15 AM reminders)_",
        parse_mode="Markdown"
    )

async def cancel_leave_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    target_person = match_roster_by_text(" ".join(context.args)) if context.args else resolve_roster_name(update.message.from_user)
    if not target_person:
        return
    if target_person in PREBOOKED_LEAVES:
        del PREBOOKED_LEAVES[target_person]
        save_monthly_records()
        await trigger_silent_cloud_backup(context.bot, f"CancelLeave {target_person}")
        await update.message.reply_text(f"🗑️ Cleared all pre-booked leave for `{target_person}`.", parse_mode="Markdown")
    else:
        await update.message.reply_text(f"ℹ️ No pre-booked leave found for `{target_person}`.", parse_mode="Markdown")

async def admin_mark_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text(
            "⚠️ *Usage:* `/mark <Name> <Status>`\nExample: `/mark Zane MC` or `/mark Aliff PRESENT`",
            parse_mode="Markdown"
        )
        return

    target_person, status_args = parse_member_prefix(args)
    if not target_person or not status_args:
        await update.message.reply_text(f"⚠️ `{args[0]}` is not in the {len(ROSTER)}-pax roster (or missing status).", parse_mode="Markdown")
        return

    raw_status = escape_md(" ".join(status_args).strip())
    matched_key = next((k for k in STATUS_CONFIG if k.lower() == raw_status.lower()), None)
    if matched_key:
        status_key = matched_key
        status_display = matched_key
    elif raw_status.upper().startswith("TIME OFF"):
        status_key = "TIME OFF"
        detail = raw_status[8:].strip(" ()")
        status_display = f"TIME OFF ({detail})" if detail else "TIME OFF"
    else:
        status_key = "Others"
        status_display = f"Others ({raw_status})"

    await record_vote(target_person, status_key, status_display, is_admin_override=True)
    await refresh_group_poll_message(context.bot)
    await trigger_silent_cloud_backup(context.bot, f"Mark {target_person}")

    await update.message.reply_text(
        f"🛠️ *Admin Override Logged:* `{target_person}` → `{status_display}`",
        parse_mode="Markdown"
    )

async def streaks_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays active PRESENT streaks (5+ days) and MC Hat-Tricks (3+ days)."""
    p_streaks, m_streaks = compute_current_streaks()
    lines = ["🔥 *ACTIVE ATTENDANCE & MC STREAKS*", "═══════════════════════════\n"]
    if m_streaks:
        lines.append("🎩 *MC HAT-TRICK WATCH (3+ CONSECUTIVE MCs):*")
        for cnt, name in m_streaks:
            lines.append(f"    └ 🤒 *{name}* — `{cnt} straight sick days`")
        lines.append("")
    if p_streaks:
        lines.append("🔥 *ON-FIRE ATTENDANCE STREAKS (5+ DAYS):*")
        for cnt, name in p_streaks:
            lines.append(f"    └ 🟢 *{name}* — `{cnt} days in a row`")
        lines.append("")
    if not m_streaks and not p_streaks:
        lines.append("_No active 5-day PRESENT streaks or 3-day MC hat-tricks yet!_")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")

async def send_consolidated_summary(context: ContextTypes.DEFAULT_TYPE, force: bool = False):
    """Sends a clean dashboard report showing responses, non-responders, streaks, and [LD] badges."""
    global summary_sent_for_current_poll

    now_sgt = datetime.now(SGT)
    today_iso = now_sgt.strftime("%Y-%m-%d")

    if not force and today_iso in SG_PUBLIC_HOLIDAYS:
        return

    summary_sent_for_current_poll = True
    today_str = now_sgt.strftime("%A, %d %b %Y").upper()
    report_dt = current_poll_date or now_sgt.date()

    chat_id = TARGET_CHAT_ID
    total_personnel = len(ROSTER)

    valid_records = {name: attendance_records[name] for name in ROSTER if name in attendance_records}
    no_response_names = [name for name in ROSTER if name not in valid_records]

    month_key = report_dt.strftime("%Y-%m")
    day_key = report_dt.strftime("%Y-%m-%d")
    for name in no_response_names:
        monthly_records.setdefault(month_key, {}).setdefault(day_key, {}).setdefault(name, "NO RESPONSE")
    save_monthly_records()

    total_responses = len(valid_records)
    no_response_count = len(no_response_names)

    if not valid_records:
        no_resp_str = ", ".join(f"`{n}{get_active_med_badge(n, report_dt)}`" for n in no_response_names)
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                f"🚨 *DAILY ATTENDANCE REPORT*\n"
                f"📅 *DATE: {today_str}*\n"
                f"═══════════════════════════\n\n"
                f"⚠️ *STATUS:* No declarations submitted for today's attendance.\n"
                f"👥 *Total Strength:* `{total_personnel}`\n"
                f"⚠️ *No Response ({no_response_count}/{total_personnel} - 100%):*\n"
                f"    └ {no_resp_str}"
            ),
            reply_markup=build_report_keyboard(),
            parse_mode="Markdown"
        )
        return

    categorized = {}
    present_count = 0
    leave_count = 0
    medical_count = 0

    for entry in valid_records.values():
        disp = entry["status_display"]
        name = entry["name"]
        badge = get_active_med_badge(name, report_dt)
        categorized.setdefault(disp, []).append(f"{name}{badge}")

        base_key = entry["status_key"]
        cat = STATUS_CONFIG.get(base_key, {}).get("category", "leave")
        if cat == "present":
            present_count += 1
        elif cat == "medical":
            medical_count += 1
        else:
            leave_count += 1

    present_pct = int((present_count / total_personnel) * 100)
    absent_pct = int(((leave_count + medical_count) / total_personnel) * 100)
    no_response_pct = int((no_response_count / total_personnel) * 100)

    summary = (
        f"📊 *DAILY ATTENDANCE REPORT*\n"
        f"📅 *DATE: {today_str}*\n"
        f"═══════════════════════════\n\n"
        f"📈 *STRENGTH OVERVIEW*\n"
        f"• *Total Strength:* `{total_personnel}`\n"
        f"• *Present Strength:* `{present_count}/{total_personnel}` (`{present_pct}%`)\n"
        f"• *Absent / On Leave:* `{leave_count + medical_count}/{total_personnel}` (`{absent_pct}%`)\n"
        f"• *Poll Responses Received:* `{total_responses}/{total_personnel}`\n"
        f"• ⚠️ *No Response:* `{no_response_count}/{total_personnel}` (`{no_response_pct}%`)\n"
        f"───────────────────────────\n\n"
    )

    present_entries = []
    leave_entries = []
    medical_entries = []
    recorded_keys = set()

    for disp_status, names in categorized.items():
        count = len(names)
        base_key = disp_status.split(" (")[0]
        recorded_keys.add(base_key)

        cfg = STATUS_CONFIG.get(base_key, {"emoji": "🔹", "category": "leave"})
        emoji = cfg["emoji"]
        name_str = ", ".join(f"`{n}`" for n in names)

        entry_str = f"  {emoji} *{escape_md(disp_status)}* ({count}):\n    └ {name_str}"

        if cfg["category"] == "present":
            present_entries.append(entry_str)
        elif cfg["category"] == "medical":
            medical_entries.append(entry_str)
        else:
            leave_entries.append(entry_str)

    if present_entries:
        summary += "🟢 *PRESENT / ON DUTY*\n" + "\n\n".join(present_entries) + "\n\n"

    if leave_entries:
        summary += "🌅 *LEAVE / OFF / OVERSEAS*\n" + "\n\n".join(leave_entries) + "\n\n"

    if medical_entries:
        summary += "🔴 *MEDICAL / UNEXCUSED ABSENCE*\n" + "\n\n".join(medical_entries) + "\n\n"

    if no_response_names:
        pending_str = ", ".join(f"`{n}{get_active_med_badge(n, report_dt)}`" for n in no_response_names)
        summary += f"⚠️ *NO RESPONSE ({no_response_count}):*\n    └ {pending_str}\n\n"

    # Streak & Hat-Trick Callouts
    p_streaks, m_streaks = compute_current_streaks()
    if m_streaks:
        ht_str = ", ".join(f"`{n}` ({c}d)" for c, n in m_streaks)
        summary += f"🎩 *MC HAT-TRICK ALERT:* {ht_str}\n"
    if p_streaks:
        st_str = ", ".join(f"`{n}` ({c}d)" for c, n in p_streaks[:3])
        summary += f"🔥 *ON-FIRE STREAK:* {st_str}\n"
    if m_streaks or p_streaks:
        summary += "\n"

    nil_list = [key for key in STATUS_CONFIG if key not in recorded_keys]
    if nil_list:
        summary += f"⚪ *NIL REPORT:* `{', '.join(nil_list)}`\n\n"

    summary += (
        f"═══════════════════════════\n"
        f"⚡ _Generated at {now_sgt.strftime('%H:%M SGT')}_"
    )

    await context.bot.send_message(
        chat_id=chat_id,
        text=summary,
        reply_markup=build_report_keyboard(),
        parse_mode="Markdown"
    )

async def send_voting_reminder(context: ContextTypes.DEFAULT_TYPE, force: bool = False):
    """Sends a ping reminder to those who have not voted 15 minutes before the summary."""
    today_iso = datetime.now(SGT).strftime("%Y-%m-%d")
    if not force and today_iso in SG_PUBLIC_HOLIDAYS:
        return

    responded_names = set(attendance_records.keys())
    non_responders = [name for name in ROSTER if name not in responded_names]

    if not non_responders:
        return

    mentions = []
    for name in non_responders:
        safe_name = html.escape(name)
        user_info = ROSTER_USER_INFO.get(name)
        if isinstance(user_info, dict) and user_info.get("id"):
            mentions.append(f'<a href="tg://user?id={user_info["id"]}">{safe_name}</a>')
        elif isinstance(user_info, dict) and user_info.get("username"):
            mentions.append(f"@{html.escape(user_info['username'])}")
        else:
            mentions.append(f"<code>{safe_name}</code>")

    reminder_text = (
        f"⚠️ <b>Reminder:</b> Attendance poll will close in 15 minutes!\n"
        f"Please submit your attendance status if you haven't yet:\n"
        + ", ".join(mentions)
    )

    try:
        await context.bot.send_message(
            chat_id=TARGET_CHAT_ID,
            text=reminder_text,
            parse_mode="HTML"
        )
    except Exception as e:
        logger.warning(f"Failed to send reminder: {e}")

async def send_backup_to_admin(context: ContextTypes.DEFAULT_TYPE, chat_id: int = BACKUP_ADMIN_ID):
    """Sends monthly_attendance.json to admin DM so Render redeploys never lose data."""
    if not os.path.exists(MONTHLY_DB_FILE):
        save_monthly_records()
    try:
        with open(MONTHLY_DB_FILE, "rb") as f:
            await context.bot.send_document(
                chat_id=chat_id,
                document=f,
                filename=f"attendance_backup_{datetime.now(SGT).strftime('%Y%m%d')}.json",
                caption="💾 *Attendance Database Backup*\nForward this `.json` file back to the bot in DM anytime to restore.",
                parse_mode="Markdown"
            )
    except Exception as e:
        logger.warning(f"Backup failed: {e}")

# 3. Command Handlers
async def test_poll_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_attendance_poll(context, force=True)

async def trigger_summary_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_consolidated_summary(context, force=True)

async def test_reminder_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_voting_reminder(context, force=True)

async def my_stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    roster_name = resolve_roster_name(update.message.from_user)
    if not roster_name:
        return
    await update.message.reply_text(f"```\n{get_personal_monthly_stats(roster_name)}\n```", parse_mode="Markdown")

async def backup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_backup_to_admin(context, chat_id=update.effective_chat.id)

async def get_ids_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = []
    for name in ROSTER:
        info = ROSTER_USER_INFO.get(name)
        if isinstance(info, dict) and info.get("id"):
            lines.append(f'{info["id"]}: "{name}",')
    if lines:
        text = "Copy this into USER_ID_MAP:\n\nUSER_ID_MAP = {\n    " + "\n    ".join(lines) + "\n}"
    else:
        text = "No user IDs captured yet."
    await update.message.reply_text(text)

async def monthly_sheet_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await generate_and_send_monthly_sheet(context.bot, update.effective_chat.id)

def main():
    app = Application.builder().token(BOT_TOKEN).build()

    # Callback & Voting Handlers
    app.add_handler(CallbackQueryHandler(handle_button_click))
    app.add_handler(CommandHandler("time", handle_custom_time_cmd))
    app.add_handler(CommandHandler("ma", handle_ma_cmd))
    app.add_handler(CommandHandler("other", handle_custom_other_cmd))

    # Leave, Medical Status, ORD, Streaks & Admin Commands
    app.add_handler(CommandHandler("leave", prebook_leave_cmd))
    app.add_handler(CommandHandler("cancelleave", cancel_leave_cmd))
    app.add_handler(CommandHandler(["status", "ld"], set_med_status_cmd))
    app.add_handler(CommandHandler("clearstatus", clear_med_status_cmd))
    app.add_handler(CommandHandler("setord", set_ord_cmd))
    app.add_handler(CommandHandler("ord", ord_leaderboard_cmd))
    app.add_handler(CommandHandler("streaks", streaks_cmd))
    app.add_handler(CommandHandler("mark", admin_mark_cmd))
    app.add_handler(CommandHandler("mystats", my_stats_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))

    # Manual triggers & utilities
    app.add_handler(CommandHandler(["poll", "testpoll"], test_poll_cmd))
    app.add_handler(CommandHandler(["summary", "testsummary"], trigger_summary_cmd))
    app.add_handler(CommandHandler("testreminder", test_reminder_cmd))
    app.add_handler(CommandHandler("getids", get_ids_cmd))
    app.add_handler(CommandHandler("monthsheet", monthly_sheet_cmd))

    # Restore backup JSON file uploaded in private chat
    app.add_handler(MessageHandler(filters.Document.ALL, handle_backup_restore_file))

    # Catch direct text messages in PM for MA, custom status, Others, or Time Off
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_private_text_reply))

    # Production Scheduler
    scheduler = AsyncIOScheduler(timezone=SGT)

    # 0. Reminder ping 15 minutes before summary at 7:15 AM SGT (Monday-Friday)
    scheduler.add_job(
        send_voting_reminder,
        CronTrigger(day_of_week='mon,tue,wed,thu,fri', hour=7, minute=15, timezone=SGT),
        kwargs={'context': app}
    )

    # 1. Automatic Poll dispatch at 7:30 PM SGT (Sunday through Thursday nights)
    scheduler.add_job(
        send_attendance_poll,
        CronTrigger(day_of_week='sun,mon,tue,wed,thu', hour=19, minute=30, timezone=SGT),
        kwargs={'context': app}
    )

    # 2. Automatic Summary dispatch at 7:30 AM SGT (Monday through Friday mornings)
    scheduler.add_job(
        send_consolidated_summary,
        CronTrigger(day_of_week='mon,tue,wed,thu,fri', hour=7, minute=30, timezone=SGT),
        kwargs={'context': app}
    )

    # 3. Weekly JSON Cloud Backup sent to Admin DM every Friday at 7:35 AM SGT
    scheduler.add_job(
        send_backup_to_admin,
        CronTrigger(day_of_week='fri', hour=7, minute=35, timezone=SGT),
        kwargs={'context': app}
    )

    # 4. Daily check at 6:00 PM SGT to auto-post finalized CSV & awards on the last day of each month
    scheduler.add_job(
        check_and_send_month_end_report,
        CronTrigger(hour=18, minute=0, timezone=SGT),
        kwargs={'context': app}
    )

    scheduler.start()
    app.run_polling()

if __name__ == "__main__":
    main()
