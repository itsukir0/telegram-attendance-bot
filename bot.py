import os
import io
import csv
import html
import json
import logging
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timedelta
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

# Monthly attendance log: { "YYYY-MM": { "YYYY-MM-DD": { "Kenneth": "PRESENT", ... } } }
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

# Initialize ROSTER_USER_INFO from saved file + hardcoded USER_ID_MAP
ROSTER_USER_INFO = monthly_records.get("_user_info", {})
for uid, r_name in USER_ID_MAP.items():
    ROSTER_USER_INFO.setdefault(r_name, {"id": uid, "username": None})

def save_user_info(roster_name: str, user_id: int, username: str | None):
    """Caches Telegram user ID and username both in memory and in monthly_attendance.json."""
    USER_ID_MAP[user_id] = roster_name
    ROSTER_USER_INFO[roster_name] = {"id": user_id, "username": username}
    monthly_records["_user_info"] = ROSTER_USER_INFO
    save_monthly_records()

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

def record_vote(roster_name: str, status_key: str, status_display: str):
    """Saves a roster member's vote for both today's report and the monthly sheet."""
    attendance_records[roster_name] = {
        "name": roster_name,
        "status_key": status_key,
        "status_display": status_display,
    }

    poll_dt = current_poll_date or datetime.now(SGT).date()
    month_key = poll_dt.strftime("%Y-%m")
    day_key = poll_dt.strftime("%Y-%m-%d")

    monthly_records.setdefault(month_key, {}).setdefault(day_key, {})[roster_name] = status_display
    save_monthly_records()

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

def build_report_keyboard():
    """Adds the monthly sheet generator button below the daily report."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Generate Monthly Attendance Sheet", callback_data="gen_monthly_sheet")]
    ])

async def refresh_group_poll_markup(bot):
    """Safely updates the group poll button counters without crashing on rate limits."""
    if not current_poll_message_id:
        return
    try:
        await bot.edit_message_reply_markup(
            chat_id=TARGET_CHAT_ID,
            message_id=current_poll_message_id,
            reply_markup=build_poll_keyboard()
        )
    except TelegramError:
        pass

async def send_attendance_poll(context: ContextTypes.DEFAULT_TYPE):
    """Sends the daily attendance poll targeting the NEXT day's attendance."""
    global current_poll_message_id, current_poll_date

    attendance_records.clear()
    awaiting_custom_time.clear()
    awaiting_custom_others.clear()

    # Calculate target date (Tomorrow SGT)
    target_dt = datetime.now(SGT) + timedelta(days=1)
    current_poll_date = target_dt.date()
    target_date_str = target_dt.strftime("%A, %d %b %Y").upper()

    poll_text = (
        f"📌 **DAILY ATTENDANCE DECLARATION**\n"
        f"📅 **FOR: {target_date_str}**\n"
        f"═══════════════════════════\n"
        f"Please select your status by tapping an option below:"
    )

    msg = await context.bot.send_message(
        chat_id=TARGET_CHAT_ID,
        text=poll_text,
        reply_markup=build_poll_keyboard(),
        parse_mode="Markdown"
    )
    current_poll_message_id = msg.message_id

