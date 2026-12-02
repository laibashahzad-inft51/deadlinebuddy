"""DeadlineBuddy - a Telegram AI agent that tracks student deadlines.

The LLM (Google Gemini) reads the student's message (English / Roman Urdu / PDF),
decides which tool to call (add / list / update / complete / delete a task),
and replies. A background job sends reminders and a daily morning summary.
"""
import asyncio
import base64
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
import httpx
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)  # keep the console quiet
log = logging.getLogger("deadlinebuddy")

# ------------------------------------------------------------------ config
TZ = ZoneInfo(os.getenv("BOT_TIMEZONE", "Asia/Karachi"))
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite")  # used if MODEL is busy
DB_PATH = os.getenv("DB_PATH", "tasks.db")
DAILY_HOUR = int(os.getenv("DAILY_SUMMARY_HOUR", "8"))
MAX_PDF_BYTES = 10 * 1024 * 1024
HISTORY_LIMIT = 12  # last N messages kept per chat (in memory)

# ---------------------------------------------------------------- database
@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                due TEXT NOT NULL,
                done INTEGER DEFAULT 0,
                sent_1d INTEGER DEFAULT 0,
                sent_2h INTEGER DEFAULT 0
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS users (
                chat_id INTEGER PRIMARY KEY,
                daily INTEGER DEFAULT 1
            )"""
        )


def register_user(chat_id: int):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO users (chat_id) VALUES (?)", (chat_id,))


# ------------------------------------------------------------------- tools
TOOLS = [
    {
        "name": "add_task",
        "description": "Save a new deadline (assignment, quiz, exam, project, etc.).",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short name, e.g. 'OS assignment 2'"},
                "due": {
                    "type": "string",
                    "description": "Due date-time, ISO 8601, local Pakistan time, e.g. 2026-11-20T17:00:00",
                },
            },
            "required": ["title", "due"],
        },
    },
    {
        "name": "list_tasks",
        "description": "List the user's pending tasks sorted by due date.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "update_task",
        "description": "Change the title and/or due date of an existing task.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
                "title": {"type": "string"},
                "due": {"type": "string", "description": "New due date-time, ISO 8601"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "mark_done",
        "description": "Mark a task as completed.",
        "input_schema": {
            "type": "object",
            "properties": {"task_id": {"type": "integer"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "delete_task",
        "description": "Delete a task permanently.",
        "input_schema": {
            "type": "object",
            "properties": {"task_id": {"type": "integer"}},
            "required": ["task_id"],
        },
    },
]


def parse_due(value: str) -> datetime:
    due = datetime.fromisoformat(value)
    if due.tzinfo is None:
        due = due.replace(tzinfo=TZ)
    return due


def fmt(dt: datetime) -> str:
    return f"{dt:%a %d %b %Y, %I:%M %p}"


def format_tasks(chat_id: int) -> str:
    now = datetime.now(TZ)
    with db() as c:
        rows = c.execute(
            "SELECT * FROM tasks WHERE chat_id=? AND done=0 ORDER BY due", (chat_id,)
        ).fetchall()
    if not rows:
        return "No pending tasks."
    lines = []
    for r in rows:
        due = datetime.fromisoformat(r["due"])
        flag = " (OVERDUE)" if due < now else ""
        lines.append(f"#{r['id']} {r['title']} - {fmt(due)}{flag}")
    return "\n".join(lines)


def run_tool(chat_id: int, name: str, args: dict) -> str:
    if name == "list_tasks":
        return format_tasks(chat_id)

    with db() as c:
        if name == "add_task":
            due = parse_due(args["due"])
            cur = c.execute(
                "INSERT INTO tasks (chat_id, title, due) VALUES (?, ?, ?)",
                (chat_id, args["title"], due.isoformat()),
            )
            return f"Saved task #{cur.lastrowid}: {args['title']} due {fmt(due)}"

        if name == "update_task":
            row = c.execute(
                "SELECT * FROM tasks WHERE id=? AND chat_id=?",
                (args["task_id"], chat_id),
            ).fetchone()
            if not row:
                return "Task not found."
            title = args.get("title") or row["title"]
            due = parse_due(args["due"]) if args.get("due") else datetime.fromisoformat(row["due"])
            # changing the due date re-arms the reminders
            c.execute(
                "UPDATE tasks SET title=?, due=?, sent_1d=0, sent_2h=0 WHERE id=?",
                (title, due.isoformat(), row["id"]),
            )
            return f"Updated task #{row['id']}: {title} due {fmt(due)}"

        if name == "mark_done":
            cur = c.execute(
                "UPDATE tasks SET done=1 WHERE id=? AND chat_id=?",
                (args["task_id"], chat_id),
            )
            return "Marked as done." if cur.rowcount else "Task not found."

        if name == "delete_task":
            cur = c.execute(
                "DELETE FROM tasks WHERE id=? AND chat_id=?",
                (args["task_id"], chat_id),
            )
            return "Deleted." if cur.rowcount else "Task not found."

    return f"Unknown tool: {name}"


# ------------------------------------------------------------------- agent
# We talk to Gemini through its plain REST API with httpx (no extra SDK needed).
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
HISTORY: dict[int, list] = {}  # chat_id -> [{"role": "user"|"model", "text": str}]


class GeminiError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(f"Gemini error {code}: {message}")
        self.code = code


_http = None
TRANSIENT = (0, 429, 503)  # 0 = network problem


def get_http() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(40, connect=10))
    return _http


def tool_declarations() -> list:
    decls = []
    for t in TOOLS:
        d = {"name": t["name"], "description": t["description"]}
        if t["input_schema"].get("properties"):  # tools without arguments need no schema
            d["parameters"] = t["input_schema"]
        decls.append(d)
    return decls


def system_prompt() -> str:
    now = datetime.now(TZ)
    return (
        "You are DeadlineBuddy, a friendly Telegram assistant that helps university "
        "students track deadlines. Users write in English or Roman Urdu; reply in the "
        "language they use and keep replies short and clear. Use plain text only "
        "(no markdown symbols like ** or #).\n"
        f"Current date and time (Pakistan): {now:%A, %d %B %Y, %I:%M %p}.\n"
        "Rules:\n"
        "- Use the tools to add, list, update, complete or delete tasks. Never claim you "
        "saved something unless a tool confirmed it.\n"
        "- Convert relative dates ('Friday', 'kal', 'next week') to exact dates in the future. "
        "If no time is given, use 11:59 PM.\n"
        "- If a task id is needed and unknown, call list_tasks first.\n"
        "- If asked what to do first or for a plan, call list_tasks and suggest an order "
        "based on due dates, with a one-line reason each.\n"
        "- If the message is not about deadlines or studying, politely say what you can do.\n"
        "- When given a course outline / PDF, add every assignment, quiz, exam and project "
        "deadline you can find (skip dates already in the past; if the year is missing, "
        "assume the upcoming one) and then summarize what you added."
    )


def trim_history(history: list):
    del history[:-HISTORY_LIMIT]
    while history and history[0]["role"] != "user":
        history.pop(0)


async def generate(contents: list) -> dict:
    """Call Gemini. On a busy server (429/503) or a network hiccup, wait and retry,
    then try the fallback model."""
    body = {
        "systemInstruction": {"parts": [{"text": system_prompt()}]},
        "contents": contents,
        "tools": [{"functionDeclarations": tool_declarations()}],
    }
    headers = {"x-goog-api-key": os.environ["GEMINI_API_KEY"]}
    models = [MODEL]
    if FALLBACK_MODEL and FALLBACK_MODEL != MODEL:
        models.append(FALLBACK_MODEL)

    first_error = None
    for i, model in enumerate(models):
        attempts = 4 if i == 0 else 2
        for attempt in range(attempts):
            try:
                r = await get_http().post(GEMINI_URL.format(model=model), headers=headers, json=body)
            except httpx.HTTPError as e:  # timeout, dropped connection, ...
                status, err = 0, GeminiError(0, f"network problem ({type(e).__name__})")
            else:
                if r.status_code == 200:
                    if i > 0:
                        log.info("answered by fallback model %s", model)
                    return r.json()
                status, err = r.status_code, GeminiError(r.status_code, r.text[:300])

            first_error = first_error or err
            if status in TRANSIENT and attempt < attempts - 1:
                wait = 3 * 2 ** attempt  # 3s, 6s, 12s
                log.warning("%s: %s - retrying in %ss", model, err, wait)
                await asyncio.sleep(wait)
                continue
            log.warning("%s failed: %s", model, err)
            break  # go on to the next model
    raise first_error


async def agent_reply(chat_id: int, parts: list, history_label: str | None = None) -> str:
    """Run the tool-calling loop. `parts` is a list of Gemini parts (text, PDF, ...)."""
    history = HISTORY.setdefault(chat_id, [])
    contents = [{"role": m["role"], "parts": [{"text": m["text"]}]} for m in history]
    contents.append({"role": "user", "parts": parts})
    final = None

    for _ in range(8):  # safety limit on the loop
        data = await generate(contents)
        candidates = data.get("candidates") or []
        if not candidates or "content" not in candidates[0]:
            final = "I couldn't answer that. Please try rephrasing."
            break

        content = candidates[0]["content"]
        content.setdefault("role", "model")
        cparts = content.get("parts", [])
        calls = [p["functionCall"] for p in cparts if "functionCall" in p]

        if not calls:
            final = "".join(p.get("text", "") for p in cparts if not p.get("thought")).strip() or "Done."
            break

        # keep the model's own turn unchanged (it may contain internal "thought signatures")
        contents.append(content)
        results = []
        for fc in calls:
            try:
                out = run_tool(chat_id, fc["name"], fc.get("args") or {})
            except Exception as e:  # bad date format etc. - let the model retry
                log.warning("tool %s failed: %s", fc["name"], e)
                out = f"Error: {e}"
            results.append({"functionResponse": {"name": fc["name"], "response": {"result": out}}})
        contents.append({"role": "user", "parts": results})

    if final is None:
        final = "Sorry, I got stuck on that. Please try rephrasing."

    label = history_label or " ".join(p["text"] for p in parts if "text" in p) or "[file]"
    history.append({"role": "user", "text": label})
    history.append({"role": "model", "text": final})
    trim_history(history)
    return final


# --------------------------------------------------------------- telegram
HELP = (
    "I track your deadlines. Just talk to me:\n"
    "- OS assignment due Friday 5pm\n"
    "- kal 11 baje DBMS quiz hai\n"
    "- what's due this week?\n"
    "- what should I do first?\n"
    "- mark task 3 as done / delete task 4\n"
    "- send a course outline PDF and I'll add all deadlines\n\n"
    "Commands:\n"
    "/list - show pending tasks\n"
    "/daily on|off - morning summary\n"
    "/clear - forget our chat history (tasks stay)\n"
    "/help - this message"
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    register_user(update.effective_chat.id)
    await update.message.reply_text("Assalam o alaikum! I'm DeadlineBuddy.\n\n" + HELP)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP)


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(format_tasks(update.effective_chat.id))


async def clear_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    HISTORY.pop(update.effective_chat.id, None)
    await update.message.reply_text("Chat history cleared. Your tasks are safe.")


async def daily_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    arg = (context.args[0].lower() if context.args else "")
    if arg not in ("on", "off"):
        await update.message.reply_text("Use /daily on or /daily off")
        return
    register_user(chat_id)
    with db() as c:
        c.execute("UPDATE users SET daily=? WHERE chat_id=?", (1 if arg == "on" else 0, chat_id))
    await update.message.reply_text(f"Daily summary is now {arg} ({DAILY_HOUR}:00 AM).")


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    register_user(chat_id)
    await update.message.chat.send_action(ChatAction.TYPING)
    try:
        reply = await agent_reply(chat_id, [{"text": update.message.text}])
    except GeminiError as e:
        log.error("%s", e)
        reply = ("The AI is busy or the connection is slow right now. Please send that again in a minute."
                 if e.code in TRANSIENT else "The AI service had an error. Please try again.")
    except httpx.HTTPError:
        log.exception("network error")
        reply = "Network problem while contacting the AI. Check your internet/VPN and try again."
    except Exception:
        log.exception("agent failed")
        reply = "Something went wrong on my side. Please try again in a moment."
    await update.message.reply_text(reply)


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    register_user(chat_id)
    doc = update.message.document

    if doc.mime_type != "application/pdf":
        await update.message.reply_text("Please send a PDF file (e.g. your course outline).")
        return
    if doc.file_size and doc.file_size > MAX_PDF_BYTES:
        await update.message.reply_text("That PDF is too large (max 10 MB).")
        return

    await update.message.reply_text("Reading your PDF, one moment...")
    await update.message.chat.send_action(ChatAction.TYPING)
    try:
        tg_file = await doc.get_file()
        data = bytes(await tg_file.download_as_bytearray())
        content = [
            {"inlineData": {"mimeType": "application/pdf",
                            "data": base64.standard_b64encode(data).decode()}},
            {"text": update.message.caption
             or "Extract all assignment, quiz, exam and project deadlines from this "
             "document and add each one with add_task. Then summarize what you added."},
        ]
        reply = await agent_reply(chat_id, content, history_label=f"[uploaded PDF: {doc.file_name}]")
    except Exception:
        log.exception("pdf failed")
        reply = "I couldn't read that PDF. Please try again or type the deadlines."
    await update.message.reply_text(reply)


# --------------------------------------------------------------- scheduled
async def check_reminders(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(TZ)
    to_send = []
    with db() as c:
        for r in c.execute("SELECT * FROM tasks WHERE done=0").fetchall():
            due = datetime.fromisoformat(r["due"])
            left = due - now
            if left <= timedelta(0):
                continue
            if left <= timedelta(hours=2) and not r["sent_2h"]:
                c.execute("UPDATE tasks SET sent_2h=1, sent_1d=1 WHERE id=?", (r["id"],))
                to_send.append((r["chat_id"], f"Reminder: '{r['title']}' is due in under 2 hours ({due:%I:%M %p})!"))
            elif left <= timedelta(days=1) and not r["sent_1d"]:
                c.execute("UPDATE tasks SET sent_1d=1 WHERE id=?", (r["id"],))
                to_send.append((r["chat_id"], f"Reminder: '{r['title']}' is due within 24 hours ({fmt(due)})."))

    for chat_id, text in to_send:  # send after the DB is closed
        try:
            await context.bot.send_message(chat_id=chat_id, text=text)
        except Exception as e:
            log.warning("could not send reminder to %s: %s", chat_id, e)


async def daily_summary(context: ContextTypes.DEFAULT_TYPE):
    with db() as c:
        chats = [r["chat_id"] for r in c.execute("SELECT chat_id FROM users WHERE daily=1")]
    for chat_id in chats:
        text = format_tasks(chat_id)
        if text == "No pending tasks.":
            continue
        try:
            await context.bot.send_message(chat_id=chat_id, text="Good morning! Your pending tasks:\n\n" + text)
        except Exception as e:
            log.warning("could not send summary to %s: %s", chat_id, e)


def main():
    missing = [k for k in ("TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY") if not os.getenv(k)]
    if missing:
        raise SystemExit(
            "\nMissing in your .env file: " + ", ".join(missing) + "\n"
            "Check that the file is named exactly .env (not .env.txt), is in the same "
            "folder as bot.py, and has lines like KEY=value with no spaces around '='."
        )
    init_db()
    app = Application.builder().token(os.environ["TELEGRAM_BOT_TOKEN"]).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler("clear", clear_cmd))
    app.add_handler(CommandHandler("daily", daily_cmd))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    app.job_queue.run_repeating(check_reminders, interval=60, first=10)
    app.job_queue.run_daily(daily_summary, time=time(DAILY_HOUR, 0, tzinfo=TZ))
    log.info("DeadlineBuddy is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
