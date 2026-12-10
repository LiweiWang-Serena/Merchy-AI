"""
AI customer support for the shop, using the Claude API or the Gemini API.

"Training" the assistant needs no model training. The admin controls:
  1. Settings: the assistant's name, greeting and tone notes.
  2. Knowledge: policies and answers written by the store (shipping,
     returns, fitment help...). The assistant answers from these.
  3. Corrections: on the Support page the admin reviews real
     conversations and writes a better answer where one fell short.
     Corrections are shown to the assistant as examples of the answers
     the store wants.
Facts come from the store's own data through tools: the assistant looks
up products, stock and order status instead of guessing them.

The assistant always presents itself as an AI assistant and never
claims to be a person (California's B.O.T. Act requires this when a bot
helps sell goods, and Anthropic's usage policies require consumer
chatbots to disclose that they're AI). It can hand a conversation to a
person on the team at any time.

When a conversation is handed to a person (the customer asks, or the
assistant can't help), the team is notified (notifications.py), a person
replies from the Support page straight into the customer's chat, and the
assistant stays quiet until the person marks the conversation resolved.

Which AI answers: ANTHROPIC_API_KEY uses Claude, GEMINI_API_KEY uses
Gemini (SUPPORT_PROVIDER picks one if both are set). Everything else
(articles, corrections, tools, handoff, notifications) is shared; only
the small adapter that talks to the API differs. With neither key, the
widget still works in a basic offline mode that answers from the
knowledge articles by keyword.

Every reply is traced (tracing.py): which model answered, how long it
took, the tokens and tools it used and any error, shown on the Support
page. When the main model fails, backups take over in order: one retry
for a temporary error, then SUPPORT_FALLBACK_MODEL, the other provider
when its key is set, DeepSeek (DEEPSEEK_API_KEY) and a local model
server (LOCAL_LLM_BASE_URL), and finally the best-matching store article.
"""

import json
import logging
import os
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime

import db
import notifications
from escalation import reports_problem
import guard
import memory
import retrieval
import storefront
import tracing
from db import get_connection

DEFAULT_MODEL = "claude-haiku-4-5-20251001"   # fast and low cost; claude-sonnet-5-5 for higher quality
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"     # stable; newer Flash models (e.g. gemini-3.8-flash) are short-term releases
MAX_MESSAGE_CHARS = 1000
MAX_MESSAGES_PER_CONVERSATION = 40
MAX_MESSAGES_PER_MINUTE = 12                  # per visitor IP, protects the API bill
MAX_TOOL_ROUNDS = 5
HISTORY_MESSAGES = 20
NOTIFY_AGAIN_MINUTES = 10                     # while waiting, remind the team at most this often
# Added to the instructions while the conversation waits for a person who hasn't replied yet.
WAITING_NOTE = ("\n\nThis conversation has already been passed to a person on the team, who will reply here. "
                "Until they do, keep helping with what you can. Don't hand it off again or ask for an email "
                "address, and don't promise refunds or replacements: the team decides those.")
HUMAN_NOTICE = ("A person from our team will reply here. You can keep typing; "
                "they'll see everything you write.")
FMT = "%Y-%m-%d %H:%M:%S"
PROMPT_VERSION = "support-v6"                 # the instructions the site uses; see PROMPT_RULES below
RETRY_DELAY_SECONDS = 0.5                     # one retry after a temporary error (rate limit, 5xx, timeout)
TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}
BREAKER_THRESHOLD = 3                         # failures in a row before a model is skipped...
BREAKER_SECONDS = 120                         # ...for this long
SIDE_EFFECT_TOOLS = {"request_human"}         # run at most once per reply, even when a backup takes over
DIDNT_CATCH = "Sorry, I didn't catch that. Could you say it another way?"
FALLBACK_ARTICLE_INTRO = "I'm having trouble with my AI service right now, but here's what our help article says:\n\n"
logger = logging.getLogger("merchy.support")

DEFAULT_SETTINGS = {
    "assistant_name": "Parts Assistant",
    "store_name": "Merchy-AI Demo Store",
    "greeting": "Hi! I'm the store's AI assistant. Ask me about parts, fitment, stock or an order, "
                "and I can pass you to a person on our team anytime.",
    "tone": "Warm, friendly and practical, like a helpful person at a parts counter. Short, clear "
            "sentences. Use the customer's first name if they give it. Never pushy.",
    "staff_name": "Our team",
}

SAMPLE_KNOWLEDGE = [
    ("Shipping", "Orders placed by 1 p.m. Pacific on a business day usually ship the same day from "
     "California. Delivery in the US usually takes 2 to 5 business days, and a tracking number is "
     "emailed when the order ships."),
    ("Returns", "Unused parts in their original packaging can be returned within 30 days of delivery "
     "for a refund. Installed parts can't be returned unless they're defective. Customers start a "
     "return by emailing their order number."),
    ("Checking fitment", "Each listing names the machines and engines the part fits. Customers should "
     "compare the model number and engine size on their machine (usually on a sticker, or stamped on "
     "the frame or engine) with the listing. If unsure, they can send their make, model, year and "
     "engine size, and the team confirms before they order."),
    ("Contact and hours", "The team answers email at support@example.com, Monday to Friday, 9 a.m. "
     "to 5 p.m. Pacific, usually within one business day."),
]

TOOLS = [
    {
        "name": "search_products",
        "description": "Search the store's catalog by part name, machine or engine model, or SKU. "
                       "Returns up to 6 matches with price, stock and the product page link.",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "Words to search for, e.g. 'carburetor kodiak 450'"}},
            "required": ["query"],
        },
    },
    {
        "name": "get_product",
        "description": "Full details for one product by its SKU: price, stock, description and link.",
        "input_schema": {
            "type": "object",
            "properties": {"sku": {"type": "string"}},
            "required": ["sku"],
        },
    },
    {
        "name": "check_order",
        "description": "Look up an order's status. Needs the order number AND the email used at "
                       "checkout; details are returned only when both match.",
        "input_schema": {
            "type": "object",
            "properties": {"order_number": {"type": "integer"}, "email": {"type": "string"}},
            "required": ["order_number", "email"],
        },
    },
    {
        "name": "request_human",
        "description": "Hand the conversation to a person on the team. Use it when the customer asks "
                       "for a person, when the store articles don't cover their question, or when they "
                       "report a problem with an order that needs staff action: a refund, return, "
                       "replacement, or a wrong, damaged, missing or late item. Include a one-line "
                       "summary of what they need, and ask for their email so the team can reply.",
        "input_schema": {
            "type": "object",
            "properties": {
                "email": {"type": "string"},
                "summary": {"type": "string", "description": "One or two sentences on what the customer needs."},
            },
            "required": ["summary"],
        },
    },
]

# Tool descriptions are instructions too, so they change with the prompt version. v3 and v4 tell the model
# to ask for an email before the handoff; the week 6 evaluation showed that this crowds the policy out of
# the reply and delays the handoff itself, while the person replies in this chat anyway.
_HANDOFF_V5 = ("Hand the conversation to a person on the team, who will reply in this chat. Use it when the "
               "customer asks for a person, when the store articles don't cover their question, or when they "
               "report a problem with an order that needs staff action: a refund, return, replacement, or a "
               "wrong, damaged, missing or late item. Call it in the same reply, with a one-line summary of "
               "what they need; don't wait for an email address first. Pass the email only if the customer "
               "has given one.")
# v6: the customer decides whether a person takes over.
_HANDOFF_V6 = ("Pass the chat to a person on the team, who will reply in this chat. Use it only when the "
               "customer asks for a person, or says yes after you offered one. Include a one-line summary of "
               "what they need. Don't ask for an email address; pass it only if the customer has given one.")
TOOL_OVERRIDES = {"support-v5": {"request_human": _HANDOFF_V5}, "support-v6": {"request_human": _HANDOFF_V6}}


def model_tools(version=None):
    """The tools as the model sees them, for the prompt version in use."""
    overrides = TOOL_OVERRIDES.get(version or prompt_version(), {})
    if not overrides:
        return TOOLS
    return [{**tool, "description": overrides[tool["name"]]} if tool["name"] in overrides else tool for tool in TOOLS]

_recent_by_ip = defaultdict(deque)


class TooMany(Exception):
    """A visitor or conversation hit a limit."""


# ---------------------------------------------------------------------------
# Which AI answers (replaceable in tests)
# ---------------------------------------------------------------------------