async def generate_and_send_monthly_sheet(bot, chat_id: int, target_dt: datetime = None):
    """Builds a clean, simple CSV spreadsheet for the month's attendance across all 15 personnel."""
    now_sgt = target_dt or datetime.now(SGT)
    month_key = now_sgt.strftime("%Y-%m")
    month_label = now_sgt.strftime("%B %Y")
    filename = f"Attendance_{now_sgt.strftime('%B_%Y')}.csv"

    month_data = monthly_records.get(month_key, {})
    sorted_dates = sorted(month_data.keys())

    # Format date headers cleanly (e.g., "01 Nov")
    date_headers = []
    for d_str in sorted_dates:
        try:
            d_obj = datetime.strptime(d_str, "%Y-%m-%d")
            date_headers.append(d_obj.strftime("%d %b"))
        except ValueError:
            date_headers.append(d_str)

    output = io.StringIO()
    writer = csv.writer(output)

    # Header row
    writer.writerow(["Name", "Present", "Leave / Off", "Medical", "No Response"] + date_headers)

    # One row per person in the 15-pax roster
    for person in ROSTER:
        p_count = 0
        l_count = 0
        m_count = 0
        nr_count = 0
        daily_cells = []

        for d_str in sorted_dates:
            status_disp = month_data.get(d_str, {}).get(person, "-")
            daily_cells.append(status_disp)

            if status_disp == "-":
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

    caption = (
        f"📊 **Monthly Attendance Sheet — {month_label}**\n"
        f"• **Strength:** {len(ROSTER)} Personnel\n"
        f"• **Days Logged:** {len(sorted_dates)} day(s)\n"
        f"_(Open in Excel or Google Sheets for full table view)_"
    )

    await bot.send_document(
        chat_id=chat_id,
        document=csv_bytes,
        filename=filename,
        caption=caption,
        parse_mode="Markdown"
    )

async def handle_button_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles button clicks cleanly without freezing on rate limits."""
    query = update.callback_query
    user = query.from_user
    data = query.data

    # Allow anyone in the chat to generate the monthly attendance sheet
    if data == "gen_monthly_sheet":
        await query.answer("⏳ Generating monthly attendance sheet...", show_alert=False)
        target_chat = query.message.chat_id if query.message else TARGET_CHAT_ID
        await generate_and_send_monthly_sheet(context.bot, target_chat)
        return

    # Check if user belongs to the 15-person roster
    roster_name = resolve_roster_name(user)
    if not roster_name:
        await query.answer(
            "⚠️ You are not in the 15-pax attendance roster, so your vote is not recorded.",
            show_alert=True
        )
        return

    # User clicked "TIME OFF" -> Send DM
    if data == "att_TIME OFF":
        try:
            await context.bot.send_message(
                chat_id=user.id,
                text="⏱️ **Select your Time Off duration:**",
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
                    f"❓ **Custom Status for {roster_name}:**\n\n"
                    f"Please reply with **ANY reason** you want (e.g. `In-Camp Training`, `Off-in-Lieu`, `Personal Matters`)."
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
                    f"⏱️ **Custom Time Off for {roster_name}:**\n\n"
                    f"Please reply here or in the group with your time (e.g., `11:30 AM` or `/time 10:00`)."
                ),
                parse_mode="Markdown"
            )
            return

        time_detail = f"TIME OFF ({sub_action})"
        record_vote(roster_name, "TIME OFF", time_detail)
        await query.answer(text=f"⏱️ Logged: {time_detail}", show_alert=False)
        await query.edit_message_text(f"✅ **Recorded:** `{time_detail}`", parse_mode="Markdown")
        await refresh_group_poll_markup(context.bot)
        return

    # Standard Button Click in Group
    status = data.replace("att_", "")
    record_vote(roster_name, status, status)

    emoji = STATUS_CONFIG.get(status, {}).get("emoji", "👍")

    # ALWAYS answer the query FIRST so the button stops loading immediately
    await query.answer(text=f"{emoji} Logged: {status} ({roster_name})", show_alert=False)

    # Edit UI in a safe block that swallows Telegram edit rate-limit errors
    try:
        await query.edit_message_reply_markup(reply_markup=build_poll_keyboard())
    except TelegramError:
        pass

async def handle_private_text_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles direct plain-text messages sent to the bot for custom 'Others' or 'Time Off' reasons."""
    user = update.message.from_user
    roster_name = resolve_roster_name(user)
    if not roster_name:
        return

    text = update.message.text.strip()

    # Handle pending "Custom Time Off" entry
    if user.id in awaiting_custom_time:
        time_detail = f"TIME OFF (Until {text})"
        record_vote(roster_name, "TIME OFF", time_detail)
        awaiting_custom_time.remove(user.id)

        await update.message.reply_text(
            f"✅ **Recorded for {roster_name}:** `{time_detail}`",
            parse_mode="Markdown"
        )
        await refresh_group_poll_markup(context.bot)
        return

    # Handle pending "Others" entry
    if user.id in awaiting_custom_others or update.message.chat.type == "private":
        other_detail = f"Others ({text})"
        record_vote(roster_name, "Others", other_detail)
        if user.id in awaiting_custom_others:
            awaiting_custom_others.remove(user.id)

        await update.message.reply_text(
            f"✅ **Recorded for {roster_name}:** `{other_detail}`",
            parse_mode="Markdown"
        )
        await refresh_group_poll_markup(context.bot)

