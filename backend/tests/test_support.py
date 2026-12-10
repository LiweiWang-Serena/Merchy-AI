"""
Tests for support_agent.py. No network and no API key: a scripted fake
stands in for the Claude API client, returning the same kinds of content
blocks (text, tool_use) the real Messages API returns.
"""

import json
import logging
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).parent.parent))

import checkout
import db
import demo_catalog
import support_agent
import tracing
from tests.test_new_item import expect_error
from tests.test_store_import import temp_database, admin_client


def text(t):
    return SimpleNamespace(type="text", text=t)


def tool_use(id_, name, args):
    return SimpleNamespace(type="tool_use", id=id_, name=name, input=args)


class FakeClaude:
    """Returns scripted responses in order and records every request."""
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **request):
        self.calls.append(json.loads(json.dumps(request, default=lambda o: o.__dict__)))
        return self.responses.pop(0)


def response(stop_reason, *blocks):
    return SimpleNamespace(stop_reason=stop_reason, content=list(blocks))


@contextmanager
def claude(fake):
    original = support_agent.CLIENT_FACTORY
    support_agent.CLIENT_FACTORY = lambda: fake
    support_agent._recent_by_ip.clear()
    support_agent.reset_breakers()
    try:
        yield fake
    finally:
        support_agent.CLIENT_FACTORY = original


@contextmanager
def offline():
    original = support_agent.CLIENT_FACTORY
    support_agent.CLIENT_FACTORY = lambda: None
    support_agent._recent_by_ip.clear()
    support_agent.reset_breakers()
    try:
        yield
    finally:
        support_agent.CLIENT_FACTORY = original


def test_the_instructions_carry_tone_articles_corrections_and_the_ai_disclosure():
    settings = {**support_agent.DEFAULT_SETTINGS, "tone": "Cheerful and brief."}
    prompt = support_agent.build_system_prompt(
        settings, [{"title": "Returns", "content": "30 days, unused."}],
        [{"question": "Do you ship to Canada?", "answer": "Not yet, sorry! US only for now."}])
    assert "Cheerful and brief." in prompt and "## Returns\n30 days, unused." in prompt
    assert "Not yet, sorry! US only for now." in prompt
    assert "never claim to be a person" in prompt
    assert "Never share details of anyone else's order" in prompt


def test_the_assistant_looks_products_up_and_answers_with_real_data():
    with temp_database():
        demo_catalog.install(300, backup=False)
        fake = FakeClaude(
            response("tool_use", text("Let me check."), tool_use("t1", "search_products", {"query": "carburetor"})),
            response("end_turn", text("We have a few carburetors in stock!")))
        with claude(fake):
            result = support_agent.chat(None, "Do you have carburetors?")
        convo = support_agent.get_conversation(result["conversation_id"])
    assert result["reply"] == "We have a few carburetors in stock!" and result["mode"] == "ai"
    first, second = fake.calls
    assert first["model"] == support_agent.DEFAULT_MODEL and first["tools"] == support_agent.model_tools()
    assert first["messages"] == [{"role": "user", "content": "Do you have carburetors?"}]
    tool_result = second["messages"][-1]["content"][0]
    assert tool_result["type"] == "tool_result" and tool_result["tool_use_id"] == "t1"
    found = json.loads(tool_result["content"])
    assert found["products"] and all("carburetor" in p["title"].lower() for p in found["products"])
    assert found["products"][0]["link"].startswith("/product?sku=")
    assert [m["role"] for m in convo["messages"]] == ["customer", "assistant"]


def test_the_conversation_continues_with_its_history():
    with temp_database():
        fake = FakeClaude(response("end_turn", text("Hi Serena!")), response("end_turn", text("Sure.")))
        with claude(fake):
            first = support_agent.chat(None, "Hi, I'm Serena")
            support_agent.chat(first["conversation_id"], "Can you help me?")
    assert fake.calls[1]["messages"] == [
        {"role": "user", "content": "Hi, I'm Serena"},
        {"role": "assistant", "content": "Hi Serena!"},
        {"role": "user", "content": "Can you help me?"},
    ]


def test_order_lookups_need_the_matching_email_and_reveal_nothing_otherwise():
    with temp_database():
        demo_catalog.install(50, backup=False)
        sku = db.get_connection().execute("SELECT sku FROM products WHERE inventory_qty > 2 LIMIT 1").fetchone()[0]
        session = checkout.create_session([{"sku": sku, "quantity": 1}], "Buyer@Example.com")
        checkout.confirm_payment(session["session_id"], "4242424242424242", "12/30", "123")
        order_id = db.get_connection().execute("SELECT id FROM orders").fetchone()[0]
        wrong = support_agent.run_tool("check_order", {"order_number": order_id, "email": "someone@else.com"}, "c")
        missing = support_agent.run_tool("check_order", {"order_number": 999, "email": "buyer@example.com"}, "c")
        right = support_agent.run_tool("check_order", {"order_number": order_id, "email": "buyer@example.com"}, "c")
    assert wrong == missing == {"found": False, "note": "No order matches that number and email."}
    assert right["found"] and right["status"] == "paid" and right["items"][0]["quantity"] == 1
    assert "card" not in json.dumps(right).lower()


def test_asking_for_a_person_flags_the_conversation_for_the_team():
    with temp_database():
        fake = FakeClaude(
            response("tool_use", tool_use("t1", "request_human", {"email": "a@b.com", "summary": "Wants a bulk quote."})),
            response("end_turn", text("I've passed this to the team; they'll email you.")))
        with claude(fake):
            result = support_agent.chat(None, "Can a person give me a bulk quote? a@b.com")
        convo = support_agent.get_conversation(result["conversation_id"])
    assert result["needs_human"] is True
    assert convo["customer_email"] == "a@b.com" and convo["handoff_summary"] == "Wants a bulk quote."


def test_without_an_api_key_it_answers_from_articles_or_offers_a_person():
    with temp_database(), offline():
        returns = support_agent.chat(None, "What is your return policy for unused parts?")
        unknown = support_agent.chat(None, "Can you recommend a good movie?")
    assert returns["mode"] == "offline" and "30 days" in returns["reply"]
    assert "person on our team" in unknown["reply"]


def test_a_failing_api_gives_a_friendly_answer_instead_of_an_error():
    class Broken:
        messages = SimpleNamespace(create=lambda **kw: (_ for _ in ()).throw(RuntimeError("network down")))
    with temp_database(), claude(Broken()):
        result = support_agent.chat(None, "Hello?")
    assert "having trouble" in result["reply"]


