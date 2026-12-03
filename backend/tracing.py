"""
Tracing for the AI support assistant: one record per AI reply.

Every reply the assistant writes leaves a row in support_traces: which provider and model answered
(and which ones failed before it), the prompt version, how long the reply took, how many model calls
and tokens it used, each tool it ran with its timing and outcome, the last error, and whether the
conversation went to a person; and in `details`, which of the team's corrections were shown to the
model as examples, whether the customer wrote from a product page, and any links that were fixed.
The Support page shows the trace under each answer, and metrics()
turns the rows into the numbers at the top of the page.

Recording is ambient: support_agent opens a trace with recording(), and the code that talks to a model
or runs a tool adds to it with add_usage() and record_tool(). Code that runs without an open trace
(tests calling run_tool directly, scripts) records nothing. Tracing never breaks a reply: if saving a
trace fails, the error is logged and the customer still gets the answer.
"""

import contextvars
import hashlib
import json
import logging
import re
import time
from contextlib import contextmanager
from datetime import datetime, timedelta

FMT = "%Y-%m-%d %H:%M:%S"
logger = logging.getLogger("merchy.support")
_current = contextvars.ContextVar("support_trace", default=None)
_EMAIL = re.compile(r"\b([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")


class Trace:
    """What happened while the assistant wrote one reply."""

    def __init__(self, conversation_id, kind="chat"):
        self.conversation_id = conversation_id
        self.kind = kind                      # chat (customer) or suggest (draft for the team)
        self.created_at = datetime.now().strftime(FMT)
        self._started = time.monotonic()
        self.status = "ok"                    # ok, fallback, failed or offline
        self.provider = self.model = self.served_by = None
        self.prompt_version = self.prompt_hash = None
        self.llm_calls = self.input_tokens = self.output_tokens = 0
        self.tools, self.attempts = [], []
        self.side_effects = {}                # tool name -> result, so a backup model doesn't repeat an action
        self.details = {}                     # examples used, listing context, fixed links
        self.error = None
        self.latency_ms = None

    def set_prompt(self, version, system):
        self.prompt_version = version
        self.prompt_hash = hashlib.sha256(system.encode("utf-8")).hexdigest()[:12]

    def attempt(self, label, ok, ms, error=None, retry=False):
        self.attempts.append({"model": label, "ok": ok, "ms": ms, "error": mask(error), "retry": retry})
        if not ok and error:
            self.error = mask(error)

    def stop(self):
        if self.latency_ms is None:
            self.latency_ms = int((time.monotonic() - self._started) * 1000)


def current():
    return _current.get()


@contextmanager
def recording(conversation_id, kind="chat"):
    trace = Trace(conversation_id, kind)
    token = _current.set(trace)
    try:
        yield trace
    finally:
        _current.reset(token)


def add_usage(input_tokens, output_tokens):
    """One model call, with the tokens it reports (None when the API doesn't say)."""
    trace = current()
    if trace is None:
        return
    trace.llm_calls += 1
    trace.input_tokens += _count(input_tokens)
    trace.output_tokens += _count(output_tokens)


def record_tool(name, args, result, ms, reused=False):
    trace = current()
    if trace is None:
        return
    ok = not (isinstance(result, dict) and "error" in result)
    entry = {"name": name, "ok": ok, "ms": ms, "args": mask(args), "result": _summary(result)}
    if reused:
        entry["reused"] = True
    trace.tools.append(entry)


def note_examples(examples, source):
    """Which of the team's corrections were shown to the model as examples: picked as the closest in
    meaning to the message ("similar"), or the latest ones when none was close ("latest")."""
    trace = current()
    if trace is None:
        return
    trace.details["examples_source"] = source
    trace.details["examples"] = [{"id": e.get("id"), "question": mask(str(e.get("question") or ""))[:120],
                                  "score": e.get("score")} for e in examples]