async def handle_custom_time_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles custom time commands like /time 11:30 AM."""
    user = update.message.from_user
    roster_name = resolve_roster_name(user)
    if not roster_name:
        return

    if not context.args:
        await update.message.reply_text("⚠️ Please specify a time. Example: `/time 11:30 AM`", parse_mode="Markdown")
        return

    time_str = " ".join(context.args)
    time_detail = f"TIME OFF (Until {time_str})"
    record_vote(roster_name, "TIME OFF", time_detail)

    if user.id in awaiting_custom_time:
        awaiting_custom_time.remove(user.id)

    await update.message.reply_text(
        f"✅ **Recorded for {roster_name}:** `{time_detail}`",
        parse_mode="Markdown"
    )
    await refresh_group_poll_markup(context.bot)

async def handle_custom_other_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles custom 'Others' commands like /other Off-in-Lieu."""
    user = update.message.from_user
    roster_name = resolve_roster_name(user)
    if not roster_name:
        return

    if not context.args:
        await update.message.reply_text("⚠️ Please specify your status. Example: `/other Off-in-Lieu`", parse_mode="Markdown")
        return

    other_reason = " ".join(context.args)
    other_detail = f"Others ({other_reason})"
    record_vote(roster_name, "Others", other_detail)

    if user.id in awaiting_custom_others:
        awaiting_custom_others.remove(user.id)

    await update.message.reply_text(
        f"✅ **Recorded for {roster_name}:** `{other_detail}`",
        parse_mode="Markdown"
    )
    await refresh_group_poll_markup(context.bot)