def test_corrections_become_examples_in_the_next_conversation():
    with temp_database():
        fake = FakeClaude(response("end_turn", text("I think so?")), response("end_turn", text("Not yet.")))
        with claude(fake):
            first = support_agent.chat(None, "Do you ship to Canada?")
            support_agent.review_message(first["message_id"], rating=-1,
                                         correction="Not yet, sorry! We ship within the US for now.")
            support_agent.chat(None, "Shipping to Toronto?")
    assert "Not yet, sorry! We ship within the US for now." in fake.calls[1]["system"]
    assert "Customer: Do you ship to Canada?" in fake.calls[1]["system"]


def test_limits_protect_the_bill():
    with temp_database(), offline():
        expect_error(support_agent.chat, None, "x" * 1001, contains="under 1000")
        expect_error(support_agent.chat, None, "   ", contains="Type a message")
        for _ in range(support_agent.MAX_MESSAGES_PER_MINUTE):
            support_agent.check_rate("1.2.3.4")
        expect_error(support_agent.check_rate, "1.2.3.4", kind=support_agent.TooMany, contains="wait a moment")


def test_the_admin_can_edit_articles_and_settings_and_samples_are_flagged():
    with temp_database():
        articles = support_agent.list_knowledge()
        assert articles and all(a["is_sample"] == 1 for a in articles)
        edited = support_agent.save_knowledge("Shipping", "We ship within 2 business days.", articles[0]["id"])
        assert edited[0]["is_sample"] == 0 and edited[0]["content"] == "We ship within 2 business days."
        support_agent.delete_knowledge(articles[1]["id"])
        assert len(support_agent.list_knowledge()) == len(articles) - 1
        settings = support_agent.save_settings({"assistant_name": "Eagle Helper"})
        assert settings["assistant_name"] == "Eagle Helper" and settings["tone"] == support_agent.DEFAULT_SETTINGS["tone"]
        expect_error(support_agent.save_settings, {"greeting": " "}, contains="can't be empty")


def test_chat_is_public_but_training_needs_sign_in():
    import app as app_module
    with temp_database(), offline():
        public = app_module.app.test_client()
        assert public.get("/api/support/config").status_code == 200
        chat = public.post("/api/support/chat", json={"message": "How long does shipping take?"})
        assert chat.status_code == 200 and "business day" in chat.get_json()["reply"]
        for path in ("/api/support/admin", f"/api/support/conversations/{chat.get_json()['conversation_id']}"):
            assert public.get(path).status_code == 401
        assert public.post("/api/support/knowledge", json={"title": "x", "content": "y"}).status_code == 401
        admin = admin_client()
        data = admin.get("/api/support/admin").get_json()
        assert data["conversations"][0]["first_question"] == "How long does shipping take?"
        review = admin.post(f"/api/support/messages/{chat.get_json()['message_id']}/review",
                            json={"rating": 1, "correction": None})
        assert review.status_code == 200


# ---- Handing over to a person ----

@contextmanager
def slack_recorder():
    import notifications
    from tests.test_marketplace import env
    sent = []
    original, background = notifications.send_slack, notifications.BACKGROUND
    notifications.send_slack, notifications.BACKGROUND = sent.append, False
    try:
        with env(SLACK_WEBHOOK_URL="https://hooks.slack.test/T/B/X", NOTIFY_EMAIL_TO=None, SITE_URL="https://shop.test"):
            yield sent
    finally:
        notifications.send_slack, notifications.BACKGROUND = original, background


def test_the_ai_keeps_helping_until_a_person_replies_then_waits_until_resolved():
    with temp_database(), slack_recorder() as slack:
        support_agent.save_settings({"staff_name": "Serena"})
        fake = FakeClaude(
            response("tool_use", tool_use("t1", "request_human", {"email": "kim@example.com", "summary": "Bulk order."})),
            response("end_turn", text("I've asked the team to jump in.")),
            response("end_turn", text("Yes, I'm here! Serena will reply soon. Anything I can check meanwhile?")),
            response("end_turn", text("Glad Serena could help! Anything else?")))
        with claude(fake):
            handoff = support_agent.chat(None, "I need 40 carburetors, can a person help? kim@example.com")
            convo_id = handoff["conversation_id"]
            meanwhile = support_agent.chat(convo_id, "Are you there?")        # nobody has replied yet: the AI helps
            support_agent.staff_reply(convo_id, "Hi Kim, this is Serena. I can do 40 at $19 each.")
            new = support_agent.messages_after(convo_id, meanwhile["message_id"])
            quiet = support_agent.chat(convo_id, "Great, can you send an invoice?")   # Serena has taken over
            assert len(fake.calls) == 3
            support_agent.resolve(convo_id)
            after = support_agent.chat(convo_id, "Thanks, that works!")
    assert handoff["needs_human"] and handoff["notice"] == support_agent.HUMAN_NOTICE
    assert meanwhile["reply"].startswith("Yes, I'm here") and meanwhile["needs_human"]
    assert support_agent.WAITING_NOTE.strip() in fake.calls[2]["system"]    # it knows the team has the chat
    assert quiet["mode"] == "waiting" and quiet["reply"] is None
    assert new["messages"] == [{"id": new["messages"][0]["id"], "role": "staff", "staff_name": "Serena",
                                "text": "Hi Kim, this is Serena. I can do 40 at $19 each."}]
    assert after["reply"] == "Glad Serena could help! Anything else?" and not after["needs_human"]
    history = fake.calls[3]["messages"]
    assert {"role": "assistant", "content": "[Serena, a person on the team, replied:] Hi Kim, this is Serena. "
            "I can do 40 at $19 each."} in history
    assert len(slack) == 1                                      # one alert; the follow-ups came within 10 minutes
    assert "Bulk order." in slack[0] and "kim@example.com" in slack[0]
    assert f"https://shop.test/admin/support?c={convo_id}" in slack[0]


def test_a_waiting_customer_triggers_another_reminder_after_ten_minutes():
    with temp_database(), slack_recorder() as slack, offline():
        convo_id = support_agent.chat(None, "Hello")["conversation_id"]
        support_agent.run_tool("request_human", {"summary": "Wants a refund."}, convo_id)
        conn = db.get_connection()
        conn.execute("UPDATE support_conversations SET notified_at = '2026-01-01 09:00:00' WHERE id = ?", (convo_id,))
        conn.commit()
        conn.close()
        support_agent.chat(convo_id, "Still waiting on my refund")
    assert len(slack) == 2 and "Still waiting on my refund" in slack[1]