def mask(value):
    """Hides most of an email address: buyer@example.com -> b***@example.com."""
    if isinstance(value, str):
        return _EMAIL.sub(lambda m: f"{m.group(1)}***{m.group(2)}", value)
    if isinstance(value, dict):
        return {k: mask(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask(v) for v in value]
    return value


def _count(value):
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def _summary(result):
    """A few facts about a tool's result, not the result itself."""
    if not isinstance(result, dict):
        return None
    out = {}
    for key in ("found", "handed_off", "error"):
        if key in result:
            out[key] = mask(result[key])
    if isinstance(result.get("products"), list):
        out["products"] = len(result["products"])
    return out


# ---------------------------------------------------------------------------
# Storing and reading traces
# ---------------------------------------------------------------------------

def save(conn, trace, message_id, handoff=False):
    """Adds the trace to the reply's transaction. Never raises: a lost trace mustn't lose the reply."""
    trace.stop()
    try:
        conn.execute(
            """INSERT INTO support_traces (conversation_id, message_id, kind, status, provider, model, served_by,
                   prompt_version, prompt_hash, latency_ms, llm_calls, input_tokens, output_tokens, tools_json,
                   attempts_json, details_json, error, handoff, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (trace.conversation_id, message_id, trace.kind, trace.status, trace.provider, trace.model,
             trace.served_by, trace.prompt_version, trace.prompt_hash, trace.latency_ms, trace.llm_calls,
             trace.input_tokens, trace.output_tokens, json.dumps(trace.tools), json.dumps(trace.attempts),
             json.dumps(trace.details) if trace.details else None, trace.error, 1 if handoff else 0,
             trace.created_at))
    except Exception:
        logger.exception("Couldn't save the trace for conversation %s", trace.conversation_id)


def _parse(row):
    trace = dict(row)
    for column, key, empty in (("tools_json", "tools", "[]"), ("attempts_json", "attempts", "[]"),
                               ("details_json", "details", "{}")):
        try:
            trace[key] = json.loads(trace.pop(column, None) or empty)
        except ValueError:
            trace[key] = json.loads(empty)
    trace["handoff"] = bool(trace.get("handoff"))
    return trace


def for_conversation(conn, conversation_id):
    """The traces of a conversation's replies, keyed by the reply's message id."""
    rows = conn.execute("SELECT * FROM support_traces WHERE conversation_id = ? AND message_id IS NOT NULL "
                        "ORDER BY id", (conversation_id,)).fetchall()
    return {row["message_id"]: _parse(row) for row in rows}


# ---------------------------------------------------------------------------
# Metrics for the Support page
# ---------------------------------------------------------------------------

def percentile(values, p):
    """Nearest-rank percentile; None for no values."""
    ordered = sorted(v for v in values if v is not None)
    if not ordered:
        return None
    rank = max(1, -(-len(ordered) * p // 100))      # ceil(len * p / 100), at least 1
    return ordered[int(rank) - 1]


def _rate(part, whole):
    return round(part / whole, 4) if whole else None


def _summarise(rows):
    n = len(rows)
    latencies = [r["latency_ms"] for r in rows]
    tools = [t for r in rows for t in json.loads(r["tools_json"] or "[]")]
    up = sum(1 for r in rows if r["customer_rating"] == 1)
    down = sum(1 for r in rows if r["customer_rating"] == -1)
    scores = [r["review_score"] for r in rows if r["review_score"] is not None]
    input_tokens = sum(r["input_tokens"] or 0 for r in rows)
    output_tokens = sum(r["output_tokens"] or 0 for r in rows)
    return {
        "replies": n,
        "error_rate": _rate(sum(1 for r in rows if r["status"] == "failed"), n),
        "fallback_rate": _rate(sum(1 for r in rows if r["status"] == "fallback"), n),
        "offline": sum(1 for r in rows if r["status"] == "offline"),
        "handoff_rate": _rate(sum(1 for r in rows if r["handoff"]), n),
        "latency_ms": {"avg": round(sum(v for v in latencies if v is not None) / n) if n else None,
                       "p50": percentile(latencies, 50), "p95": percentile(latencies, 95)},
        "tokens": {"input": input_tokens, "output": output_tokens,
                   "per_reply": round((input_tokens + output_tokens) / n) if n else None},
        "tool_calls": len(tools),
        "tool_failure_rate": _rate(sum(1 for t in tools if not t.get("ok")), len(tools)),
        "customer_feedback": {"up": up, "down": down, "positive_rate": _rate(up, up + down)},
        "review": {"count": len(scores), "average": round(sum(scores) / len(scores), 2) if scores else None},
    }


def metrics(conn=None, days=7):
    """How the assistant did with customers over the last `days` days, overall and per model."""
    own = conn is None
    if own:
        import db
        conn = db.get_connection()
    since = (datetime.now() - timedelta(days=days)).strftime(FMT)
    try:
        rows = [dict(r) for r in conn.execute(
            """SELECT t.status, t.model, t.prompt_version, t.latency_ms, t.input_tokens, t.output_tokens,
                      t.tools_json, t.handoff, m.customer_rating, m.review_score
               FROM support_traces t LEFT JOIN support_messages m ON m.id = t.message_id
               WHERE t.kind = 'chat' AND t.created_at >= ? ORDER BY t.id""", (since,)).fetchall()]
    finally:
        if own:
            conn.close()
    def groups(column):
        found = {}
        for row in rows:
            name = row[column] or ("offline" if row["status"] == "offline" else "unknown")
            found.setdefault(name, []).append(row)
        return sorted(found.items())

    return {"days": days, **_summarise(rows),
            "by_model": [{"model": name, **_summarise(group)} for name, group in groups("model")],
            # Compare prompt versions on live traffic: errors, latency, tokens, thumbs and scores per version
            "by_prompt": [{"prompt_version": name, **_summarise(group)} for name, group in groups("prompt_version")]}
