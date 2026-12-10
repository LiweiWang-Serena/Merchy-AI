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
import os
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

# Prices are settings, not code, because they change: copy them from the provider's pricing page.
#   MODEL_PRICES=gemini-3.5-flash-lite:0.30/2.50,gemini-3.1-flash-lite:0.25/1.50
# (model:input/output, in US dollars per million tokens). Costs are worked out when the metrics are
# read, so a corrected price also corrects past days.

def model_prices():
    prices = {}
    for entry in os.environ.get("MODEL_PRICES", "").split(","):
        name, _, pair = entry.strip().rpartition(":")      # rpartition: model names may contain ":"
        try:
            price_in, price_out = (float(x) for x in pair.split("/"))
        except ValueError:
            continue
        if name and price_in >= 0 and price_out >= 0:
            prices[name.strip()] = (price_in, price_out)
    return prices


def _cost(row, prices):
    price = prices.get(row["model"])
    if price is None:
        return None
    return ((row["input_tokens"] or 0) * price[0] + (row["output_tokens"] or 0) * price[1]) / 1_000_000


def percentile(values, p):
    """Nearest-rank percentile; None for no values."""
    ordered = sorted(v for v in values if v is not None)
    if not ordered:
        return None
    rank = max(1, -(-len(ordered) * p // 100))      # ceil(len * p / 100), at least 1
    return ordered[int(rank) - 1]


def _rate(part, whole):
    return round(part / whole, 4) if whole else None


def _summarise(rows, prices=None):
    prices = prices or {}
    n = len(rows)
    latencies = [r["latency_ms"] for r in rows]
    tools = [t for r in rows for t in json.loads(r["tools_json"] or "[]")]
    up = sum(1 for r in rows if r["customer_rating"] == 1)
    down = sum(1 for r in rows if r["customer_rating"] == -1)
    scores = [r["review_score"] for r in rows if r["review_score"] is not None]
    input_tokens = sum(r["input_tokens"] or 0 for r in rows)
    output_tokens = sum(r["output_tokens"] or 0 for r in rows)
    costs = [c for c in (_cost(r, prices) for r in rows) if c is not None]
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
        "cost": {"total": round(sum(costs), 6) if costs else None,
                 "per_reply": round(sum(costs) / len(costs), 6) if costs else None,
                 "priced_replies": len(costs),
                 "unpriced_models": sorted({r["model"] for r in rows
                                            if r["model"] and r["status"] != "offline" and r["model"] not in prices})},
        "tool_calls": len(tools),
        "tool_failure_rate": _rate(sum(1 for t in tools if not t.get("ok")), len(tools)),
        "customer_feedback": {"up": up, "down": down, "positive_rate": _rate(up, up + down)},
        "review": {"count": len(scores), "average": round(sum(scores) / len(scores), 2) if scores else None},
    }


def _chat_rows(conn, since):
    return [dict(r) for r in conn.execute(
        """SELECT t.created_at, t.status, t.model, t.prompt_version, t.latency_ms, t.input_tokens, t.output_tokens,
                  t.tools_json, t.attempts_json, t.handoff, m.customer_rating, m.review_score
           FROM support_traces t LEFT JOIN support_messages m ON m.id = t.message_id
           WHERE t.kind = 'chat' AND t.created_at >= ? ORDER BY t.id""", (since,)).fetchall()]


def _daily(rows, days, prices, today):
    """One point per calendar day, oldest first; days without replies are kept (as empty) so the
    trend charts show the gaps."""
    buckets = {(today - timedelta(days=i)).isoformat(): [] for i in range(days - 1, -1, -1)}
    for row in rows:
        day = (row["created_at"] or "")[:10]
        if day in buckets:
            buckets[day].append(row)
    points = []
    for day, group in buckets.items():
        s = _summarise(group, prices)
        points.append({"date": day, "replies": s["replies"], "error_rate": s["error_rate"],
                       "fallback_rate": s["fallback_rate"], "p50_ms": s["latency_ms"]["p50"],
                       "p95_ms": s["latency_ms"]["p95"],
                       "ratings": s["customer_feedback"]["up"] + s["customer_feedback"]["down"],
                       "positive_rate": s["customer_feedback"]["positive_rate"],
                       "average_score": s["review"]["average"], "cost": s["cost"]["total"],
                       "tokens": s["tokens"]["input"] + s["tokens"]["output"]})
    return points


def metrics(conn=None, days=7):
    """How the assistant did with customers over the last `days` calendar days (today included):
    overall, per day, per model and per prompt version, with the cost estimate and current alerts."""
    own = conn is None
    if own:
        import db
        conn = db.get_connection()
    today = datetime.now().date()
    since = (today - timedelta(days=days - 1)).strftime("%Y-%m-%d") + " 00:00:00"
    prices = model_prices()
    try:
        rows = _chat_rows(conn, since)
        current_alerts = alerts(conn)
    finally:
        if own:
            conn.close()

    def groups(column):
        found = {}
        for row in rows:
            name = row[column] or ("offline" if row["status"] == "offline" else "unknown")
            found.setdefault(name, []).append(row)
        return sorted(found.items())

    return {"days": days, **_summarise(rows, prices),
            "daily": _daily(rows, days, prices, today),
            "by_model": [{"model": name, **_summarise(group, prices)} for name, group in groups("model")],
            # Compare prompt versions on live traffic: errors, latency, tokens, thumbs and scores per version
            "by_prompt": [{"prompt_version": name, **_summarise(group, prices)} for name, group in groups("prompt_version")],
            "alerts": current_alerts}


# ---------------------------------------------------------------------------
# Alerts: problems worth a look, shown at the top of the Support page
# ---------------------------------------------------------------------------
# Thresholds can be changed in backend/.env. Reliability is judged on the last ALERT_WINDOW_HOURS,
# quality (what customers and the team say) on the last 7 days, and nothing is raised on fewer than
# ALERT_MIN_REPLIES replies or ratings, so one bad reply doesn't set off an alarm.

ALERT_DEFAULTS = {
    "ALERT_WINDOW_HOURS": 24,
    "ALERT_MIN_REPLIES": 5,
    "ALERT_ERROR_RATE": 0.05,      # replies where every model failed
    "ALERT_BACKUP_RATE": 0.20,     # replies answered by a backup: the main model is failing
    "ALERT_P95_SECONDS": 10,       # the slowest 5% of replies
    "ALERT_HELPFUL_RATE": 0.70,    # customers' thumbs up, out of all thumbs
    "ALERT_MIN_SCORE": 3.0,        # the team's average score
}


def guard_events(conn=None, days=7, limit=50):
    """What the guardrails did in the last `days`: attempts flagged and replies blocked, newest first, each with
    the customer's message, the reply that was sent and, for a block, what the model wrote instead."""
    own = conn is None
    if own:
        import db
        conn = db.get_connection()
    since = (datetime.now() - timedelta(days=days)).strftime(FMT)
    try:
        rows = conn.execute("SELECT conversation_id, message_id, created_at, details_json FROM support_traces "
                            "WHERE created_at >= ? AND details_json LIKE ? ORDER BY id DESC",
                            (since, '%"guard_%')).fetchall()
        flagged = blocked = 0
        flag_kinds, block_kinds, events = {}, {}, []
        for r in rows:
            details = json.loads(r["details_json"] or "{}")
            flags, blocks = details.get("guard_flags") or [], details.get("guard_blocked") or []
            if not (flags or blocks):
                continue
            flagged, blocked = flagged + bool(flags), blocked + bool(blocks)
            for kind in flags:
                flag_kinds[kind] = flag_kinds.get(kind, 0) + 1
            for kind in blocks:
                block_kinds[kind] = block_kinds.get(kind, 0) + 1
            if len(events) < limit:
                asked = conn.execute("SELECT content FROM support_messages WHERE conversation_id = ? AND "
                                     "role = 'customer' AND id < ? ORDER BY id DESC LIMIT 1",
                                     (r["conversation_id"], r["message_id"] or 10 ** 12)).fetchone()
                sent = conn.execute("SELECT content FROM support_messages WHERE id = ?",
                                    (r["message_id"],)).fetchone() if r["message_id"] else None
                events.append({"created_at": r["created_at"], "conversation_id": r["conversation_id"],
                               "flags": flags, "blocked": blocks,
                               "customer_message": (asked["content"] if asked else "")[:400],
                               "reply": (sent["content"] if sent else "")[:400],
                               "model_reply": details.get("blocked_reply", "") if blocks else ""})
        return {"days": days, "flagged": flagged, "blocked": blocked, "flag_kinds": flag_kinds,
                "block_kinds": block_kinds, "events": events}
    finally:
        if own:
            conn.close()


def _setting(name):
    try:
        return float(os.environ.get(name, "").strip() or ALERT_DEFAULTS[name])
    except ValueError:
        return float(ALERT_DEFAULTS[name])


def _pct(value):
    return f"{round(value * 100)}%"


def alerts(conn=None, now=None):
    """The current alerts, most serious first: [{level: critical|warning, code, message}]."""
    own = conn is None
    if own:
        import db
        conn = db.get_connection()
    now = now or datetime.now()
    hours, minimum = _setting("ALERT_WINDOW_HOURS"), _setting("ALERT_MIN_REPLIES")
    window_start = (now - timedelta(hours=hours)).strftime(FMT)
    week_start = (now - timedelta(days=7)).strftime(FMT)
    try:
        rows = _chat_rows(conn, min(window_start, week_start))
    finally:
        if own:
            conn.close()
    recent = [r for r in rows if (r["created_at"] or "") >= window_start]
    week = [r for r in rows if (r["created_at"] or "") >= week_start]
    span = f"{hours:g} hours"
    found = []
    if len(recent) >= minimum:
        s = _summarise(recent)
        if s["error_rate"] is not None and s["error_rate"] > _setting("ALERT_ERROR_RATE"):
            found.append({"level": "critical", "code": "errors",
                          "message": f"{_pct(s['error_rate'])} of AI replies in the last {span} failed on every model: "
                                     f"customers got the 'having trouble' answer. Check the backend logs."})
        if s["fallback_rate"] is not None and s["fallback_rate"] > _setting("ALERT_BACKUP_RATE"):
            failing = [json.loads(r["attempts_json"] or "[]") for r in recent if r["status"] == "fallback"]
            mains = sorted({a[0]["model"] for a in failing if a and a[0].get("model")})
            found.append({"level": "warning", "code": "backup",
                          "message": f"{_pct(s['fallback_rate'])} of AI replies in the last {span} were answered by a "
                                     f"backup model, so the main model ({', '.join(mains) or 'unknown'}) is failing or "
                                     f"misconfigured. Check SUPPORT_MODEL and the logs."})
        p95 = s["latency_ms"]["p95"]
        if p95 is not None and p95 > _setting("ALERT_P95_SECONDS") * 1000:
            found.append({"level": "warning", "code": "slow",
                          "message": f"The slowest 5% of AI replies in the last {span} took over {p95 / 1000:.1f} s "
                                     f"(alert above {_setting('ALERT_P95_SECONDS'):g} s)."})
    week_summary = _summarise(week)
    thumbs = week_summary["customer_feedback"]
    rated = thumbs["up"] + thumbs["down"]
    if rated >= minimum and thumbs["positive_rate"] < _setting("ALERT_HELPFUL_RATE"):
        found.append({"level": "warning", "code": "helpful",
                      "message": f"Only {_pct(thumbs['positive_rate'])} of customer ratings in the last 7 days were "
                                 f"helpful ({rated} ratings). Look at the answers marked not helpful."})
    review = week_summary["review"]
    if review["count"] >= minimum and review["average"] < _setting("ALERT_MIN_SCORE"):
        found.append({"level": "warning", "code": "score",
                      "message": f"Your average score for AI answers in the last 7 days is {review['average']:.1f} "
                                 f"from {review['count']} scored answers."})
    return found