def test_email_notifications_go_through_smtp():
    import notifications
    from tests.test_marketplace import env
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent["server"] = (host, port)
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def starttls(self):
            sent["tls"] = True
        def login(self, user, password):
            sent["login"] = user
        def send_message(self, message):
            sent["message"] = message

    original_smtp, background = notifications.smtplib.SMTP, notifications.BACKGROUND
    notifications.smtplib.SMTP, notifications.BACKGROUND = FakeSMTP, False
    try:
        with env(SLACK_WEBHOOK_URL=None, NOTIFY_EMAIL_TO="team@shop.test", SMTP_HOST="smtp.test",
                 SMTP_PORT="587", SMTP_USER="bot@shop.test", SMTP_PASSWORD="app-password", NOTIFY_EMAIL_FROM=None):
            used = notifications.notify("conv_x", "A customer asked for a person", [("Email", "a@b.com")])
    finally:
        notifications.smtplib.SMTP, notifications.BACKGROUND = original_smtp, background
    message = sent["message"]
    assert used == ["email"] and sent["server"] == ("smtp.test", 587) and sent["tls"] and sent["login"] == "bot@shop.test"
    assert message["To"] == "team@shop.test" and message["From"] == "bot@shop.test"
    assert message["Subject"] == "Shop chat: A customer asked for a person" and "Email: a@b.com" in message.get_content()


def test_only_the_ai_answers_can_be_reviewed():
    with temp_database(), offline():
        convo_id = support_agent.chat(None, "Hello")["conversation_id"]
        staff = support_agent.staff_reply(convo_id, "Hi, a person here.")["messages"][-1]
        expect_error(support_agent.review_message, staff["id"], -1, "x", contains="AI assistant's answers")


def test_the_chat_window_can_poll_but_replying_and_resolving_need_sign_in():
    import app as app_module
    with temp_database(), offline():
        public = app_module.app.test_client()
        convo_id = public.post("/api/support/chat", json={"message": "Hi"}).get_json()["conversation_id"]
        polled = public.get(f"/api/support/chat/{convo_id}/messages?after=0")
        assert polled.status_code == 200 and len(polled.get_json()["messages"]) == 2
        assert public.get("/api/support/chat/conv_unknown/messages").status_code == 404
        assert public.post(f"/api/support/conversations/{convo_id}/reply", json={"text": "x"}).status_code == 401
        assert public.post(f"/api/support/conversations/{convo_id}/resolve").status_code == 401
        admin = admin_client()
        assert admin.post(f"/api/support/conversations/{convo_id}/reply", json={"text": "Hello from a person"}).status_code == 200
        assert admin.get("/api/support/admin").get_json()["conversations"][0]["last_by"] == "staff"


def test_older_databases_get_the_new_columns():
    # SQLite-specific: on PostgreSQL, every test already runs the
    # ADD COLUMN IF NOT EXISTS path in db.ensure_schema().
    import sqlite3
    with temp_database():
        if db.is_postgres():
            return
        db.forget_schema()
        path = db.DB_PATH
        path.unlink()
        old = sqlite3.connect(path)
        old.execute("""CREATE TABLE support_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL,
                       role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL, rating INTEGER, correction TEXT)""")
        old.commit()
        old.close()
        db.ensure_schema()
        columns = [r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(support_messages)")]
        assert "staff_name" in columns


def test_asking_for_a_person_works_without_an_api_key_too():
    with temp_database(), slack_recorder() as slack, offline():
        result = support_agent.chat(None, "I'd like to talk to a person, please.")
        waiting = support_agent.chat(result["conversation_id"], "Hello?")
        chinese = support_agent.chat(None, "我想找人工客服")
    assert result["needs_human"] and result["reply"] == support_agent.OFFLINE_HANDOFF_REPLY
    assert waiting["mode"] == "waiting"
    assert chinese["needs_human"]
    assert len(slack) == 2 and "Asked for a person" in slack[0]


# ---- Gemini ----

class FakeGeminiTypes:
    """Stands in for google.genai.types: records what the adapter builds."""
    class Content:
        def __init__(self, role, parts):
            self.role, self.parts = role, parts

    class Part:
        @staticmethod
        def from_text(text):
            return {"text": text}

        @staticmethod
        def from_function_response(name, response, id=None):
            return {"function_response": {"name": name, "response": response, "id": id}}

    class GenerateContentConfig:
        def __init__(self, **settings):
            self.__dict__.update(settings)

    class Tool:
        def __init__(self, function_declarations):
            self.function_declarations = function_declarations

    class AutomaticFunctionCallingConfig:
        def __init__(self, disable):
            self.disable = disable


class FakeGemini:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []
        self.models = SimpleNamespace(generate_content=self._generate)

    def _generate(self, model, contents, config):
        self.calls.append({"model": model, "contents": list(contents), "config": config})
        return self.responses.pop(0)


def gemini_reply(text=None, calls=()):
    function_calls = [SimpleNamespace(id=i, name=n, args=a) for i, n, a in calls]
    return SimpleNamespace(text=text, function_calls=function_calls or None,
                           candidates=[SimpleNamespace(content=FakeGeminiTypes.Content(
                               "model", [{"function_call": n} for _, n, _ in calls]))])


def test_gemini_answers_with_the_same_articles_tools_and_live_data():
    with temp_database():
        demo_catalog.install(300, backup=False)
        fake = FakeGemini(gemini_reply(calls=[("fc1", "search_products", {"query": "carburetor"})]),
                          gemini_reply(text="Yes, we have carburetors in stock!"))
        adapter = support_agent.GeminiAdapter(fake, FakeGeminiTypes, "gemini-2.5-flash")
        with claude(adapter):
            result = support_agent.chat(None, "Any carburetors?")
    first, second = fake.calls
    assert result["reply"] == "Yes, we have carburetors in stock!" and result["mode"] == "ai"
    assert first["model"] == "gemini-2.5-flash"
    assert [c.role for c in first["contents"]] == ["user"] and first["contents"][0].parts == [{"text": "Any carburetors?"}]
    config = first["config"]
    assert "## Returns" in config.system_instruction and config.automatic_function_calling.disable is True
    declared = config.tools[0].function_declarations
    assert [d["name"] for d in declared] == [t["name"] for t in support_agent.TOOLS]
    assert declared[0]["parameters"] == support_agent.TOOLS[0]["input_schema"]
    sent_back = second["contents"][-1]
    assert sent_back.role == "user"
    response = sent_back.parts[0]["function_response"]
    assert response["name"] == "search_products" and response["id"] == "fc1"
    assert all("carburetor" in p["title"].lower() for p in response["response"]["result"]["products"])


def test_gemini_sees_the_model_side_as_model_and_merged_customer_messages():
    with temp_database(), slack_recorder():
        fake = FakeGemini(gemini_reply(text="Hi! How can I help?"), gemini_reply(text="Got it, thanks."))
        adapter = support_agent.GeminiAdapter(fake, FakeGeminiTypes, "gemini-2.5-flash")
        with claude(adapter):
            convo_id = support_agent.chat(None, "Hello")["conversation_id"]
            support_agent.staff_reply(convo_id, "Let me check that for you.")
            support_agent.chat(convo_id, "First while waiting")      # a person took over: saved, not sent
            support_agent.resolve(convo_id)
            support_agent.chat(convo_id, "Second message")
    contents = fake.calls[1]["contents"]
    assert [c.role for c in contents] == ["user", "model", "user"]
    assert contents[2].parts == [{"text": "First while waiting\n\nSecond message"}]


def test_which_ai_answers_depends_on_the_keys():
    from tests.test_marketplace import env
    cases = [
        ({"ANTHROPIC_API_KEY": "a", "GEMINI_API_KEY": None, "SUPPORT_PROVIDER": None}, "claude", support_agent.DEFAULT_MODEL),
        ({"ANTHROPIC_API_KEY": None, "GEMINI_API_KEY": "g", "SUPPORT_PROVIDER": None}, "gemini", support_agent.DEFAULT_GEMINI_MODEL),
        ({"ANTHROPIC_API_KEY": "a", "GEMINI_API_KEY": "g", "SUPPORT_PROVIDER": None}, "claude", support_agent.DEFAULT_MODEL),
        ({"ANTHROPIC_API_KEY": "a", "GEMINI_API_KEY": "g", "SUPPORT_PROVIDER": "gemini"}, "gemini", support_agent.DEFAULT_GEMINI_MODEL),
        ({"ANTHROPIC_API_KEY": None, "GEMINI_API_KEY": None, "SUPPORT_PROVIDER": None}, None, support_agent.DEFAULT_MODEL),
    ]
    for settings, expected, model_name in cases:
        with env(SUPPORT_MODEL=None, **settings):
            assert support_agent.provider() == expected, settings
            assert support_agent.model() == model_name, settings
    with env(GEMINI_API_KEY="g", ANTHROPIC_API_KEY=None, SUPPORT_PROVIDER=None, SUPPORT_MODEL="gemini-3.8-flash"):
        assert support_agent.model() == "gemini-3.8-flash"


def test_a_failing_gemini_call_gives_the_friendly_answer():
    class Broken:
        def respond(self, *args):
            raise RuntimeError("quota exceeded")
    with temp_database(), claude(Broken()):
        assert support_agent.chat(None, "Hi")["reply"] == support_agent.TROUBLE_REPLY


# ---- Tracing, ratings and backups ----

def with_usage(reply, input_tokens, output_tokens):
    reply.usage = SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens)
    return reply