async def send_consolidated_summary(context: ContextTypes.DEFAULT_TYPE):
    """Sends a clean dashboard report showing responses & non-responders for the 15-pax roster."""
    now_sgt = datetime.now(SGT)
    today_str = now_sgt.strftime("%A, %d %b %Y").upper()

    chat_id = TARGET_CHAT_ID
    total_personnel = len(ROSTER)  # 15

    # Only keep entries belonging to the 15-pax roster
    valid_records = {name: attendance_records[name] for name in ROSTER if name in attendance_records}
    no_response_names = [name for name in ROSTER if name not in valid_records]

    # Log NO RESPONSE into monthly tracker for today's date if not already voted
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
                f"🚨 **DAILY ATTENDANCE REPORT**\n"
                f"📅 **DATE: {today_str}**\n"
                f"═══════════════════════════\n\n"
                f"⚠️ **STATUS:** No declarations submitted for today's attendance.\n"
                f"👥 **Total Strength:** `{total_personnel}`\n"
                f"⚠️ **No Response ({no_response_count}/{total_personnel} - 100%):**\n"
                f"    └ {no_resp_str}"
            ),
            reply_markup=build_report_keyboard(),
            parse_mode="Markdown"
        )
        return

    # Group records by status display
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

    # Calculate percentages based on 15 total strength
    present_pct = int((present_count / total_personnel) * 100)
    absent_pct = int(((leave_count + medical_count) / total_personnel) * 100)
    no_response_pct = int((no_response_count / total_personnel) * 100)

    summary = (
        f"📊 **DAILY ATTENDANCE REPORT**\n"
        f"📅 **DATE: {today_str}**\n"
        f"═══════════════════════════\n\n"
        f"📈 **STRENGTH OVERVIEW**\n"
        f"• **Total Strength:** `{total_personnel}`\n"
        f"• **Present Strength:** `{present_count}/{total_personnel}` (`{present_pct}%`)\n"
        f"• **Absent / On Leave:** `{leave_count + medical_count}/{total_personnel}` (`{absent_pct}%`)\n"
        f"• **Poll Responses Received:** `{total_responses}/{total_personnel}`\n"
        f"• ⚠️ **No Response:** `{no_response_count}/{total_personnel}` (`{no_response_pct}%`)\n"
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

        entry_str = f"  {emoji} **{disp_status}** ({count}):\n    └ {name_str}"

        if cfg["category"] == "present":
            present_entries.append(entry_str)
        elif cfg["category"] == "medical":
            medical_entries.append(entry_str)
        else:
            leave_entries.append(entry_str)

    # Render Active Status Sections
    if present_entries:
        summary += "🟢 **PRESENT / ON DUTY**\n" + "\n\n".join(present_entries) + "\n\n"

    if leave_entries:
        summary += "🌅 **LEAVE / OFF / OVERSEAS**\n" + "\n\n".join(leave_entries) + "\n\n"

    if medical_entries:
        summary += "🔴 **MEDICAL / UNEXCUSED ABSENCE**\n" + "\n\n".join(medical_entries) + "\n\n"

    # Explicitly list anyone from the 15 who has not responded
    if no_response_names:
        pending_str = ", ".join(f"`{n}`" for n in no_response_names)
        summary += f"⚠️ **NO RESPONSE ({no_response_count}):**\n    └ {pending_str}\n\n"

    # Compact NIL Line
    nil_list = [key for key in STATUS_CONFIG if key not in recorded_keys]
    if nil_list:
        summary += f"⚪ **NIL REPORT:** `{', '.join(nil_list)}`\n\n"

    summary += (
        f"═══════════════════════════\n"
        f"⚡ *Generated at {now_sgt.strftime('%H:%M SGT')}*"
    )

    await context.bot.send_message(
        chat_id=chat_id,
        text=summary,
        reply_markup=build_report_keyboard(),
        parse_mode="Markdown"
    )

# Voting Reminder 15 mins before summary (Fixed with HTML parse_mode)
async def send_voting_reminder(context: ContextTypes.DEFAULT_TYPE):
    """Sends a ping reminder to those who have not voted 15 minutes before the summary."""
    responded_names = set(attendance_records.keys())
    non_responders = [name for name in ROSTER if name not in responded_names]

    if not non_responders:
        return  # No reminder needed if everyone voted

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

# 3. Command Handlers
async def test_poll_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manual trigger for poll message: /poll or /testpoll"""
    await send_attendance_poll(context)

async def trigger_summary_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manual trigger for summary report: /summary or /testsummary"""
    await send_consolidated_summary(context)

async def test_reminder_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manual trigger to test the ping reminder: /testreminder"""
    await send_voting_reminder(context)

async def get_ids_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Prints captured Telegram IDs formatted for USER_ID_MAP: /getids"""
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
    """Manual trigger for monthly sheet: /monthsheet"""
    await generate_and_send_monthly_sheet(context.bot, update.effective_chat.id)

def main():
    app = Application.builder().token(BOT_TOKEN).build()

    # Callback & Command Handlers
    app.add_handler(CallbackQueryHandler(handle_button_click))
    app.add_handler(CommandHandler("time", handle_custom_time_cmd))
    app.add_handler(CommandHandler("other", handle_custom_other_cmd))

    # Manual triggers & utilities
    app.add_handler(CommandHandler(["poll", "testpoll"], test_poll_cmd))
    app.add_handler(CommandHandler(["summary", "testsummary"], trigger_summary_cmd))
    app.add_handler(CommandHandler("testreminder", test_reminder_cmd))
    app.add_handler(CommandHandler("getids", get_ids_cmd))
    app.add_handler(CommandHandler("monthsheet", monthly_sheet_cmd))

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

    scheduler.start()
    app.run_polling()

if __name__ == "__main__":
    main()
