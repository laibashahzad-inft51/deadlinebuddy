"""Offline tests: no Telegram or Gemini account needed.  Run:  python test_bot.py"""
import asyncio
import json
import os
import tempfile
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import httpx

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ["GEMINI_API_KEY"] = "dummy"  # tests never use your real key
import bot  # noqa: E402

bot.init_db()
CHAT = 111


def test_tools():
    due = (datetime.now(bot.TZ) + timedelta(days=2)).replace(microsecond=0).isoformat()
    assert "Saved task #1" in bot.run_tool(CHAT, "add_task", {"title": "OS assignment", "due": due})
    assert "OS assignment" in bot.run_tool(CHAT, "list_tasks", {})
    assert "Updated" in bot.run_tool(CHAT, "update_task", {"task_id": 1, "title": "OS assignment 2"})
    assert "Task not found" in bot.run_tool(999, "mark_done", {"task_id": 1})  # other user can't touch it
    assert "Marked" in bot.run_tool(CHAT, "mark_done", {"task_id": 1})
    assert bot.run_tool(CHAT, "list_tasks", {}) == "No pending tasks."
    assert "Deleted" in bot.run_tool(CHAT, "delete_task", {"task_id": 1})
    print("tools OK")


def fake_gemini(request: httpx.Request) -> httpx.Response:
    """Pretends to be Gemini: first asks to add a task, then gives a final answer."""
    body = json.loads(request.content)
    assert request.headers["x-goog-api-key"] == "dummy"
    assert body["tools"][0]["functionDeclarations"]
    last = body["contents"][-1]
    if "functionResponse" in last["parts"][0]:
        assert "Saved task" in last["parts"][0]["functionResponse"]["response"]["result"]
        return httpx.Response(200, json={"candidates": [{"content": {
            "role": "model", "parts": [{"text": "Saved your DBMS quiz!"}]}}]})
    due = (datetime.now(bot.TZ) + timedelta(days=1)).isoformat()
    return httpx.Response(200, json={"candidates": [{"content": {
        "role": "model", "parts": [{"functionCall": {
            "name": "add_task", "args": {"title": "DBMS quiz", "due": due}}}]}}]})


def test_agent_loop():
    bot._http = httpx.AsyncClient(transport=httpx.MockTransport(fake_gemini))
    reply = asyncio.run(bot.agent_reply(CHAT, [{"text": "kal DBMS quiz hai"}]))
    assert reply == "Saved your DBMS quiz!"
    assert "DBMS quiz" in bot.format_tasks(CHAT)
    assert [m["role"] for m in bot.HISTORY[CHAT]] == ["user", "model"]
    print("agent loop OK")


def test_errors():
    bot._http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(404, json={"error": {"message": "model not found"}})))
    try:
        asyncio.run(bot.generate([{"role": "user", "parts": [{"text": "hi"}]}]))
        raise AssertionError("should have failed")
    except bot.GeminiError as e:
        assert e.code == 404
    print("error handling OK")


def test_fallback_model():
    """Primary model is overloaded (503) -> the bot must switch to the fallback model."""
    async def no_sleep(_):
        pass
    real_sleep, bot.asyncio.sleep = bot.asyncio.sleep, no_sleep
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if f"/{bot.MODEL}:" in request.url.path:
            return httpx.Response(503, json={"error": {"status": "UNAVAILABLE"}})
        return httpx.Response(200, json={"candidates": [{"content": {
            "role": "model", "parts": [{"text": "hello from fallback"}]}}]})

    try:
        bot._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        data = asyncio.run(bot.generate([{"role": "user", "parts": [{"text": "hi"}]}]))
    finally:
        bot.asyncio.sleep = real_sleep
    assert data["candidates"][0]["content"]["parts"][0]["text"] == "hello from fallback"
    assert len(seen) == 5, seen  # 4 tries on primary + 1 on fallback
    print("fallback model OK")


def test_network_retry():
    """Connection drops twice, then works -> the user must still get an answer."""
    async def no_sleep(_):
        pass
    real_sleep, bot.asyncio.sleep = bot.asyncio.sleep, no_sleep
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] <= 2:
            raise httpx.ReadTimeout("simulated timeout", request=request)
        return httpx.Response(200, json={"candidates": [{"content": {
            "role": "model", "parts": [{"text": "ok after retry"}]}}]})

    try:
        bot._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        data = asyncio.run(bot.generate([{"role": "user", "parts": [{"text": "hi"}]}]))
    finally:
        bot.asyncio.sleep = real_sleep
    assert data["candidates"][0]["content"]["parts"][0]["text"] == "ok after retry"
    assert calls["n"] == 3
    print("network retry OK")


def test_tool_declarations():
    decls = bot.tool_declarations()
    assert [d["name"] for d in decls] == ["add_task", "list_tasks", "update_task", "mark_done", "delete_task"]
    assert "parameters" not in decls[1]  # list_tasks has no arguments
    print("tool declarations OK")


def test_reminders():
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text):
            sent.append((chat_id, text))

    ctx = NS(bot=FakeBot())
    soon = (datetime.now(bot.TZ) + timedelta(hours=1)).isoformat()
    bot.run_tool(CHAT, "add_task", {"title": "Urgent lab", "due": soon})
    asyncio.run(bot.check_reminders(ctx))
    asyncio.run(bot.check_reminders(ctx))  # second run must NOT resend
    urgent = [s for s in sent if "Urgent lab" in s[1]]
    assert len(urgent) == 1, sent
    print("reminders OK")


def test_history_trim():
    h = [{"role": "user" if i % 2 == 0 else "assistant", "content": str(i)} for i in range(30)]
    bot.trim_history(h)
    assert len(h) <= bot.HISTORY_LIMIT and h[0]["role"] == "user"
    print("history OK")


if __name__ == "__main__":
    test_tools()
    test_tool_declarations()
    test_agent_loop()
    test_errors()
    test_fallback_model()
    test_network_retry()
    test_reminders()
    test_history_trim()
    print("ALL TESTS PASSED")