def saved_traces():
    conn = db.get_connection()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM support_traces ORDER BY id")]
    finally:
        conn.close()


class Flaky:
    """A Claude client that plays scripted steps in order: a response to return or an exception to raise."""
    def __init__(self, *steps):
        self.steps, self.calls = list(steps), 0
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **request):
        self.calls += 1
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class HttpError(Exception):
    def __init__(self, status_code):
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


@contextmanager
def backups(*candidates):
    original = support_agent.FALLBACK_FACTORY
    support_agent.FALLBACK_FACTORY = lambda: list(candidates)
    try:
        yield
    finally:
        support_agent.FALLBACK_FACTORY = original


@contextmanager
def no_retry_delay():
    original = support_agent.RETRY_DELAY_SECONDS
    support_agent.RETRY_DELAY_SECONDS = 0
    try:
        yield
    finally:
        support_agent.RETRY_DELAY_SECONDS = original


def test_each_ai_reply_is_traced_with_model_tokens_tools_and_timing():
    with temp_database():
        fake = FakeClaude(
            with_usage(response("tool_use", tool_use("t1", "check_order", {"order_number": 999, "email": "buyer@example.com"})), 900, 40),
            with_usage(response("end_turn", text("I couldn't find that order.")), 1200, 60))
        with claude(fake):
            result = support_agent.chat(None, "Where is order 999? buyer@example.com")
        [trace] = saved_traces()
    assert trace["message_id"] == result["message_id"] and trace["kind"] == "chat"
    assert trace["status"] == "ok" and trace["llm_calls"] == 2 and trace["handoff"] == 0
    assert (trace["input_tokens"], trace["output_tokens"]) == (2100, 100)
    assert trace["model"] == support_agent.DEFAULT_MODEL and trace["prompt_version"] == support_agent.PROMPT_VERSION
    assert len(trace["prompt_hash"]) == 12 and trace["latency_ms"] >= 0
    [tool] = json.loads(trace["tools_json"])
    assert tool["name"] == "check_order" and tool["ok"] is True and tool["result"] == {"found": False}
    assert tool["args"] == {"order_number": 999, "email": "b***@example.com"}     # emails are masked


def test_a_failing_ai_call_is_logged_and_traced_instead_of_swallowed():
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    support_logger = logging.getLogger("merchy.support")
    support_logger.addHandler(handler)
    try:
        with temp_database(), claude(Flaky(RuntimeError("model retired"))):
            result = support_agent.chat(None, "Hello?")
            [trace] = saved_traces()
    finally:
        support_logger.removeHandler(handler)
    assert result["reply"] == support_agent.TROUBLE_REPLY
    assert trace["status"] == "failed" and "model retired" in trace["error"]
    [attempt] = json.loads(trace["attempts_json"])
    assert attempt["ok"] is False and attempt["error"].startswith("RuntimeError")
    assert any("model retired" in r.getMessage() for r in records)


def test_a_backup_model_answers_when_the_main_one_fails():
    backup = FakeClaude(response("end_turn", text("Backup here, happy to help!")))
    with temp_database(), claude(Flaky(HttpError(404))), backups(("backup:spare", lambda: backup, "spare-model")):
        result = support_agent.chat(None, "Do you ship to Canada?")
        [trace] = saved_traces()
    assert result["reply"] == "Backup here, happy to help!" and result["mode"] == "ai"
    assert backup.calls[0]["model"] == "spare-model"
    assert trace["status"] == "fallback" and trace["served_by"] == "backup:spare" and trace["model"] == "spare-model"
    first, second = json.loads(trace["attempts_json"])
    assert first["ok"] is False and "404" in first["error"] and second["ok"] is True


