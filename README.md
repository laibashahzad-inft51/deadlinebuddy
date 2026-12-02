# DeadlineBuddy - Telegram AI Agent for Student Deadlines

DeadlineBuddy is a Telegram bot that tracks assignment, quiz and exam deadlines.
Students talk to it in plain English or Roman Urdu, and an LLM agent (Google Gemini) decides what
to do: save a task, list tasks, reschedule, mark done, delete, or build a study
priority order. It also reads course-outline PDFs and sends automatic reminders.

## Features

| Feature | How it works |
|---|---|
| Natural-language tasks | "OS assignment due Friday 5pm", "kal 11 baje DBMS quiz hai" |
| Tool-calling agent | Gemini chooses between `add_task`, `list_tasks`, `update_task`, `mark_done`, `delete_task` |
| Smart prioritization | "What should I do first?" -> agent lists tasks and ranks them |
| PDF course outline | Send a PDF; the agent extracts every deadline and saves it |
| Reminders | Automatic message 24 hours and 2 hours before each deadline |
| Daily summary | Morning message with pending tasks (`/daily on|off`) |
| Short-term memory | Remembers the last few messages so follow-ups work |
| Multi-user | Every Telegram chat has its own private task list |

## Architecture

```
Student (Telegram)
      |
      v
python-telegram-bot  --->  Agent loop (agent_reply)
      ^                         |  sends message + tool list to Gemini
      |                         v
 Job queue                 Gemini decides: answer, or call a tool
 (reminders, daily)             |
      ^                         v
      |                  run_tool()  <--->  SQLite (tasks.db)
      +------------------------+
```

The agent loop repeats until Gemini returns a final text answer:
message -> Gemini -> tool call -> tool result -> Gemini -> ... -> reply.

## Setup

1. Install Python 3.10+.
2. Create a bot: Telegram -> `@BotFather` -> `/newbot` -> copy the token.
3. Get a free Gemini API key: aistudio.google.com -> Get API key (Google account only, no card).
4. Install and configure:

```bash
pip install -r requirements.txt
cp .env.example .env        # Windows: copy .env.example .env
# edit .env and paste both keys (TELEGRAM_BOT_TOKEN and GEMINI_API_KEY)
python test_bot.py          # optional: offline self-test
python bot.py
```

5. Open your bot in Telegram and send `/start`.

## Commands

- `/start`, `/help` - intro and examples
- `/list` - pending tasks (no LLM call, instant and free)
- `/daily on|off` - morning summary
- `/clear` - clear chat memory (tasks are kept)

## Deployment

- **Easiest for demo:** run on your own laptop with `python bot.py`.
- **24/7:** Railway or a VPS. The repo has a `Procfile` and `Dockerfile`.
  SQLite is a file, so attach a persistent volume (Docker: mount `/data`) or
  tasks will be lost when the container restarts. Free tiers that wipe the disk
  are not suitable unless you move to a hosted database.

## Project structure

```
bot.py            main program (database, tools, agent loop, Telegram, jobs)
test_bot.py       offline tests with a fake Gemini
requirements.txt  dependencies
.env.example      configuration template
Procfile, Dockerfile   deployment
```

## Demo script (for presentation)

1. `/start`
2. "OS assignment due Friday 5pm" -> saved
3. "kal raat 11:59 tak DBMS quiz ki preparation submit karni hai" -> Roman Urdu
4. "what's due this week?" -> list
5. "what should I do first?" -> prioritization
6. Upload a course outline PDF -> bulk deadlines added
7. "move OS assignment to Saturday" -> update
8. Add a task due in ~2 hours and wait for the reminder
9. "mark task 1 as done"

## Report outline (suggested)

1. Introduction and problem statement (students miss deadlines)
2. Objectives
3. What is an AI agent? (LLM + tools + loop + memory)
4. System design (architecture diagram above, database tables `tasks`, `users`)
5. Implementation (libraries, tool definitions, scheduler, PDF reading)
6. Testing (offline tests + demo scenarios)
7. Limitations and future work
8. Conclusion

## Limitations and future work

- Gemini is called through its plain REST API (httpx), so no extra Google SDK is required.
- The free Gemini tier has per-minute and per-day limits; if the bot says the AI is busy, wait a minute. Google may also use free-tier data to improve its products, so do not send private documents.
- If you get a 'model not found' error, open AI Studio, check the current model name and set `GEMINI_MODEL` in `.env`.
- Conversation memory is in RAM and resets when the bot restarts.
- Only PDF uploads are supported (not Word or images).
- Possible additions: Urdu-script input, voice notes, Google Calendar sync,
  group chats, weekly progress report, a web dashboard.
