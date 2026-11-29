import os
import io
import csv
import html
import json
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

# Timezone setup
SGT = pytz.timezone('Asia/Singapore')

# 1. Dummy Web Server to keep Render's Free Web Service happy
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is online.")

def run_health_check_server():
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(('0.0.0.0', port), HealthCheckHandler)
    server.serve_forever()

threading.Thread(target=run_health_check_server, daemon=True).start()

# 2. Configuration & State Management
BOT_TOKEN = os.getenv("BOT_TOKEN")
TARGET_CHAT_ID = int(os.getenv("TARGET_CHAT_ID", "0"))
BACKUP_ADMIN_ID = 6298329418  # Receives automatic Friday backup JSON in DM

# Official 15-Pax Roster (Canonical display names)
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
]

# Paste the output of /getids here so IDs survive fresh Render deploys
USER_ID_MAP = {
    6298329418: "Kenneth",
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

# Active daily poll state (keyed by canonical roster name)
attendance_records = {}
awaiting_custom_time = set()
awaiting_custom_others = set()
current_poll_message_id = None
current_poll_date = None  # datetime.date object for the active poll
summary_sent_for_current_poll = False
announcement_sent = False  # Ensures the one-time update notice is only sent once

MONTHLY_DB_FILE = "monthly_attendance.json"

def load_monthly_records():
    if os.path.exists(MONTHLY_DB_FILE):
        try:
            with open(MONTHLY_DB_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_monthly_records():
    try:
        with open(MONTHLY_DB_FILE, "w", encoding="utf-8") as f:
            json.dump(monthly_records, f, indent=2)
    except Exception:
        pass

monthly_records = load_monthly_records()

# Persistent sub-stores inside monthly_attendance.json
ROSTER_USER_INFO = monthly_records.setdefault("_user_info", {})
PREBOOKED_LEAVES = monthly_records.setdefault("_prebooked_leaves", {})

for uid, r_name in USER_ID_MAP.items():
    ROSTER_USER_INFO.setdefault(r_name, {"id": uid, "username": None})

def escape_md(text: str) -> str:
    """Strips Markdown control characters from user-entered strings so Telegram never rejects messages."""
    return text.replace("*", "").replace("_", " ").replace("`", "'")

def save_user_info(roster_name: str, user_id: int, username: str | None):
    USER_ID_MAP[user_id] = roster_name
    ROSTER_USER_INFO[roster_name] = {"id": user_id, "username": username}
    monthly_records["_user_info"] = ROSTER_USER_INFO
    save_monthly_records()

def match_roster_by_text(name_input: str) -> str | None:
    """Finds canonical roster name from a typed string (case-insensitive)."""
    cleaned = name_input.strip().lower()
    for r_name in ROSTER:
        if r_name.lower() == cleaned:
            return r_name
    return None

def resolve_roster_name(user) -> str | None:
    """Matches a Telegram user to one of the 15 roster names. Also caches user IDs and usernames."""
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
        if (
            target in full_name
            or target in compact_name
            or (username and (target in username or target in compact_user))
        ):
            save_user_info(roster_name, user.id, user.username)
            return roster_name

    return None

def get_prebooked_status_for_date(roster_name: str, target_date: date):
    """Returns (status_key, status_display) if the member has pre-booked leave covering target_date."""
    target_str = target_date.strftime("%Y-%m-%d")
    entries = PREBOOKED_LEAVES.get(roster_name, [])
    for entry in entries:
        if entry["start"] <= target_str <= entry["end"]:
            return entry["status_key"], entry["status_display"]
    return None

def cleanup_expired_leaves(today_date: date):
    """Removes pre-booked leave entries whose end date has passed."""
    today_str = today_date.strftime("%Y-%m-%d")
    changed = False
    for name in list(PREBOOKED_LEAVES.keys()):
        active = [e for e in PREBOOKED_LEAVES[name] if e["end"] >= today_str]
        if len(active) != len(PREBOOKED_LEAVES[name]):
            changed = True
            if active:
                PREBOOKED_LEAVES[name] = active
            else:
                del PREBOOKED_LEAVES[name]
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

async def record_vote(roster_name: str, status_key: str, status_display: str, bot=None, is_admin_override: bool = False):
    """Saves a roster member's vote, handles post-7:30 AM late lock, and sends late-update alerts."""
    now_sgt = datetime.now(SGT)
    prev_entry = attendance_records.get(roster_name)
    prev_status = prev_entry["status_display"] if prev_entry else "NO RESPONSE"

    # Feature 4: If summary was already sent (past 7:30 AM) and user taps PRESENT, auto-log as Late with timestamp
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
    """Builds the poll message text including the live real-time status board."""
    poll_dt = current_poll_date or (datetime.now(SGT) + timedelta(days=1)).date()
    target_date_str = poll_dt.strftime("%A, %d %b %Y").upper()

    grouped = {}
    for name in ROSTER:
        if name in attendance_records:
            disp = attendance_records[name]["status_display"]
            base_key = attendance_records[name]["status_key"]
            grouped.setdefault((base_key, disp), []).append(name)

    pending_names = [name for name in ROSTER if name not in attendance_records]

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
        lines.append("✅ *All 15 personnel have responded!*")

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
    """Feature 2: Quick buttons to pre-book multi-day MC / RSO via DM."""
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

def build_report_keyboard():
    """Adds Monthly Sheet + Personal Stats buttons below the daily report."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Generate Monthly Attendance Sheet", callback_data="gen_monthly_sheet")],
        [InlineKeyboardButton("👤 My Stats (This Month)", callback_data="my_personal_stats")],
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
    """Sends the daily attendance poll targeting the NEXT day's attendance (skips SG Public Holidays)."""
    global current_poll_message_id, current_poll_date, summary_sent_for_current_poll, announcement_sent

    now_sgt = datetime.now(SGT)
    target_dt = now_sgt + timedelta(days=1)
    target_date = target_dt.date()
    target_iso = target_date.strftime("%Y-%m-%d")

    # One-time "What's New" announcement ONLY for tonight (2026-11-29) using HTML so it cannot fail
    if now_sgt.strftime("%Y-%m-%d") == "2026-11-29" and not announcement_sent:
        announcement_sent = True
        update_notice = (
            "📢 <b>ATTENDANCE BOT UPDATES — WHAT'S NEW</b>\n\n"
            "We’ve upgraded the attendance bot to make daily declarations faster and more accurate for everyone:\n\n"
            "1. <b>Real-Time Live Board in the Poll</b>\n"
            "   • See <b>who has voted for what</b> and <b>who is still pending</b> directly inside the poll message as people click—no need to wait for the 7:30 AM report.\n\n"
            "2. <b>Working 7:15 AM Ping Reminders</b>\n"
            "   • Anyone who hasn't voted by <b>7:15 AM</b> will get properly tagged/notified 15 minutes before the poll closes.\n\n"
            "3. <b>Multi-Day MC / RSO Auto-Booking</b>\n"
            "   • When you tap <b>MC</b> or <b>RSO</b>, the bot will DM you to select <b>1–5 days</b>—automatically pre-booking your remaining MC days so you don't get pinged while resting.\n\n"
            "4. <b>Pre-Book Multi-Day Leave / Courses (<code>/leave</code>)</b>\n"
            "   • Going on overseas leave, courses, or block leave? Book it once and the bot auto-fills your attendance daily:\n"
            "   • <b>To book:</b> <code>/leave 2026-12-01 to 2026-12-05 OS</code>\n"
            "   • <b>To cancel:</b> <code>/cancelleave</code>\n\n"
            "5. <b>Post-7:30 AM Cutoff &amp; Late Update Alerts</b>\n"
            "   • Tapping <b>PRESENT</b> after the 7:30 AM report automatically logs you as <b>Late (with timestamp)</b> and notifies the group.\n"
            "   • Admins can override statuses anytime via <code>/mark Name Status</code> (e.g., <code>/mark Zane MC</code>).\n\n"
            "6. <b>One-Tap Personal Stats &amp; Auto Month-End Sheet</b>\n"
            "   • Tap <b>👤 My Stats</b> below the daily report (or type <code>/mystats</code>) to check your monthly breakdown privately.\n"
            "   • Full monthly CSV sheets now auto-generate at the end of every month, and SG Public Holidays are skipped automatically."
        )
        try:
            await context.bot.send_message(
                chat_id=TARGET_CHAT_ID,
                text=update_notice,
                parse_mode="HTML"
            )
        except TelegramError as e:
            print(f"Announcement failed: {e}")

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

    attendance_records.clear()
    awaiting_custom_time.clear()
    awaiting_custom_others.clear()
    current_poll_date = target_date
    summary_sent_for_current_poll = False

    cleanup_expired_leaves(now_sgt.date())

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
        status_disp = month_data[d_str].get(roster_name)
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

    details = ", ".join(f"{k}: {v}" for k, v in status_breakdown.items()) or "None yet"
    return (
        f"👤 {roster_name} — {month_label}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🟢 Present: {p_count} day(s)\n"
        f"🌴 Leave / Off: {l_count} day(s)\n"
        f"🏥 Medical: {m_count} day(s)\n"
        f"⏰ Late: {late_count} day(s)\n"
        f"⚠️ No Response: {nr_count} day(s)\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Breakdown: {details}"
    )

async def generate_and_send_monthly_sheet(bot, chat_id: int, target_dt: datetime = None, is_auto_month_end: bool = False):
    """Builds a clean CSV spreadsheet for the month's attendance across all 15 personnel."""
    now_sgt = target_dt or datetime.now(SGT)
    month_key = now_sgt.strftime("%Y-%m")
    month_label = now_sgt.strftime("%B %Y")
    filename = f"Attendance_{now_sgt.strftime('%B_%Y')}.csv"

    month_data = monthly_records.get(month_key, {})
    sorted_dates = sorted(month_data.keys())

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

async def check_and_send_month_end_report(context: ContextTypes.DEFAULT_TYPE):
    """Feature 5: Runs daily at 6:00 PM SGT; sends finalized monthly CSV on the last day of the month."""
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

    roster_name = resolve_roster_name(user)
    if not roster_name:
        await query.answer(
            "⚠️ You are not in the 15-pax attendance roster.",
            show_alert=True
        )
        return

    if data == "my_personal_stats":
        stats_text = get_personal_monthly_stats(roster_name)
        await query.answer(stats_text, show_alert=True)
        return

    # Feature 2: Handle MC / RSO multi-day selection from DM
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

                await query.answer(f"Pre-booked {med_type} for {num_days} days!")
                await query.edit_message_text(
                    f"✅ *{num_days}-Day {med_type} Pre-Booked!*\n"
                    f"• *Dates:* `{start_str}` to `{end_str}`\n"
                    f"_(Future polls will auto-fill {med_type} and skip morning reminders)_",
                    parse_mode="Markdown"
                )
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

    # Feature 2: If user clicked MC or RSO, DM them asking if it's multi-day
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

async def handle_private_text_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles direct plain-text messages sent to the bot for custom 'Others' or 'Time Off' reasons."""
    user = update.message.from_user
    roster_name = resolve_roster_name(user)
    if not roster_name:
        return

    text = escape_md(update.message.text.strip())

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

        global ROSTER_USER_INFO, PREBOOKED_LEAVES
        ROSTER_USER_INFO = monthly_records.setdefault("_user_info", {})
        PREBOOKED_LEAVES = monthly_records.setdefault("_prebooked_leaves", {})
        for name, info in ROSTER_USER_INFO.items():
            if info.get("id"):
                USER_ID_MAP[info["id"]] = name

        await update.message.reply_text(
            f"✅ *Backup Restored!*\n"
            f"• User IDs loaded: `{len(ROSTER_USER_INFO)}`\n"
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

async def prebook_leave_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Usage:
      /leave 2026-12-01 to 2026-12-05 OS
      /leave Zane 2026-12-01 to 2026-12-05 OC
    """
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

    maybe_member = match_roster_by_text(args[0])
    if maybe_member:
        target_person = maybe_member
        date_args = args[1:]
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

    await update.message.reply_text(
        f"✅ *Pre-booked Leave Saved*\n"
        f"• *Personnel:* `{target_person}`\n"
        f"• *Dates:* `{start_str}` to `{end_str}`\n"
        f"• *Status:* `{status_display}`\n"
        f"_(Will auto-fill daily polls and skip 7:15 AM reminders)_",
        parse_mode="Markdown"
    )

async def cancel_leave_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Clears pre-booked leave: /cancelleave or /cancelleave Zane"""
    target_person = match_roster_by_text(context.args[0]) if context.args else resolve_roster_name(update.message.from_user)
    if not target_person:
        return
    if target_person in PREBOOKED_LEAVES:
        del PREBOOKED_LEAVES[target_person]
        save_monthly_records()
        await update.message.reply_text(f"🗑️ Cleared all pre-booked leave for `{target_person}`.", parse_mode="Markdown")
    else:
        await update.message.reply_text(f"ℹ️ No pre-booked leave found for `{target_person}`.", parse_mode="Markdown")

async def admin_mark_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Usage: /mark Zane MC  or  /mark Aliff PRESENT"""
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text(
            "⚠️ *Usage:* `/mark <Name> <Status>`\nExample: `/mark Zane MC` or `/mark Aliff PRESENT`",
            parse_mode="Markdown"
        )
        return

    target_person = match_roster_by_text(args[0])
    if not target_person:
        await update.message.reply_text(f"⚠️ `{args[0]}` is not in the 15-pax roster.", parse_mode="Markdown")
        return

    raw_status = escape_md(" ".join(args[1:]).strip())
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

    await update.message.reply_text(
        f"🛠️ *Admin Override Logged:* `{target_person}` → `{status_display}`",
        parse_mode="Markdown"
    )

async def send_consolidated_summary(context: ContextTypes.DEFAULT_TYPE, force: bool = False):
    """Sends a clean dashboard report showing responses & non-responders for the 15-pax roster."""
    global summary_sent_for_current_poll

    now_sgt = datetime.now(SGT)
    today_iso = now_sgt.strftime("%Y-%m-%d")

    if not force and today_iso in SG_PUBLIC_HOLIDAYS:
        return

    summary_sent_for_current_poll = True
    today_str = now_sgt.strftime("%A, %d %b %Y").upper()

    chat_id = TARGET_CHAT_ID
    total_personnel = len(ROSTER)

    valid_records = {name: attendance_records[name] for name in ROSTER if name in attendance_records}
    no_response_names = [name for name in ROSTER if name not in valid_records]

    report_dt = current_poll_date or now_sgt.date()
    month_key = report_dt.strftime("%Y-%m")
    day_key = report_dt.strftime("%Y-%m-%d")
    for name in no_response_names:
        monthly_records.setdefault(month_key, {}).setdefault(day_key, {}).setdefault(name, "NO RESPONSE")
    save_monthly_records()

    total_responses = len(valid_records)
    no_response_count = len(no_response_names)

    if not valid_records:
        no_resp_str = ", ".join(f"`{n}`" for n in no_response_names)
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
        categorized.setdefault(disp, []).append(entry["name"])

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
        pending_str = ", ".join(f"`{n}`" for n in no_response_names)
        summary += f"⚠️ *NO RESPONSE ({no_response_count}):*\n    └ {pending_str}\n\n"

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
        if user_info and user_info.get("id"):
            mentions.append(f'<a href="tg://user?id={user_info["id"]}">{safe_name}</a>')
        elif user_info and user_info.get("username"):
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
        print(f"Failed to send reminder: {e}")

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
        print(f"Backup failed: {e}")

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
        if info and info.get("id"):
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
    app.add_handler(CommandHandler("other", handle_custom_other_cmd))

    # New Feature Commands
    app.add_handler(CommandHandler("leave", prebook_leave_cmd))
    app.add_handler(CommandHandler("cancelleave", cancel_leave_cmd))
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

    # Catch direct text messages in PM for "Others" or "Time Off"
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

    # 4. Daily check at 6:00 PM SGT to auto-post finalized CSV on the last day of each month
    scheduler.add_job(
        check_and_send_month_end_report,
        CronTrigger(hour=18, minute=0, timezone=SGT),
        kwargs={'context': app}
    )

    scheduler.start()
    app.run_polling()

if __name__ == "__main__":
    main()