def provider():
    """claude, gemini, or None (offline)."""
    chosen = os.environ.get("SUPPORT_PROVIDER", "").strip().lower()
    has_claude = bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())
    has_gemini = bool(os.environ.get("GEMINI_API_KEY", "").strip())
    if chosen == "claude":
        return "claude" if has_claude else None
    if chosen == "gemini":
        return "gemini" if has_gemini else None
    if has_claude:
        return "claude"
    if has_gemini:
        return "gemini"
    return None


def default_client():
    which = provider()
    if which == "claude":
        import anthropic
        return anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"].strip())
    if which == "gemini":
        return GeminiAdapter.from_key(os.environ["GEMINI_API_KEY"].strip(), model())
    return None


CLIENT_FACTORY = default_client


def model():
    default = DEFAULT_GEMINI_MODEL if provider() == "gemini" else DEFAULT_MODEL
    return os.environ.get("SUPPORT_MODEL", "").strip() or default


def ai_ready():
    return provider() is not None or CLIENT_FACTORY is not default_client


class GeminiAdapter:
    """Talks to the Gemini API with the same instructions and tools as Claude.
    Gemini calls the assistant's side "model" (Claude says "assistant"),
    and tool results go back as function-response parts."""

    def __init__(self, client, types, model_name):
        self.client, self.types, self.model = client, types, model_name

    @classmethod
    def from_key(cls, api_key, model_name):
        from google import genai
        from google.genai import types
        return cls(genai.Client(api_key=api_key), types, model_name)

    def respond(self, system, history, message, conversation_id):
        t = self.types
        turns = _merge_turns(history + [{"role": "user", "content": message}])
        contents = [t.Content(role="user" if turn["role"] == "user" else "model",
                              parts=[t.Part.from_text(text=turn["content"])]) for turn in turns]
        config = t.GenerateContentConfig(
            system_instruction=system,
            tools=[t.Tool(function_declarations=[
                {"name": tool["name"], "description": tool["description"], "parameters": tool["input_schema"]}
                for tool in model_tools()])],
            automatic_function_calling=t.AutomaticFunctionCallingConfig(disable=True))
        for _ in range(MAX_TOOL_ROUNDS):
            response = self.client.models.generate_content(model=self.model, contents=contents, config=config)
            meta = getattr(response, "usage_metadata", None)
            tracing.add_usage(getattr(meta, "prompt_token_count", None), getattr(meta, "candidates_token_count", None))
            calls = response.function_calls or []
            if not calls:
                break
            contents.append(response.candidates[0].content)
            contents.append(t.Content(role="user", parts=[
                self._result(call.name, run_tool(call.name, dict(call.args or {}), conversation_id), getattr(call, "id", None))
                for call in calls]))
        return (response.text or "").strip()

    def _result(self, name, output, call_id):
        try:
            return self.types.Part.from_function_response(name=name, response={"result": output}, id=call_id)
        except TypeError:   # older versions of the library don't take an id
            return self.types.Part.from_function_response(name=name, response={"result": output})


def _merge_turns(turns):
    """Joins back-to-back messages from the same side (a customer may write
    several times while waiting for a person) into one turn."""
    merged = []
    for turn in turns:
        if merged and merged[-1]["role"] == turn["role"]:
            merged[-1] = {"role": turn["role"], "content": merged[-1]["content"] + "\n\n" + turn["content"]}
        else:
            merged.append(dict(turn))
    return merged


class ProviderError(Exception):
    """An AI service answered with an HTTP error."""

    def __init__(self, status_code, detail):
        super().__init__(f"HTTP {status_code}: {detail}")
        self.status_code = status_code


class OpenAICompatAdapter:
    """Any service with an OpenAI-style /chat/completions API: DeepSeek, or a local model server such
    as llama.cpp. Same instructions and tools as Claude and Gemini: the tools are declared as
    "functions" and their results go back as "tool" messages."""

    def __init__(self, base_url, api_key, model_name, timeout=60, post=None):
        self.base_url, self.api_key, self.model = base_url.rstrip("/"), api_key, model_name
        self.timeout, self._post = timeout, post     # post is replaceable in tests

    def respond(self, system, history, message, conversation_id):
        post = self._post
        if post is None:
            import requests
            post = requests.post
        messages = [{"role": "system", "content": system}] + [
            {"role": "user" if turn["role"] == "user" else "assistant", "content": turn["content"]}
            for turn in _merge_turns(history + [{"role": "user", "content": message}])]
        tools = [{"type": "function", "function": {"name": tool["name"], "description": tool["description"],
                                                    "parameters": tool["input_schema"]}} for tool in model_tools()]
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        for _ in range(MAX_TOOL_ROUNDS):
            res = post(f"{self.base_url}/chat/completions", headers=headers, timeout=self.timeout,
                       json={"model": self.model, "messages": list(messages), "tools": tools, "max_tokens": 700})
            if res.status_code >= 400:
                raise ProviderError(res.status_code, (res.text or "")[:300])
            data = res.json()
            usage = data.get("usage") or {}
            tracing.add_usage(usage.get("prompt_tokens"), usage.get("completion_tokens"))
            reply = data["choices"][0]["message"]
            calls = reply.get("tool_calls") or []
            if not calls:
                return (reply.get("content") or "").strip()
            messages.append({"role": "assistant", "content": reply.get("content") or "", "tool_calls": calls})
            for call in calls:
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                except ValueError:
                    args = {}
                output = run_tool(call["function"]["name"], args if isinstance(args, dict) else {}, conversation_id)
                messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": json.dumps(output)})
        return ""


# ---------------------------------------------------------------------------
# Backups: who answers when the main AI fails
# ---------------------------------------------------------------------------

def default_fallbacks():
    """Backup models, tried in order when the main one fails: another model from the same provider
    (SUPPORT_FALLBACK_MODEL), the other provider if its key is set, DeepSeek (DEEPSEEK_API_KEY) and a
    local OpenAI-compatible model server (LOCAL_LLM_BASE_URL). Each entry is (label, make_client,
    model); a client is only built when it's needed."""
    backups = []
    primary = provider()
    keys = {"claude": os.environ.get("ANTHROPIC_API_KEY", "").strip(),
            "gemini": os.environ.get("GEMINI_API_KEY", "").strip()}
    backup_model = os.environ.get("SUPPORT_FALLBACK_MODEL", "").strip()
    if primary and backup_model and backup_model != model():
        backups.append(_provider_backup(primary, backup_model, keys[primary]))
    other = {"claude": "gemini", "gemini": "claude"}.get(primary)
    if other and keys[other]:
        backups.append(_provider_backup(other, DEFAULT_GEMINI_MODEL if other == "gemini" else DEFAULT_MODEL,
                                        keys[other]))
    deepseek_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if deepseek_key:
        name = os.environ.get("DEEPSEEK_MODEL", "").strip() or "deepseek-chat"
        base = os.environ.get("DEEPSEEK_BASE_URL", "").strip() or "https://api.deepseek.com"
        backups.append((f"deepseek:{name}",
                        lambda base=base, key=deepseek_key, name=name: OpenAICompatAdapter(base, key, name), name))
    local_url = os.environ.get("LOCAL_LLM_BASE_URL", "").strip()
    if local_url:
        name = os.environ.get("LOCAL_LLM_MODEL", "").strip() or "local"
        key = os.environ.get("LOCAL_LLM_API_KEY", "").strip()
        backups.append((f"local:{name}",      # a model server on a CPU is slow: a longer timeout
                        lambda base=local_url, key=key, name=name: OpenAICompatAdapter(base, key, name, timeout=180),
                        name))
    return backups


def _provider_backup(which, model_name, key):
    if which == "gemini":
        return f"gemini:{model_name}", lambda: GeminiAdapter.from_key(key, model_name), model_name

    def make_claude():
        import anthropic
        return anthropic.Anthropic(api_key=key)
    return f"claude:{model_name}", make_claude, model_name


FALLBACK_FACTORY = default_fallbacks      # replaceable in tests
_breakers = {}                            # per model label: failures in a row, and until when it's skipped


def reset_breakers():
    _breakers.clear()


def _breaker_open(label):
    state = _breakers.get(label)
    return bool(state and state["open_until"] > time.monotonic())