def test_a_temporary_error_is_retried_once_before_moving_on():
    flaky = Flaky(HttpError(503), response("end_turn", text("Back again!")))
    with temp_database(), no_retry_delay(), claude(flaky):
        result = support_agent.chat(None, "Hi")
        [trace] = saved_traces()
    assert result["reply"] == "Back again!" and flaky.calls == 2 and trace["status"] == "ok"
    first, second = json.loads(trace["attempts_json"])
    assert (first["ok"], second["ok"], second["retry"]) == (False, True, True)


def test_when_every_model_fails_a_matching_store_article_still_answers():
    with temp_database(), claude(Flaky(RuntimeError("down"))):
        result = support_agent.chat(None, "What is your return policy for unused parts?")
    assert result["reply"].startswith(support_agent.FALLBACK_ARTICLE_INTRO) and "30 days" in result["reply"]


def test_a_model_that_keeps_failing_is_skipped_for_a_while():
    rounds = support_agent.BREAKER_THRESHOLD + 1
    broken = Flaky(*[RuntimeError("down") for _ in range(rounds)])
    backup = FakeClaude(*[response("end_turn", text("Backup reply")) for _ in range(rounds)])
    with temp_database(), claude(broken), backups(("backup:spare", lambda: backup, "spare-model")):
        for _ in range(rounds):
            support_agent.chat(None, "Hi")
        last = saved_traces()[-1]
    assert broken.calls == support_agent.BREAKER_THRESHOLD      # the last chat didn't call it at all
    skipped = json.loads(last["attempts_json"])[0]
    assert skipped["ok"] is False and skipped["error"].startswith("skipped") and last["status"] == "fallback"


def test_a_backup_does_not_repeat_an_action_the_failed_model_already_took():
    first_model = Flaky(response("tool_use", tool_use("t1", "request_human", {"summary": "Wants a person."})),
                        RuntimeError("stream broke"))
    backup = FakeClaude(response("tool_use", tool_use("b1", "request_human", {"summary": "Wants a person."})),
                        response("end_turn", text("I've asked a person on our team to help.")))
    with temp_database(), slack_recorder() as slack, claude(first_model), \
            backups(("backup:spare", lambda: backup, "spare-model")):
        result = support_agent.chat(None, "Can I talk to a person?")
        [trace] = saved_traces()
    assert result["needs_human"] is True and len(slack) == 1 and trace["handoff"] == 1
    tools = json.loads(trace["tools_json"])
    assert [t["name"] for t in tools] == ["request_human", "request_human"] and tools[1]["reused"] is True


def test_customers_rate_ai_answers_and_the_admin_sees_the_numbers():
    import app as app_module
    with temp_database(), offline():
        public = app_module.app.test_client()
        chat = public.post("/api/support/chat", json={"message": "How long does shipping take?"}).get_json()

        def rate(conversation_id, message_id, rating):
            return public.post("/api/support/feedback", json={
                "conversation_id": conversation_id, "message_id": message_id, "rating": rating}).status_code

        assert rate(chat["conversation_id"], chat["message_id"], 1) == 200
        assert rate("conv_someone_else", chat["message_id"], -1) == 400
        assert rate(chat["conversation_id"], chat["customer_message_id"], 1) == 400   # only AI answers
        assert rate(chat["conversation_id"], chat["message_id"], 5) == 400
        assert public.get("/api/support/metrics").status_code == 401
        admin = admin_client()
        metrics = admin.get("/api/support/metrics?days=7").get_json()
        convo = admin.get(f"/api/support/conversations/{chat['conversation_id']}").get_json()
    assert metrics["replies"] == 1 and metrics["customer_feedback"] == {"up": 1, "down": 0, "positive_rate": 1.0}
    reply = convo["messages"][1]
    assert reply["customer_rating"] == 1 and reply["trace"]["status"] == "offline"


def test_staff_score_answers_from_1_to_5_and_low_scores_keep_a_correction():
    with temp_database(), offline():
        first = support_agent.chat(None, "Do you ship to Canada?")
        support_agent.review_message(first["message_id"], score=2, correction="Not yet, sorry! US only for now.")
        low = dict(db.get_connection().execute("SELECT rating, review_score, correction FROM support_messages "
                                               "WHERE id = ?", (first["message_id"],)).fetchone())
        expect_error(support_agent.review_message, first["message_id"], None, None, 6, contains="1 to 5")
        support_agent.review_message(first["message_id"], score=5)
        high = dict(db.get_connection().execute("SELECT rating, review_score FROM support_messages WHERE id = ?",
                                                (first["message_id"],)).fetchone())
    assert low == {"rating": -1, "review_score": 2, "correction": "Not yet, sorry! US only for now."}
    assert high == {"rating": 1, "review_score": 5}


def test_metrics_count_errors_latency_tokens_feedback_and_scores():
    with temp_database():
        with claude(FakeClaude(with_usage(response("end_turn", text("Hello!")), 500, 20))):
            ok = support_agent.chat(None, "Hi")
        with claude(Flaky(RuntimeError("down"))):
            support_agent.chat(None, "Hello?")
        support_agent.review_message(ok["message_id"], score=4)
        support_agent.customer_feedback(ok["conversation_id"], ok["message_id"], -1)
        m = tracing.metrics(days=7)
    assert m["replies"] == 2 and m["error_rate"] == 0.5 and m["fallback_rate"] == 0
    assert m["tokens"]["input"] == 500 and m["latency_ms"]["p95"] is not None
    assert m["review"] == {"count": 1, "average": 4.0} and m["customer_feedback"]["down"] == 1
    assert [row["model"] for row in m["by_model"]] == [support_agent.DEFAULT_MODEL]