def _breaker_failed(label):
    state = _breakers.setdefault(label, {"failures": 0, "open_until": 0.0})
    state["failures"] += 1
    if state["failures"] >= BREAKER_THRESHOLD:
        state["failures"], state["open_until"] = 0, time.monotonic() + BREAKER_SECONDS
        logger.warning("Support AI %s failed %d times in a row: skipping it for %d seconds",
                       label, BREAKER_THRESHOLD, BREAKER_SECONDS)


def _breaker_ok(label):
    _breakers.pop(label, None)


def _status_code(exc):
    for name in ("status_code", "code", "status"):
        value = getattr(exc, name, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    value = getattr(getattr(exc, "response", None), "status_code", None)
    return value if isinstance(value, int) else None


_PER_DAY = re.compile(r"PerDay|per day", re.I)
_PER_MINUTE = re.compile(r"PerMinute|per minute", re.I)
_QUOTA_LIMIT = re.compile(r"limit: (\d+), model: ([\w.\-]+)")
_RETRY_IN = re.compile(r"retry in (?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?", re.I)


def daily_limit(exc_or_text):
    """A daily request limit (the free tier's, say): it resets in hours, so retrying the same model is pointless."""
    text = str(exc_or_text or "")
    return ("RESOURCE_EXHAUSTED" in text and bool(_PER_DAY.search(text))) or "daily request limit" in text


def _wait_text(match):
    hours, minutes, seconds = int(match.group(1) or 0), int(match.group(2) or 0), float(match.group(3) or 0)
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m" if minutes else f"{max(1, round(seconds))}s"


def _transient(exc):
    """Worth one retry: rate limits, server errors and timeouts. A retired model (404) or a bad key
    (401, 403) fails the same way every time, so those move straight on to the next model, and so does
    a used-up daily limit."""
    if daily_limit(exc):
        return False
    status = _status_code(exc)
    if status is not None:
        return status in TRANSIENT_STATUS
    name = type(exc).__name__.lower()
    return "timeout" in name or "connection" in name


def _describe(exc):
    """What went wrong, short enough for a trace. For a used-up quota, which limit and when it resets: the
    provider's message only says so after several hundred characters of general advice."""
    text = str(exc)
    if "RESOURCE_EXHAUSTED" in text:
        period = "daily " if _PER_DAY.search(text) else "per-minute " if _PER_MINUTE.search(text) else ""
        limit, wait = _QUOTA_LIMIT.search(text), _RETRY_IN.search(text)
        summary = (f"429 RESOURCE_EXHAUSTED: the {period}request limit"
                   + (f" ({limit.group(1)}) for {limit.group(2)}" if limit else "") + " is used up")
        if wait and any(wait.groups()):
            summary += f"; resets in {_wait_text(wait)}"
        return f"{type(exc).__name__}: {summary}"
    return f"{type(exc).__name__}: {text[:300]}"


def _ms(started):
    return int((time.monotonic() - started) * 1000)


def _call_model(client, model_name, system, history, message, conversation_id):
    if hasattr(client, "respond"):       # an adapter: Gemini or an OpenAI-compatible service
        return client.respond(system, history, message, conversation_id)
    return _claude_call(client, model_name, conversation_id, history, message, system)


def _answer(client, system, history, message, conversation_id, knowledge=None, article_fallback=True):
    """The reply from the first model that works: the main one, then the backups. Every attempt is
    logged and traced. If they all fail: the best-matching store article, or TROUBLE_REPLY."""
    trace = tracing.current()
    main_model = getattr(client, "model", None) if hasattr(client, "respond") else model()
    main_label = f"{provider() or 'custom'}:{main_model}"
    if trace:
        trace.provider, trace.model = main_label.split(":", 1)[0], main_model
    candidates = [(main_label, lambda: client, main_model)] + list(FALLBACK_FACTORY())
    for index, (label, make, model_name) in enumerate(candidates):
        if _breaker_open(label):
            if trace:
                trace.attempt(label, False, 0, "skipped: it failed several times in a row, resting for a while")
            continue
        for attempt in (1, 2):
            started = time.monotonic()
            try:
                reply = _call_model(make(), model_name, system, history, message, conversation_id)
            except Exception as exc:
                retry = attempt == 1 and _transient(exc)
                if retry:
                    logger.warning("Support AI call failed (%s), retrying: %s", label, _describe(exc))
                else:
                    logger.error("Support AI call failed (%s): %s", label, _describe(exc), exc_info=True)
                if trace:
                    trace.attempt(label, False, _ms(started), _describe(exc), retry=attempt > 1)
                if retry:
                    time.sleep(RETRY_DELAY_SECONDS)
                    continue
                _breaker_failed(label)
                break
            _breaker_ok(label)
            if trace:
                trace.attempt(label, True, _ms(started), retry=attempt > 1)
                trace.served_by, trace.provider, trace.model = label, label.split(":", 1)[0], model_name
                trace.status = "ok" if index == 0 else "fallback"
            return reply or DIDNT_CATCH
    if trace:
        trace.status = "failed"
    best = best_article(message, knowledge or []) if article_fallback else None
    return FALLBACK_ARTICLE_INTRO + best["content"] if best else TROUBLE_REPLY


# ---------------------------------------------------------------------------
# Settings, knowledge and corrections (what the admin "trains" with)
# ---------------------------------------------------------------------------

def get_settings(conn=None):
    own = conn is None
    conn = conn or get_connection()
    try:
        row = conn.execute("SELECT value FROM app_meta WHERE key = 'support_settings'").fetchone()
    finally:
        if own:
            conn.close()
    saved = json.loads(row[0]) if row else {}
    return {**DEFAULT_SETTINGS, **{k: v for k, v in saved.items() if k in DEFAULT_SETTINGS}}


def save_settings(values):
    settings = get_settings()
    for key in DEFAULT_SETTINGS:
        if key in values:
            text = str(values[key] or "").strip()
            if not text:
                raise ValueError(f"{key.replace('_', ' ').capitalize()} can't be empty.")
            settings[key] = text[:1500]
    conn = get_connection()
    try:
        db.upsert_meta(conn, "support_settings", json.dumps(settings))
        conn.commit()
    finally:
        conn.close()
    return settings


def ensure_sample_knowledge(conn):
    """Adds example articles the first time, clearly flagged for editing."""
    if conn.execute("SELECT 1 FROM app_meta WHERE key = 'support_seeded'").fetchone():
        return
    now = _now()
    conn.executemany("INSERT INTO support_knowledge (title, content, is_sample, updated_at) VALUES (?, ?, 1, ?)",
                     [(t, c, now) for t, c in SAMPLE_KNOWLEDGE])
    db.upsert_meta(conn, "support_seeded", now)
    conn.commit()


def list_knowledge(conn=None):
    own = conn is None
    conn = conn or get_connection()
    try:
        ensure_sample_knowledge(conn)
        return [dict(r) for r in conn.execute("SELECT * FROM support_knowledge ORDER BY id")]
    finally:
        if own:
            conn.close()


def save_knowledge(title, content, entry_id=None):
    title, content = (title or "").strip(), (content or "").strip()
    if not title or not content:
        raise ValueError("An article needs a title and some text.")
    if len(content) > 4000:
        raise ValueError("Keep an article under 4,000 characters; split longer topics into several.")
    conn = get_connection()
    try:
        if entry_id:
            changed = conn.execute("UPDATE support_knowledge SET title = ?, content = ?, is_sample = 0, "
                                   "updated_at = ? WHERE id = ?", (title, content, _now(), entry_id)).rowcount
            if not changed:
                raise ValueError("That article doesn't exist any more.")
        else:
            conn.execute("INSERT INTO support_knowledge (title, content, is_sample, updated_at) VALUES (?, ?, 0, ?)",
                         (title, content, _now()))
        conn.commit()
    finally:
        conn.close()
    return list_knowledge()


def delete_knowledge(entry_id):
    conn = get_connection()
    try:
        conn.execute("DELETE FROM support_knowledge WHERE id = ?", (entry_id,))
        conn.commit()
    finally:
        conn.close()
    return list_knowledge()


def corrections(conn, limit=8):
    """The admin's improved answers, paired with the question they answer."""
    rows = conn.execute(
        """SELECT m.id, m.conversation_id, m.correction FROM support_messages m
           WHERE m.correction IS NOT NULL AND m.staff_name IS NULL ORDER BY m.id DESC LIMIT ?""", (limit,)).fetchall()
    pairs = []
    for r in rows:
        question = conn.execute(
            """SELECT content FROM support_messages WHERE conversation_id = ? AND role = 'customer'
               AND id < ? ORDER BY id DESC LIMIT 1""", (r["conversation_id"], r["id"])).fetchone()
        if question:
            pairs.append({"id": r["id"], "question": question[0], "answer": r["correction"]})
    return pairs


# ---------------------------------------------------------------------------
# Instructions, by version. Each reply's trace records the version it used, so the Quality tab and
# the evaluation (eval/eval_agent.py) can compare versions. A new version starts as a copy of the
# last one; SUPPORT_PROMPT_VERSION switches the site to it once the evaluation shows it is better,
# and switching back is the rollback.
# ---------------------------------------------------------------------------

_RULES_V3 = [
    'Be warm and natural, like a helpful person at the parts counter. You are an AI assistant, though: say so if asked, and never claim to be a person.',
    'Get product, price, stock and order facts from the tools. Never guess them. When you mention a product, include its link path exactly as the tool gives it (for example /product?sku=CARB-00123). Never write a full web address with http or a domain.',
    'Finding a part: the listings are written in English, so search in English whatever language the customer uses (for example 刹车片 means brake pads). If a search finds nothing, search again with other names for the part (for example "brake pad", "brake shoe", "disc brake") or with the machine model before deciding anything, and mention close matches if there are any.',
    "Don't tell a customer we don't have a part too quickly. If two searches find nothing, ask one short question that narrows it down (the make, model, year and engine size, or front or rear) and search again with the answer. Only then say you couldn't find it, and offer to have a person on the team check, since not every part is listed online.",
    "Fitment: only say a part fits a machine when its listing says so. Check with get_product and go by its description. If the listing doesn't say, don't guess: ask the customer to compare their model, year and engine size with the listing, or offer to have the team confirm.",
    "Answer policy questions only from the store articles below. If they don't cover it, say you're not sure and offer to pass the question to a person on the team (request_human).",
    'Don\'t promise refunds, discounts, delivery dates or exceptions beyond what the articles say. When you pass on a policy (shipping times, returns), keep its conditions, such as cut-off times, and words like "usually".',
    "Order problems need a person: when the customer says something already went wrong (a wrong, damaged, broken, defective or missing item, a part that doesn't fit, a late or lost package, or they want a refund, return or replacement), explain what the articles say, ask for the order number or photos if useful, and call request_human with a one-line summary in the same reply. Don't only say someone will follow up: call the tool. If they are just asking about a policy, or a what-if, answer it without handing off.",
    "When you link a product, use its title as the link text, and don't put punctuation right after the link.",
    "Orders: you need the order number and the email used at checkout before you can look one up. Never share details of anyone else's order.",
    "Keep answers short: two to four sentences, in the customer's language.",
    'Stay on topics related to the store and its products.',
]

# v4 adds what the week 5 demo brought up: no repeating an answer the customer already said didn't
# help, no going in circles before offering a person, and which language to use for mixed messages.
_RULES_V4 = _RULES_V3[:10] + [
    "If the customer asks the same thing again or says your answer didn't help, don't repeat your earlier "
    "answer. Ask what is still missing, or try a different search or a different explanation.",
    "Don't go in circles: if one clarifying question hasn't resolved it, offer to pass it to a person on "
    "the team instead of asking more questions, and call request_human if they agree.",
    "Keep answers short: two to four sentences. Reply in the customer's language. If a message mixes "
    "languages, use the language of the customer's earlier messages; if that is still unclear, use English.",
] + _RULES_V3[11:]

# v5 comes from the first evaluation of the live agent: handoff replies left out the policy and often
# asked for an email and waited for it instead of handing off. Its handoff tool no longer asks for one.
_ORDER_PROBLEMS_V5 = (
    "Order problems need a person: when the customer says something already went wrong (a wrong, damaged, "
    "broken, defective or missing item, a part that doesn't fit, a late or lost package, or they want a refund, "
    "return or replacement), call request_human with a one-line summary in this same reply, without waiting "
    "for an email address or anything else first. The reply must still tell them, in one sentence from the "
    "articles, what the store's policy says happens next for that problem (for example how its return and "
    "refund work), and that a person on the team will reply right here in this chat. Ask for the order number, "
    "and photos if the item is damaged; an email address is optional, only if they'd like to hear back outside "
    "this chat. If they are just asking about a policy, or a what-if, answer it without handing off.")
_RULES_V5 = [_ORDER_PROBLEMS_V5 if rule.startswith("Order problems need a person") else rule for rule in _RULES_V4]

# v6: the customer decides. The first evaluation counted "hand every order problem to a person at once"
# as right, so v5 passed nearly every after-sale chat to staff: the opposite of what the assistant is
# for. v6 helps first, offers a person, and hands off when the customer asks or agrees. The safety net
# and the handoff tool's note follow the same rule (CONSENT_FIRST).
_ORDER_PROBLEMS_V6 = (
    "Order problems: when the customer says something already went wrong (a wrong, damaged, broken, "
    "defective or missing item, a part that doesn't fit, a late or lost package, or they want a refund, "
    "return or replacement), help them yourself first. In one sentence from the articles, tell them what "
    "the store's policy says happens next and what they can do themselves (for example, open a return on "
    "eBay under the Money Back Guarantee), and ask for the order number if it would help. Then ask whether "
    "they'd like a person on the team to take it from here. Call request_human only when they ask for a "
    "person or say yes, and then in that same reply. Don't ask for an email address. If they are just "
    "asking about a policy, or a what-if, answer it without offering a handoff.")
_RULES_V6 = [_ORDER_PROBLEMS_V6 if rule.startswith("Order problems need a person") else rule for rule in _RULES_V5]
CONSENT_FIRST = {"support-v6"}

PROMPT_RULES = {"support-v3": _RULES_V3, "support-v4": _RULES_V4, "support-v5": _RULES_V5, "support-v6": _RULES_V6}
_warned_versions = set()


def prompt_version():
    """The instructions in use: SUPPORT_PROMPT_VERSION when it names a known version, else PROMPT_VERSION.
    Read on every reply, so the setting alone switches versions (and switches back)."""
    chosen = os.environ.get("SUPPORT_PROMPT_VERSION", "").strip()
    if not chosen:
        return PROMPT_VERSION
    if chosen not in PROMPT_RULES:
        if chosen not in _warned_versions:
            _warned_versions.add(chosen)
            logger.warning("Unknown SUPPORT_PROMPT_VERSION %r; using %s", chosen, PROMPT_VERSION)
        return PROMPT_VERSION
    return chosen


def build_system_prompt(settings, knowledge, examples, version=None):
    rules = PROMPT_RULES.get(version or prompt_version(), PROMPT_RULES[PROMPT_VERSION])
    how_to_help = "\n".join(f"- {rule}" for rule in rules)
    articles = "\n\n".join(f"## {k['title']}\n{k['content']}" for k in knowledge) or "(No articles yet.)"
    shown = "\n\n".join(f"Customer: {e['question']}\nAnswer the store wants: {e['answer']}" for e in examples)
    return f"""You are {settings['assistant_name']}, the AI customer support assistant for {settings['store_name']}, an online store selling powersports and small-engine parts (also sold on eBay and Amazon).

How to help:
{how_to_help}

Tone the store asked for: {settings['tone']}

Store articles:
{articles}
""" + (f"\nExamples of answers the store wants (follow their style and substance):\n\n{shown}\n" if shown else "")


# ---------------------------------------------------------------------------
# Tools: live data the assistant can look up
# ---------------------------------------------------------------------------

def run_tool(name, args, conversation_id):
    """Runs one tool for the model, traced. An action such as a handoff runs at most once per reply:
    when a backup model takes over after the main one already acted, it gets the same result back."""
    started, trace = time.monotonic(), tracing.current()
    if trace is not None and name in SIDE_EFFECT_TOOLS and name in trace.side_effects:
        result = trace.side_effects[name]
        tracing.record_tool(name, args, result, _ms(started), reused=True)
        return result
    result = _run_tool(name, args, conversation_id)
    if trace is not None and name in SIDE_EFFECT_TOOLS and not (isinstance(result, dict) and "error" in result):
        trace.side_effects[name] = result
    tracing.record_tool(name, args, result, _ms(started))
    return result


def _run_tool(name, args, conversation_id):
    try:
        if name == "search_products":
            return retrieval.hybrid_products(str(args.get("query", "")), storefront, _product_brief)
        if name == "get_product":
            product = storefront.get_product(str(args.get("sku", "")).strip())
            if not product:
                return {"found": False}
            text = re.sub(r"<[^>]+>", " ", product.get("description_html") or "")
            return {"found": True, **_product_brief(product), "description": " ".join(text.split())[:800]}
        if name == "check_order":
            return _check_order(args.get("order_number"), args.get("email"))
        if name == "request_human" and conversation_id in _drafting:
            return {"error": "A person already has this conversation: write the reply instead of handing off."}
        if name == "request_human":
            return _request_human(conversation_id, args.get("email"), args.get("summary"))
    except Exception:
        logger.error("Support tool %s failed", name, exc_info=True)
        return {"error": "The lookup failed. Apologize briefly and offer to pass this to a person."}
    return {"error": f"Unknown tool {name}"}


def _product_brief(p):
    qty = p["inventory_qty"]
    return {"sku": p["sku"], "title": p["title"], "price": p["price"],
            "stock": "sold out" if qty <= 0 else f"only {qty} left" if qty <= 3 else f"{qty} in stock",
            "link": f"/product?sku={p['sku']}"}


def _check_order(order_number, email):
    nothing = {"found": False, "note": "No order matches that number and email."}
    try:
        order_id = int(order_number)
    except (TypeError, ValueError):
        return nothing
    conn = get_connection()
    try:
        row = conn.execute("SELECT id, customer_email, status, total, items_json, created_at, paid_at "
                           "FROM orders WHERE id = ?", (order_id,)).fetchone()
    finally:
        conn.close()
    # Same answer for "no such order" and "wrong email", so it can't be used to probe for orders.
    if not row or (row["customer_email"] or "").strip().lower() != str(email or "").strip().lower():
        return nothing
    items = json.loads(row["items_json"] or "[]")
    return {"found": True, "order_number": row["id"], "status": row["status"], "total": row["total"],
            "placed": row["created_at"], "paid": row["paid_at"],
            "items": [{"title": i["title"], "quantity": i["quantity"]} for i in items]}


def _request_human(conversation_id, email, summary):
    email, summary = (email or "").strip()[:200] or None, (summary or "").strip()[:500]
    if email:
        # Keep the email only if the customer actually wrote it: the model sometimes fills in a placeholder.
        conn = get_connection()
        try:
            said = " ".join(r[0] for r in conn.execute(
                "SELECT content FROM support_messages WHERE conversation_id = ? AND role = 'customer'",
                (conversation_id,)).fetchall()).lower()
        finally:
            conn.close()
        if email.lower() not in said:
            email = None
    conn = get_connection()
    try:
        conn.execute("UPDATE support_conversations SET needs_human = 1, resolved_at = NULL, notified_at = ?, "
                     "customer_email = COALESCE(?, customer_email), handoff_summary = ? WHERE id = ?",
                     (_now(), email, summary, conversation_id))
        conn.commit()
    finally:
        conn.close()
    memory.remember_case(conversation_id, summary)          # an open case, if the chat window sent a visitor id
    notifications.notify(conversation_id, "A customer asked for a person",
                         [("What they need", summary), ("Email", email or "not given yet")])
    if prompt_version() in CONSENT_FIRST:
        return {"handed_off": True, "note": "The team has been notified, and a person will reply in this chat. "
                "Tell the customer that, and keep helping meanwhile. Don't ask for an email address."}
    return {"handed_off": True,
            "note": "The team has been notified and will reply by email." if email else
                    "The team has been notified. If the customer hasn't given an email, ask for one."}


def _handed_off(conversation_id):
    conn = get_connection()
    try:
        row = conn.execute("SELECT needs_human FROM support_conversations WHERE id = ?",
                           (conversation_id,)).fetchone()
        return bool(row and row[0])
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Chatting
# ---------------------------------------------------------------------------

def check_rate(ip):
    now = time.time()
    recent = _recent_by_ip[ip]
    while recent and now - recent[0] > 60:
        recent.popleft()
    if len(recent) >= MAX_MESSAGES_PER_MINUTE:
        raise TooMany("You're sending messages very quickly. Please wait a moment and try again.")
    recent.append(now)


def chat(conversation_id, message, context_sku=None, visitor_id=None):
    message = (message or "").strip()
    visitor_id = visitor_id if memory.valid(visitor_id) else None      # the chat window's browser, for memory
    if not message:
        raise ValueError("Type a message first.")
    if len(message) > MAX_MESSAGE_CHARS:
        raise ValueError(f"Please keep messages under {MAX_MESSAGE_CHARS} characters.")

    conn = get_connection()
    try:
        known = conversation_id and conn.execute(
            "SELECT 1 FROM support_conversations WHERE id = ?", (conversation_id,)).fetchone()
        if not known:
            conversation_id = "conv_" + secrets.token_hex(10)
            conn.execute("INSERT INTO support_conversations (id, started_at, last_message_at, visitor_id) "
                         "VALUES (?, ?, ?, ?)", (conversation_id, _now(), _now(), visitor_id))
        elif visitor_id:
            conn.execute("UPDATE support_conversations SET visitor_id = ? WHERE id = ? AND visitor_id IS NULL",
                         (visitor_id, conversation_id))
        count = conn.execute("SELECT COUNT(*) FROM support_messages WHERE conversation_id = ? AND role = 'customer'",
                             (conversation_id,)).fetchone()[0]
        if count >= MAX_MESSAGES_PER_CONVERSATION:
            raise TooMany("This conversation has reached its limit. Please start a new one, or email the team.")
        history = [{"role": "user" if r["role"] == "customer" else "assistant",
                    "content": f"[{r['staff_name']}, a person on the team, replied:] {r['content']}"
                               if r["staff_name"] else r["content"]}
                   for r in conn.execute("SELECT role, content, staff_name FROM support_messages "
                                         "WHERE conversation_id = ? ORDER BY id DESC LIMIT ?",
                                         (conversation_id, HISTORY_MESSAGES)).fetchall()][::-1]
        customer_message_id = _save(conn, conversation_id, "customer", message)
        convo = conn.execute("SELECT needs_human, notified_at, customer_email FROM support_conversations "
                             "WHERE id = ?", (conversation_id,)).fetchone()
        waiting = bool(convo["needs_human"])
        last_ours = conn.execute("SELECT staff_name FROM support_messages WHERE conversation_id = ? AND "
                                 "role = 'assistant' ORDER BY id DESC LIMIT 1", (conversation_id,)).fetchone()
        staff_replied = bool(last_ours and last_ours["staff_name"])
        remind = waiting and (not convo["notified_at"] or
                              (datetime.now() - datetime.strptime(convo["notified_at"], FMT)).total_seconds()
                              > NOTIFY_AGAIN_MINUTES * 60)
        if remind:
            conn.execute("UPDATE support_conversations SET notified_at = ? WHERE id = ?", (_now(), conversation_id))
        settings, knowledge, examples = get_settings(conn), list_knowledge(conn), corrections(conn)
        conn.commit()
    finally:
        conn.close()
    # Memory: what this browser's customer told us before (read first, so it's what came from earlier chats),
    # then what this message adds.
    remembered = memory.recall(visitor_id)
    memory.remember_from_message(visitor_id, conversation_id, message)

    if remind:
        notifications.notify(conversation_id, "A customer is waiting for a reply",
                             [("Latest message", message), ("Email", convo["customer_email"])])
    # Handed to a person: until they reply, the assistant keeps helping (WAITING_NOTE tells it the team
    # has the conversation). Once they have replied, or with no AI to help, it stays quiet until they
    # hand the conversation back (resolve).
    client = CLIENT_FACTORY()
    if waiting and (staff_replied or client is None):
        return {"conversation_id": conversation_id, "reply": None, "notice": HUMAN_NOTICE,
                "customer_message_id": customer_message_id, "message_id": None,
                "needs_human": True, "mode": "waiting"}

    with tracing.recording(conversation_id, "chat") as trace:
        if client is None and wants_person(message):
            # Even without the AI, asking for a person hands the conversation over.
            _request_human(conversation_id, None, f"Asked for a person: {message[:200]}")
            reply, mode = OFFLINE_HANDOFF_REPLY, "offline"
        elif client is None:
            reply, mode = offline_answer(message, knowledge), "offline"
        else:
            examples = similar_examples(message, examples)
            listing = _listing_context(context_sku)
            if listing:
                trace.details["listing"] = str(context_sku)[:120]
            version = prompt_version()
            system = build_system_prompt(settings, knowledge, examples, version) + listing
            if waiting:
                system += WAITING_NOTE
            if remembered:
                system += memory.prompt_note(remembered)
                trace.details["memories"] = [f["id"] for f in remembered]
            flags = guard.scan_message(message)               # an attempt to change or reveal the instructions
            if flags:
                system += guard.NOTE
                trace.details["guard_flags"] = flags
            trace.set_prompt(version, system)
            reply, mode = _answer(client, system, history, message, conversation_id, knowledge), "ai"
            reply, fixed = tidy_links(reply)
            if fixed:
                trace.details["fixed_links"] = fixed
            # What they were looking for, for next time: the searches made for them and the page they asked from.
            searches = [t["args"].get("query") for t in trace.tools
                        if t.get("name") == "search_products" and isinstance(t.get("args"), dict)]
            page = storefront.get_product(context_sku) if (visitor_id and context_sku) else None
            memory.remember_needs(visitor_id, conversation_id, searches, page and page.get("title"))
            # A reply that breaks the store's rules never reaches the customer; the team sees it in the trace.
            problems = guard.check_reply(reply, instructions=_rules_text(version),
                                         allowed_texts=[k["content"] for k in knowledge] + [listing]
                                         + [str(v) for v in settings.values()])
            if problems:
                trace.details["guard_blocked"] = problems
                trace.details["blocked_reply"] = tracing.mask(reply)[:400]
                reply = guard.SAFE_REPLY_HANDED if _handed_off(conversation_id) else guard.SAFE_REPLY
        if mode == "offline":
            trace.status, trace.provider = "offline", "offline"

        # Safety net: the model sometimes explains the policy but forgets to hand off. From v6 the
        # customer decides whether a person takes over, so it stays out (CONSENT_FIRST).
        if (mode == "ai" and version not in CONSENT_FIRST and reports_problem(message)
                and not _handed_off(conversation_id)):
            _request_human(conversation_id, None, f"Order problem (automatic handoff): {message[:200]}")

        conn = get_connection()
        try:
            message_id = _save(conn, conversation_id, "assistant", reply)
            needs_human = conn.execute("SELECT needs_human FROM support_conversations WHERE id = ?",
                                       (conversation_id,)).fetchone()[0]
            conn.commit()
        finally:
            conn.close()
        _store_trace(trace, message_id, bool(needs_human))
    return {"conversation_id": conversation_id, "reply": reply, "message_id": message_id,
            "customer_message_id": customer_message_id, "needs_human": bool(needs_human),
            "notice": HUMAN_NOTICE if needs_human else None, "mode": mode}


_FULL_PRODUCT_LINK = re.compile(r"https?://[^\s()\[\]<>\"']+?(/product\?sku=[A-Za-z0-9._-]+)")


def _rules_text(version):
    """The instructions themselves (not the store's articles, which replies may quote): what a reply mustn't copy."""
    rules = PROMPT_RULES.get(version, PROMPT_RULES[PROMPT_VERSION])
    return "\n".join(rules) + WAITING_NOTE + guard.NOTE


def tidy_links(text):
    """Product links as site paths, which is what the chat window turns into links: the model
    sometimes writes a full address (http://localhost:5050/product?sku=X) although it's told not to.
    Returns the text and how many links were changed."""
    return _FULL_PRODUCT_LINK.subn(r"\1", text or "")


TROUBLE_REPLY = ("Sorry, I'm having trouble answering right now. Please try again in a moment, "
                 "or ask me to pass your question to a person on the team.")


def _store_trace(trace, message_id, handoff):
    """Saves a trace in its own transaction, after the reply itself is safely stored."""
    try:
        conn = get_connection()
    except Exception:
        logger.error("Couldn't open the database to save a trace", exc_info=True)
        return
    try:
        tracing.save(conn, trace, message_id, handoff)
        conn.commit()
    except Exception:
        logger.error("Couldn't save a trace", exc_info=True)
    finally:
        conn.close()


def _ask_adapter(client, system, history, message, conversation_id):
    """One adapter call without backups (kept for scripts); chat() uses _answer()."""
    try:
        return client.respond(system, history, message, conversation_id) or DIDNT_CATCH
    except Exception:
        logger.error("Support AI call failed", exc_info=True)
        return TROUBLE_REPLY


def _ask_claude(client, conversation_id, history, message, system):
    """One Claude call without backups (kept for scripts); chat() uses _answer()."""
    try:
        return _claude_call(client, model(), conversation_id, history, message, system) or DIDNT_CATCH
    except Exception:
        logger.error("Support AI call failed", exc_info=True)
        return TROUBLE_REPLY


def _claude_call(client, model_name, conversation_id, history, message, system):
    """Claude with tools; errors are raised so _answer() can try a backup."""
    messages = history + [{"role": "user", "content": message}]
    for _ in range(MAX_TOOL_ROUNDS):
        response = client.messages.create(model=model_name, max_tokens=700, system=system,
                                          tools=model_tools(), messages=messages)
        usage = getattr(response, "usage", None)
        tracing.add_usage(getattr(usage, "input_tokens", None), getattr(usage, "output_tokens", None))
        if response.stop_reason != "tool_use":
            break
        messages.append({"role": "assistant", "content": response.content})
        results = [{"type": "tool_result", "tool_use_id": block.id,
                    "content": json.dumps(run_tool(block.name, block.input, conversation_id))}
                   for block in response.content if block.type == "tool_use"]
        messages.append({"role": "user", "content": results})
    return " ".join(b.text for b in response.content if b.type == "text").strip()


OFFLINE_HANDOFF_REPLY = "I've asked a person on our team to help. They'll reply right here in this chat."
WANTS_PERSON = re.compile(r"\b(person|human|agent|representative|someone real|real people)\b|人工|真人", re.IGNORECASE)


def wants_person(message):
    """Offline mode can't understand requests, but it can spot one for a person."""
    return bool(WANTS_PERSON.search(message))


STOPWORDS = {"the", "a", "an", "is", "are", "do", "does", "you", "your", "i", "my", "me", "to", "of", "for",
             "and", "or", "in", "on", "it", "can", "how", "what", "when", "will", "with", "we", "us", "be"}


def best_article(message, knowledge):
    """The store article sharing the most words with the message, or None without a clear match."""
    words = set(re.findall(r"[a-z0-9]+", message.lower())) - STOPWORDS
    best, score = None, 0
    for entry in knowledge:
        text = set(re.findall(r"[a-z0-9]+", f"{entry['title']} {entry['content']}".lower())) - STOPWORDS
        overlap = len(words & text) + 2 * len(words & set(re.findall(r"[a-z0-9]+", entry["title"].lower())))
        if overlap > score:
            best, score = entry, overlap
    return best if best and score >= 2 else None


def offline_answer(message, knowledge):
    """Without the AI service: the best-matching article, or an offer of a person."""
    best = best_article(message, knowledge)
    if best:
        return best["content"]
    return ("I'm the store's AI assistant, but my AI service isn't connected right now, so I can only answer "
            "from our help articles, and I couldn't find one for that. Would you like a person on our team "
            "to follow up? Just share your email.")


# ---------------------------------------------------------------------------
# Suggested replies for the team (admin)
# ---------------------------------------------------------------------------

_drafting = set()   # conversations being drafted: the handoff tool is off for them

DRAFT_INSTRUCTIONS = """

You are now drafting a reply for a person on the team. They will check and edit it on the Support page before it goes to the customer.
- Write the reply itself, ready to send, in the team's voice ("we"), two to five sentences. No notes to the staff member and no label such as "Draft:".
- Use the store articles and the tools (products, orders) for facts. Don't call request_human: a person already has this conversation.
- Where the articles leave a decision to the team, such as approving a refund or a replacement, say what happens next or what you need from the customer, without promising an outcome the articles don't give.
"""


def _answer_pairs(staff=True, limit=300):
    """Earlier customer questions with the team's answer: staff replies, or the admin's corrections."""
    column, where = ("content", "staff_name IS NOT NULL") if staff else ("correction", "correction IS NOT NULL AND staff_name IS NULL")
    conn = get_connection()
    try:
        rows = conn.execute(f"SELECT id, conversation_id, {column} AS answer FROM support_messages WHERE {where} "
                            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        pairs = []
        for r in rows:
            q = conn.execute("SELECT content FROM support_messages WHERE conversation_id = ? AND role = 'customer' "
                             "AND id < ? ORDER BY id DESC LIMIT 1", (r["conversation_id"], r["id"])).fetchone()
            if q:
                pairs.append({"id": r["id"], "question": q[0], "answer": r["answer"]})
        return pairs
    finally:
        conn.close()


def similar_examples(message, fallback):
    """The admin's corrections closest in meaning to this message, or the latest ones. Which ones
    were shown to the model, and how they were picked, goes into the reply's trace."""
    try:
        found = retrieval.similar_answers(message, _answer_pairs(staff=False), k=4)
    except Exception:
        found = []
    chosen = found or fallback
    tracing.note_examples(chosen, "similar" if found else "latest" if fallback else "none")
    return [{"question": f["question"], "answer": f["answer"]} for f in chosen]


def _listing_context(sku):
    """The listing the customer is writing from, so "this part" has a meaning."""
    if not sku:
        return ""
    try:
        p = storefront.get_product(str(sku).strip()[:120])
    except Exception:
        return ""
    if not p:
        return ""
    text = " ".join(re.sub(r"<[^>]+>", " ", p.get("description_html") or "").split())[:800]
    return (f"\nThe customer is writing from this listing, so \"this part\" means it: {p['title']} "
            f"(link /product?sku={p['sku']}, price {p.get('price')}). {text}\n")


def _complaint_note(source):
    counts = source.get("complaints") or {}
    return (" (buyer complaints on this listing: " + ", ".join(f"{k} {v}" for k, v in counts.items()) + ")") if counts else ""


def _draft_context():
    conn = get_connection()
    try:
        return get_settings(conn), list_knowledge(conn), corrections(conn)
    finally:
        conn.close()


def suggest_reply(conversation_id):
    """A reply draft for the person handling the conversation (text only)."""
    return suggest_reply_with_sources(conversation_id)["suggestion"]


def suggest_reply_with_sources(conversation_id):
    """A reply draft for the person handling the conversation, from the store articles, the tools, and
    the listings closest in meaning to what the customer wrote (retrieval.search). Nothing is sent or
    saved: the person edits it and sends it with staff_reply(). Returns the draft and the listings used."""
    convo = get_conversation(conversation_id)
    client = CLIENT_FACTORY()
    if client is None:
        raise ValueError("Suggested replies need the AI service: set GEMINI_API_KEY or ANTHROPIC_API_KEY.")
    history = [{"role": "user" if m["role"] == "customer" else "assistant",
                "content": f"[{m['staff_name']}, a person on the team, replied:] {m['content']}"
                           if m.get("staff_name") else m["content"]}
               for m in convo["messages"]][-HISTORY_MESSAGES:]
    turns = _merge_turns(history)
    if not turns or turns[-1]["role"] != "user":
        raise ValueError("The customer hasn't written anything new to reply to.")
    last = turns.pop()["content"]
    ask = f"{last}\n\n[For the assistant: write the next reply the team should send to this customer.]"
    settings, knowledge, examples = _draft_context()
    customer_said = " ".join(m["content"] for m in convo["messages"] if m["role"] == "customer")[-1500:]
    sources = retrieval.search(customer_said, k=3)
    for s in sources:
        s["complaints"] = retrieval.complaints(s["sku"], s["title"])
    try:
        past = retrieval.similar_answers(customer_said, _answer_pairs(staff=True), k=3)
    except Exception:   # no database or no vectors: draft without earlier answers
        past = []
    version = prompt_version()
    system = build_system_prompt(settings, knowledge, examples, version) + DRAFT_INSTRUCTIONS
    if sources:
        system += ("\nListings that may be relevant, found by meaning from the store's catalog. Use one only if it "
                   "clearly matches what the customer is asking about, and link it with its title:\n"
                   + "\n".join(f"- {s['title']} ({s['link'] or 'no link'}){_complaint_note(s)}: {s['text'][:600]}" for s in sources) + "\n")
    if past:
        system += ("\nHow the team answered similar questions before. Follow the substance, not the details, "
                   "and never repeat another customer's personal details:\n"
                   + "\n".join(f"- Customer: {p['question'][:300]}\n  Team: {p['answer'][:500]}" for p in past) + "\n")
    with tracing.recording(conversation_id, "suggest") as trace:
        trace.set_prompt(version, system)
        _drafting.add(conversation_id)
        try:
            draft = _answer(client, system, turns, ask, conversation_id, article_fallback=False)
        finally:
            _drafting.discard(conversation_id)
        draft, fixed = tidy_links(draft)
        if fixed:
            trace.details["fixed_links"] = fixed
    _store_trace(trace, None, False)
    if draft == TROUBLE_REPLY:
        raise ValueError("The AI service didn't answer. Try again in a moment.")
    return {"suggestion": draft,
            "sources": [{"title": s["title"], "link": s["link"], "score": s["score"], "fit": s.get("fit"),
                         "complaints": s.get("complaints") or {}} for s in sources],
            "past_answers": [{"question": p["question"][:200], "score": p["score"]} for p in past]}


# ---------------------------------------------------------------------------
# Reviewing conversations (admin)
# ---------------------------------------------------------------------------

def list_conversations(limit=100):
    conn = get_connection()
    try:
        rows = conn.execute(
            """SELECT c.id, c.started_at, c.last_message_at, c.customer_email, c.needs_human, c.handoff_summary,
                      (SELECT COUNT(*) FROM support_messages m WHERE m.conversation_id = c.id) AS message_count,
                      (SELECT content FROM support_messages m WHERE m.conversation_id = c.id AND m.role = 'customer'
                       ORDER BY m.id LIMIT 1) AS first_question,
                      (SELECT CASE WHEN m.staff_name IS NOT NULL THEN 'staff' ELSE m.role END
                       FROM support_messages m WHERE m.conversation_id = c.id ORDER BY m.id DESC LIMIT 1) AS last_by,
                      (SELECT COUNT(*) FROM support_messages m WHERE m.conversation_id = c.id AND m.role = 'customer'
                       AND m.id > COALESCE((SELECT MAX(s.id) FROM support_messages s
                                            WHERE s.conversation_id = c.id AND s.role = 'assistant'), 0)) AS unread,
                      (SELECT content FROM support_messages m WHERE m.conversation_id = c.id
                       ORDER BY m.id DESC LIMIT 1) AS last_message,
                      (SELECT fact FROM support_memories f WHERE f.visitor_id = c.visitor_id AND f.kind = 'name'
                       AND f.expires_at > ? ORDER BY f.updated_at DESC LIMIT 1) AS customer_name,
                      (SELECT fact FROM support_memories f WHERE f.visitor_id = c.visitor_id
                       AND f.kind IN ('vehicle', 'vehicle_mentioned') AND f.expires_at > ?
                       ORDER BY CASE f.kind WHEN 'vehicle' THEN 0 ELSE 1 END, f.updated_at DESC LIMIT 1) AS vehicle
               FROM support_conversations c ORDER BY c.last_message_at DESC LIMIT ?""", (_now(), _now(), limit)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def get_conversation(conversation_id):
    conn = get_connection()
    try:
        convo = conn.execute("SELECT * FROM support_conversations WHERE id = ?", (conversation_id,)).fetchone()
        if not convo:
            raise ValueError("That conversation doesn't exist.")
        messages = [dict(r) for r in conn.execute(
            "SELECT * FROM support_messages WHERE conversation_id = ? ORDER BY id", (conversation_id,))]
        traces = tracing.for_conversation(conn, conversation_id)
    finally:
        conn.close()
    for m in messages:
        if m["id"] in traces:
            m["trace"] = traces[m["id"]]
    return {**dict(convo), "messages": messages}


def messages_after(conversation_id, after_id=0):
    """New messages for the customer's chat window (it asks every few
    seconds while a person is handling the conversation). The random
    conversation id works as the key: only the customer's browser has it."""
    try:
        after_id = int(after_id or 0)
    except (TypeError, ValueError):
        after_id = 0
    conn = get_connection()
    try:
        convo = conn.execute("SELECT needs_human FROM support_conversations WHERE id = ?", (conversation_id,)).fetchone()
        if not convo:
            raise LookupError("That conversation doesn't exist.")
        rows = conn.execute("SELECT id, role, content, staff_name FROM support_messages "
                            "WHERE conversation_id = ? AND id > ? ORDER BY id", (conversation_id, after_id)).fetchall()
    finally:
        conn.close()
    return {"needs_human": bool(convo["needs_human"]),
            "messages": [{"id": r["id"], "role": "staff" if r["staff_name"] else r["role"],
                          "text": r["content"], "staff_name": r["staff_name"]} for r in rows]}


# ---------------------------------------------------------------------------
# Polishing a corrected answer: the team writes it, the AI fixes the wording, the facts stay.
# Corrections become examples the assistant follows, so their spelling and tone matter.
# ---------------------------------------------------------------------------

POLISH_VERSION = "polish-v1"
POLISH_INSTRUCTIONS = """You edit a reply that a person on the store's team wrote to a customer.
Fix spelling, grammar and punctuation, and make it read naturally in this tone: {tone}
Change the wording only. Keep every fact exactly as written: time limits, amounts, dates, order and part numbers,
links, names, and what the store will or won't do. Don't add a policy, a step or a promise that isn't in the
reply, even if you know the store's policy says more, and don't drop one. Keep it about as long as it is, in the
same language. Reply with the edited text only, without quotes or comments."""

# Facts an edit must leave alone: numbers with their units, links, email addresses.
_FACT = re.compile(r"https?://\S+|/product\?sku=[\w-]+|[\w.+-]+@[\w-]+\.[\w.-]+|"
                   r"\$?\d[\d,.]*\s*(?:%|business days?|days?|hours?|weeks?|months?|years?)?", re.I)


def fact_changes(before, after):
    """The facts an edit dropped or added. The person reviewing decides whether that's right."""
    def facts(text):
        return {re.sub(r"\s+", " ", m.group(0).lower()).rstrip(".,") for m in _FACT.finditer(text or "")}
    old, new = facts(before), facts(after)
    return {"removed": sorted(old - new), "added": sorted(new - old)}


def polish_reply(message_id, text):
    """The team's corrected answer with its spelling, grammar and tone fixed, plus the facts the edit
    dropped or added. Nothing is saved: the person keeps their version or uses this one."""
    text = (text or "").strip()
    if not text:
        raise ValueError("Write the corrected answer first.")
    if len(text) > 4000:
        raise ValueError("Keep it under 4,000 characters.")
    client = CLIENT_FACTORY()
    if client is None:
        raise ValueError("Polishing needs the AI service: set GEMINI_API_KEY or ANTHROPIC_API_KEY.")
    conn = get_connection()
    try:
        message = conn.execute("SELECT conversation_id FROM support_messages WHERE id = ?", (message_id,)).fetchone()
        if not message:
            raise ValueError("That message doesn't exist.")
        asked = conn.execute("SELECT content FROM support_messages WHERE conversation_id = ? AND id < ? "
                             "AND role = 'customer' ORDER BY id DESC LIMIT 1",
                             (message["conversation_id"], message_id)).fetchone()
        settings = get_settings(conn)
    finally:
        conn.close()
    conversation_id = message["conversation_id"]
    system = POLISH_INSTRUCTIONS.format(tone=settings["tone"])
    ask = (f"The customer wrote: {asked['content']}\n\n" if asked else "") + f"The team's reply to edit:\n{text}"
    with tracing.recording(conversation_id, "polish") as trace:      # kept out of the chat metrics
        trace.set_prompt(POLISH_VERSION, system)
        _drafting.add(conversation_id)                              # no handoffs from an edit
        try:
            polished = _answer(client, system, [], ask, conversation_id, article_fallback=False)
        finally:
            _drafting.discard(conversation_id)
    _store_trace(trace, None, False)
    if polished == TROUBLE_REPLY:
        raise ValueError("The AI service didn't answer. Try again in a moment.")
    polished = polished.strip().strip('"\u201c\u201d').strip()
    return {"polished": polished, "changed": polished != text, **fact_changes(text, polished)}


def staff_reply(conversation_id, text):
    """A person on the team replies into the customer's chat. Replying
    takes the conversation over, so the assistant stays quiet."""
    text = (text or "").strip()
    if not text:
        raise ValueError("Write a reply first.")
    if len(text) > 4000:
        raise ValueError("Keep a reply under 4,000 characters.")
    staff_name = get_settings()["staff_name"]
    conn = get_connection()
    try:
        if not conn.execute("SELECT 1 FROM support_conversations WHERE id = ?", (conversation_id,)).fetchone():
            raise ValueError("That conversation doesn't exist.")
        now = _now()
        conn.execute("UPDATE support_conversations SET needs_human = 1, resolved_at = NULL, last_message_at = ? "
                     "WHERE id = ?", (now, conversation_id))
        db.insert_returning_id(conn, "INSERT INTO support_messages (conversation_id, role, content, created_at, "
                                     "staff_name) VALUES (?, 'assistant', ?, ?, ?)",
                               (conversation_id, text, now, staff_name))
        conn.commit()
    finally:
        conn.close()
    return get_conversation(conversation_id)


def resolve(conversation_id):
    """Hands the conversation back to the assistant."""
    conn = get_connection()
    try:
        changed = conn.execute("UPDATE support_conversations SET needs_human = 0, resolved_at = ? WHERE id = ?",
                               (_now(), conversation_id)).rowcount
        if not changed:
            raise ValueError("That conversation doesn't exist.")
        conn.commit()
    finally:
        conn.close()
    memory.resolve_cases(conversation_id)
    return get_conversation(conversation_id)


REVIEW_SCORES = {
    5: "Correct and complete, right tone: nothing to change",
    4: "Correct, but the wording could be better or a minor detail is missing",
    3: "Partly right: misses something the customer needs",
    2: "Misleading, or skipped a lookup or handoff it should have made",
    1: "Wrong, made up, or against the store's policies",
}


def review_message(message_id, rating=None, correction=None, score=None):
    """The team's review of an AI answer: a score from 1 to 5 (REVIEW_SCORES), optionally with the
    answer they'd want instead, which the assistant then follows as an example. Scores 4 and 5 count
    as a good answer (rating 1), 1 to 3 as needing work (rating -1). Older reviews only have the rating."""
    if score is not None:
        if isinstance(score, bool) or str(score).strip() not in {str(s) for s in REVIEW_SCORES}:
            raise ValueError("Score must be a whole number from 1 to 5.")
        score = int(str(score).strip())
        rating = 1 if score >= 4 else -1
    if rating not in (None, 1, -1):
        raise ValueError("Rating must be 1 (good) or -1 (needs work).")
    correction = (correction or "").strip()[:2000] or None
    conn = get_connection()
    try:
        if score is None:
            changed = conn.execute("UPDATE support_messages SET rating = ?, correction = ? WHERE id = ? "
                                   "AND role = 'assistant' AND staff_name IS NULL",
                                   (rating, correction, message_id)).rowcount
        else:
            changed = conn.execute("UPDATE support_messages SET review_score = ?, rating = ?, correction = ? "
                                   "WHERE id = ? AND role = 'assistant' AND staff_name IS NULL",
                                   (score, rating, correction, message_id)).rowcount
        if not changed:
            raise ValueError("Only the AI assistant's answers can be reviewed.")
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


def customer_feedback(conversation_id, message_id, rating):
    """The customer's thumbs up (1) or down (-1) on one of the assistant's answers in their own chat;
    None takes it back. The random conversation id works as the key, as it does for polling."""
    if rating is not None and (isinstance(rating, bool) or rating not in (1, -1)):
        raise ValueError("Rating must be 1 (helpful) or -1 (not helpful).")
    try:
        message_id = int(message_id)
    except (TypeError, ValueError):
        message_id = None
    conn = get_connection()
    try:
        changed = message_id is not None and conn.execute(
            "UPDATE support_messages SET customer_rating = ? WHERE id = ? AND conversation_id = ? "
            "AND role = 'assistant' AND staff_name IS NULL",
            (None if rating is None else int(rating), message_id, str(conversation_id or ""))).rowcount
        if not changed:
            raise ValueError("Only the assistant's answers in your own chat can be rated.")
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "rating": rating}


def _save(conn, conversation_id, role, content):
    now = _now()
    conn.execute("UPDATE support_conversations SET last_message_at = ? WHERE id = ?", (now, conversation_id))
    return db.insert_returning_id(
        conn, "INSERT INTO support_messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (conversation_id, role, content, now))


def _now():
    return datetime.now().strftime(FMT)