def test_an_openai_compatible_service_runs_the_same_tools():
    sent = []
    replies = [
        {"choices": [{"message": {"content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
            "name": "check_order", "arguments": json.dumps({"order_number": 999, "email": "a@b.com"})}}]}}],
         "usage": {"prompt_tokens": 300, "completion_tokens": 15}},
        {"choices": [{"message": {"content": "I couldn't find that order."}}],
         "usage": {"prompt_tokens": 350, "completion_tokens": 12}},
    ]

    def post(url, json=None, headers=None, timeout=None):
        sent.append({"url": url, "body": json, "headers": headers})
        data = replies.pop(0)
        return SimpleNamespace(status_code=200, text="", json=lambda: data)

    adapter = support_agent.OpenAICompatAdapter("https://api.deepseek.com/", "sk-test", "deepseek-chat", post=post)
    with temp_database(), claude(adapter):
        result = support_agent.chat(None, "Where is order 999? a@b.com")
        [trace] = saved_traces()
    first, second = sent
    assert result["reply"] == "I couldn't find that order."
    assert first["url"] == "https://api.deepseek.com/chat/completions"
    assert first["headers"]["Authorization"] == "Bearer sk-test" and first["body"]["model"] == "deepseek-chat"
    assert first["body"]["messages"][0]["role"] == "system"
    assert [t["function"]["name"] for t in first["body"]["tools"]] == [t["name"] for t in support_agent.TOOLS]
    tool_reply = second["body"]["messages"][-1]
    assert tool_reply["role"] == "tool" and tool_reply["tool_call_id"] == "c1"
    assert json.loads(tool_reply["content"])["found"] is False
    assert (trace["input_tokens"], trace["output_tokens"]) == (650, 27) and trace["model"] == "deepseek-chat"


def test_backups_come_from_the_settings_in_order():
    from tests.test_marketplace import env
    with env(GEMINI_API_KEY="g", ANTHROPIC_API_KEY=None, SUPPORT_PROVIDER=None, SUPPORT_MODEL=None,
             SUPPORT_FALLBACK_MODEL="gemini-backup", DEEPSEEK_API_KEY="d", DEEPSEEK_MODEL=None,
             DEEPSEEK_BASE_URL=None, LOCAL_LLM_BASE_URL="http://llm:8080/v1", LOCAL_LLM_MODEL="qwen-3b"):
        found = support_agent.default_fallbacks()
        deepseek, local = found[1][1](), found[2][1]()
    assert [label for label, _, _ in found] == ["gemini:gemini-backup", "deepseek:deepseek-chat", "local:qwen-3b"]
    assert (deepseek.base_url, deepseek.model) == ("https://api.deepseek.com", "deepseek-chat")
    assert (local.base_url, local.model, local.timeout) == ("http://llm:8080/v1", "qwen-3b", 180)


# ---- Prompt v3: search before saying no, fitment from the listing, policies with their conditions ----

def test_v3_instructions_search_again_ask_before_saying_no_and_keep_conditions():
    prompt = support_agent.build_system_prompt(support_agent.DEFAULT_SETTINGS, [], [], "support-v3")
    assert "support-v3" in support_agent.PROMPT_RULES
    assert "search in English whatever language the customer uses" in prompt
    assert "search again with other names for the part" in prompt
    assert "ask one short question that narrows it down" in prompt
    assert "only say a part fits a machine when its listing says so" in prompt
    assert "keep its conditions, such as cut-off times" in prompt
    assert "Never write a full web address" in prompt


def test_the_trace_shows_which_corrections_were_used_as_examples():
    with temp_database():
        fake = FakeClaude(*[response("end_turn", text("Hmm, maybe?")) for _ in range(3)])
        with claude(fake):
            first = support_agent.chat(None, "Do you ship to Canada?")
            support_agent.review_message(first["message_id"], score=2, correction="Not yet, sorry! US only for now.")
            support_agent.chat(None, "Shipping to Toronto?")              # no embeddings in tests: the latest ones
            original = support_agent.retrieval.similar_answers
            support_agent.retrieval.similar_answers = lambda text, pairs, k: [{**pairs[0], "score": 0.91}]
            try:
                support_agent.chat(None, "Can you send it to Vancouver?")
            finally:
                support_agent.retrieval.similar_answers = original
        first_trace, latest, similar = [json.loads(t["details_json"] or "{}") for t in saved_traces()]
        by_prompt = tracing.metrics(days=7)["by_prompt"]
    assert first_trace["examples"] == [] and first_trace["examples_source"] == "none" and "listing" not in first_trace
    assert latest["examples_source"] == "latest"
    assert latest["examples"] == [{"id": first["message_id"], "question": "Do you ship to Canada?", "score": None}]
    assert similar["examples_source"] == "similar" and similar["examples"][0]["score"] == 0.91
    assert [(v["prompt_version"], v["replies"]) for v in by_prompt] == [(support_agent.PROMPT_VERSION, 3)]


def test_full_web_addresses_for_products_become_site_paths():
    assert support_agent.tidy_links("See https://shop.test/product?sku=A-1.") == ("See /product?sku=A-1.", 1)
    assert support_agent.tidy_links("Also on https://www.ebay.com/itm/123") == ("Also on https://www.ebay.com/itm/123", 0)
    reply = "Yes: [Rear Brake Cable](http://localhost:5050/product?sku=MOTO-BRK-180) is in stock."
    with temp_database(), claude(FakeClaude(response("end_turn", text(reply)))):
        result = support_agent.chat(None, "Rear brake cable?")
        [trace] = saved_traces()
    assert result["reply"] == "Yes: [Rear Brake Cable](/product?sku=MOTO-BRK-180) is in stock."
    assert json.loads(trace["details_json"])["fixed_links"] == 1


def test_the_trace_notes_when_the_customer_wrote_from_a_product_page():
    with temp_database():
        demo_catalog.install(50, backup=False)
        sku = db.get_connection().execute("SELECT sku FROM products LIMIT 1").fetchone()[0]
        fake = FakeClaude(response("end_turn", text("It fits the machines named in the listing.")))
        with claude(fake):
            support_agent.chat(None, "Does this fit my bike?", context_sku=sku)
        [trace] = saved_traces()
    assert json.loads(trace["details_json"])["listing"] == sku
    assert "The customer is writing from this listing" in fake.calls[0]["system"]


# ---- Trends, cost estimate and alerts (Quality tab) ----

def add_trace(conn, created_at, status="ok", model="m1", input_tokens=0, output_tokens=0, latency_ms=1000,
              attempts=None):
    trace = tracing.Trace("conv_test", "chat")
    trace.created_at, trace.status, trace.model = created_at, status, model
    trace.input_tokens, trace.output_tokens, trace.latency_ms = input_tokens, output_tokens, latency_ms
    trace.attempts = attempts or []
    tracing.save(conn, trace, None)


def test_metrics_have_a_point_per_day_and_a_cost_estimate():
    from datetime import datetime, timedelta
    from tests.test_marketplace import env
    now = datetime.now()
    with temp_database(), env(MODEL_PRICES="m1:1/2, not-a-price, m3:x/1"):
        assert tracing.model_prices() == {"m1": (1.0, 2.0)}
        conn = db.get_connection()
        add_trace(conn, now.strftime("%Y-%m-%d %H:%M:%S"), input_tokens=1_000_000, output_tokens=500_000)
        add_trace(conn, (now - timedelta(days=2)).strftime("%Y-%m-%d 10:00:00"), status="failed", model="m2")
        conn.commit()
        conn.close()
        m = tracing.metrics(days=3)
    assert [d["replies"] for d in m["daily"]] == [1, 0, 1]                  # oldest first, empty days kept
    assert m["daily"][0]["error_rate"] == 1.0 and m["daily"][1]["error_rate"] is None
    assert m["daily"][2]["cost"] == 2.0 and m["daily"][2]["tokens"] == 1_500_000
    assert m["cost"] == {"total": 2.0, "per_reply": 2.0, "priced_replies": 1, "unpriced_models": ["m2"]}


def test_alerts_flag_failures_backups_and_slow_replies_only_with_enough_replies():
    from datetime import datetime
    from tests.test_marketplace import env
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    backup = [{"model": "gemini:gemini-does-not-exist", "ok": False}, {"model": "gemini:gemini-3.1-flash-lite", "ok": True}]
    with temp_database(), env(ALERT_P95_SECONDS="5"):
        conn = db.get_connection()
        for _ in range(4):
            add_trace(conn, now)
        add_trace(conn, now, status="failed")
        assert [a["code"] for a in tracing.alerts(conn)] == ["errors"]          # 5 replies: enough to judge
        add_trace(conn, now, status="fallback", attempts=backup)
        add_trace(conn, now, status="fallback", attempts=backup, latency_ms=12000)
        found = tracing.alerts(conn)
        conn.close()
    assert [a["code"] for a in found] == ["errors", "backup", "slow"]
    assert found[0]["level"] == "critical" and "gemini:gemini-does-not-exist" in found[1]["message"]


def test_no_alerts_below_the_minimum_number_of_replies():
    from datetime import datetime
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with temp_database():
        conn = db.get_connection()
        for _ in range(4):
            add_trace(conn, now, status="failed")
        assert tracing.alerts(conn) == []
        conn.close()


def test_alerts_flag_unhappy_customers_and_low_scores():
    with temp_database(), offline():
        replies = [support_agent.chat(None, "How long does shipping take?") for _ in range(5)]
        for i, r in enumerate(replies):
            support_agent.customer_feedback(r["conversation_id"], r["message_id"], 1 if i == 0 else -1)
            support_agent.review_message(r["message_id"], score=2)
        found = tracing.alerts()
        m = tracing.metrics(days=7)
    assert [a["code"] for a in found] == ["helpful", "score"]
    assert [a["code"] for a in m["alerts"]] == ["helpful", "score"]


# ---- Prompt versions: v4, the setting that picks a version, and the version in each trace ----

def test_v4_adds_the_demo_rules_and_keeps_the_rest_of_v3():
    v3 = support_agent.build_system_prompt(support_agent.DEFAULT_SETTINGS, [], [], "support-v3")
    v4 = support_agent.build_system_prompt(support_agent.DEFAULT_SETTINGS, [], [], "support-v4")
    assert "don't repeat your earlier answer" in v4 and "Don't go in circles" in v4
    assert "use the language of the customer's earlier messages; if that is still unclear, use English" in v4
    assert "don't repeat your earlier answer" not in v3 and "Don't go in circles" not in v3
    kept = [line for line in v3.splitlines() if not line.startswith("- Keep answers short")]
    assert all(line in v4.splitlines() for line in kept)


def test_the_setting_picks_the_version_and_an_unknown_one_falls_back(monkeypatch):
    assert support_agent.prompt_version() == support_agent.PROMPT_VERSION == "support-v6"
    monkeypatch.setenv("SUPPORT_PROMPT_VERSION", "support-v4")
    assert support_agent.prompt_version() == "support-v4"
    assert "Don't go in circles" in support_agent.build_system_prompt(support_agent.DEFAULT_SETTINGS, [], [])
    monkeypatch.setenv("SUPPORT_PROMPT_VERSION", "support-v99")
    assert support_agent.prompt_version() == "support-v6"


def test_each_reply_records_the_prompt_version_it_used(monkeypatch):
    monkeypatch.setenv("SUPPORT_PROMPT_VERSION", "support-v4")
    with temp_database():
        fake = FakeClaude(response("end_turn", text("We ship within one business day.")))
        with claude(fake):
            support_agent.chat(None, "How fast do you ship?")
        traces = saved_traces()
    assert traces[-1]["prompt_version"] == "support-v4"
    assert "Don't go in circles" in fake.calls[0]["system"]


# ---- Prompt v5: hand off in the same reply, say what the policy is, the email is optional ----

def test_v5_states_the_policy_in_handoffs_and_doesnt_wait_for_an_email():
    v4 = support_agent.build_system_prompt(support_agent.DEFAULT_SETTINGS, [], [], "support-v4")
    v5 = support_agent.build_system_prompt(support_agent.DEFAULT_SETTINGS, [], [], "support-v5")
    assert "without waiting for an email address" in v5 and "what the store's policy says happens next" in v5
    assert "reply right here in this chat" in v5
    kept = [line for line in v4.splitlines() if not line.startswith("- Order problems need a person")]
    assert all(line in v5.splitlines() for line in kept)


def test_only_v5_stops_the_handoff_tool_from_asking_for_an_email():
    assert support_agent.model_tools("support-v3") == support_agent.TOOLS == support_agent.model_tools("support-v4")
    v5 = {tool["name"]: tool for tool in support_agent.model_tools("support-v5")}
    assert "ask for their email" not in v5["request_human"]["description"]
    assert "reply in this chat" in v5["request_human"]["description"]
    others = lambda tools: [tool for tool in tools if tool["name"] != "request_human"]
    assert others(support_agent.model_tools("support-v5")) == others(support_agent.TOOLS)


def test_a_v5_reply_sends_the_v5_tools_to_the_model(monkeypatch):
    monkeypatch.setenv("SUPPORT_PROMPT_VERSION", "support-v5")
    with temp_database():
        fake = FakeClaude(response("end_turn", text("We ship within one business day.")))
        with claude(fake):
            support_agent.chat(None, "How fast do you ship?")
    handoff = next(tool for tool in fake.calls[0]["tools"] if tool["name"] == "request_human")
    assert "don't wait for an email address" in handoff["description"]


# ---- Prompt v6: help first, offer a person, hand off only when the customer asks or agrees ----

def test_v6_helps_first_and_hands_off_only_when_the_customer_agrees(monkeypatch):
    monkeypatch.setenv("SUPPORT_PROMPT_VERSION", "support-v6")
    with temp_database(), slack_recorder() as slack:
        fake = FakeClaude(
            response("end_turn", text("Sorry it arrived broken. Faulty items can be returned on eBay under the Money "
                                      "Back Guarantee, and we pay return shipping. Would you like a person on our "
                                      "team to take it from here?")),
            response("tool_use", tool_use("t1", "request_human", {"summary": "Broken carburetor, wants a refund."})),
            response("end_turn", text("Done! A person on our team will reply right here.")))
        with claude(fake):
            first = support_agent.chat(None, "The carburetor I received is broken and I want a refund.")
            assert not first["needs_human"] and first["notice"] is None and slack == []   # no automatic handoff
            agreed = support_agent.chat(first["conversation_id"], "Yes please.")
    assert agreed["needs_human"] and agreed["notice"] == support_agent.HUMAN_NOTICE and len(slack) == 1
    assert "help them yourself first" in fake.calls[0]["system"]
    handoff_tool = next(t for t in fake.calls[0]["tools"] if t["name"] == "request_human")
    assert "only when the customer asks for a person" in handoff_tool["description"]
    assert "Don't ask for an email address" in fake.calls[2]["messages"][-1]["content"][0]["content"]   # the tool's note


def test_before_v6_the_safety_net_still_hands_order_problems_over(monkeypatch):
    monkeypatch.setenv("SUPPORT_PROMPT_VERSION", "support-v5")
    with temp_database(), slack_recorder() as slack:
        fake = FakeClaude(response("end_turn", text("So sorry! Send photos within 7 days and we'll sort it out.")))
        with claude(fake):
            result = support_agent.chat(None, "The carburetor I received is broken and I want a refund.")
    assert result["needs_human"] and len(slack) == 1


# ---- Polishing a corrected answer: the wording changes, the facts don't ----

def _ai_reply_id():
    with claude(FakeClaude(response("end_turn", text("Send photos and we will refund.")))):
        return support_agent.chat(None, "The carburetor arrived broken.")["message_id"]


def test_polish_fixes_the_wording_and_flags_any_fact_the_edit_changed():
    draft = "please send us photos of the item and box , once its delived within 7 days. and we'll refund"
    with temp_database():
        message_id = _ai_reply_id()
        good = FakeClaude(response("end_turn", text('"Please send us photos of the item and the box within 7 days '
                                                    'of delivery, and we\'ll refund you."')))
        with claude(good):
            kept = support_agent.polish_reply(message_id, draft)
        bad = FakeClaude(response("end_turn", text("Please send us photos of the item and the box, and we'll "
                                                   "refund you within 2 business days.")))
        with claude(bad):
            changed = support_agent.polish_reply(message_id, draft)
        kinds = [t["kind"] for t in saved_traces()]
    assert kept["polished"].startswith("Please send us photos") and kept["changed"]      # the quotes are taken off
    assert kept["removed"] == [] and kept["added"] == []
    assert changed["removed"] == ["7 days"] and changed["added"] == ["2 business days"]
    assert "Keep every fact exactly as written" in good.calls[0]["system"]
    assert "The customer wrote: The carburetor arrived broken." in good.calls[0]["messages"][-1]["content"]
    assert kinds.count("chat") == 1 and kinds.count("polish") == 2      # traced, but not as chat replies


def test_only_the_team_can_polish_and_an_empty_answer_is_refused():
    import app as app_module
    from tests.test_store_import import admin_client
    with temp_database():
        url = f"/api/support/messages/{_ai_reply_id()}/polish"
        anonymous = app_module.app.test_client().post(url, json={"text": "hi ther"})
        with claude(FakeClaude(response("end_turn", text("Hi there!")))):
            ok = admin_client().post(url, json={"text": "hi ther"})
        empty = admin_client().post(url, json={"text": "  "})
    assert anonymous.status_code == 401
    assert ok.status_code == 200 and ok.get_json()["polished"] == "Hi there!"
    assert empty.status_code == 400 and "Write the corrected answer first" in empty.get_json()["error"]


# ---------------------------------------------------------------------------
# A used-up quota: described by which limit and when it resets; a daily limit isn't retried
# ---------------------------------------------------------------------------

class QuotaError(Exception):
    """Like google-genai's ClientError for a 429: the useful part comes after a long general message."""
    def __init__(self, per):
        detail = ("limit: 500, model: gemini-3.5-flash-lite, description: Generate content requests per day limit "
                  "exceeded on Free Tier.\nPlease retry in 4h50m34.184025051s.', 'details': [{'quotaId': "
                  "'GenerateRequestsPerDayPerProjectPerModel-FreeTier'}]" if per == "day" else
                  "limit: 15, model: gemini-3.5-flash-lite, description: Generate content requests per minute "
                  "limit exceeded.\nPlease retry in 17.3s.'")
        super().__init__("429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': 'You exceeded your current "
                         "quota, please check your plan and billing details. For more information on this error, "
                         "head to: https://aistudio.google.com/docs/rate-limits. To monitor your current usage, head "
                         "to: https://ai.dev/rate-limit. \n* Quota exceeded for metric: generativelanguage."
                         "googleapis.com/generate_content_free_tier_requests, " + detail + "}}")
        self.status_code = 429


def test_a_used_up_quota_is_described_by_its_limit_and_when_it_resets():
    assert support_agent._describe(QuotaError("day")) == ("QuotaError: 429 RESOURCE_EXHAUSTED: the daily request "
                                                          "limit (500) for gemini-3.5-flash-lite is used up; resets in 4h50m")
    assert support_agent._describe(QuotaError("minute")).endswith("per-minute request limit (15) for "
                                                                  "gemini-3.5-flash-lite is used up; resets in 17s")
    assert support_agent._describe(ValueError("x" * 400)) == "ValueError: " + "x" * 300     # others as before


def test_a_daily_limit_moves_on_at_once_but_a_per_minute_limit_gets_one_retry():
    daily, minute = Flaky(QuotaError("day")), Flaky(QuotaError("minute"), QuotaError("minute"))
    with temp_database():
        with claude(daily):
            first = support_agent.chat(None, "Do you have brake cables?")
        with claude(minute):
            support_agent.chat(None, "Do you have brake cables?")
        traces = saved_traces()
    assert first["reply"] == support_agent.TROUBLE_REPLY
    assert daily.calls == 1 and minute.calls == 2
    assert "daily request limit (500)" in traces[0]["error"] and "resets in 4h50m" in traces[0]["error"]
