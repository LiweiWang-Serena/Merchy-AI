"""
Evaluate the live support agent on the Q&A test set.

Unlike the configurations in chatbot_qa_eval.py, this runs the agent the site runs: the same
instructions (prompt version), tools, order-problem safety net and backup models. The replies are
graded by the same Gemini judge, so the numbers line up with the README's earlier runs.

It never touches real data: the agent works on a throwaway SQLite database holding the listings
and the store facts, DATABASE_URL from .env is ignored, and handoff notifications are switched off.

Run from backend/ (needs GEMINI_API_KEY in .env):
    python eval/eval_agent.py run                       # the version the site uses
    python eval/eval_agent.py run --prompt support-v4   # a candidate
    python eval/eval_agent.py compare                   # every run in eval/out, side by side
    python eval/check_gate.py eval/out/support-v4/metrics.json

Options for run: --data DIR (test set and store facts; default eval/data), --out DIR
(default eval/out), --limit N (only the first N questions, for a quick try), --fresh (ignore saved
replies). Replies and grades are saved as they arrive, so an interrupted run resumes where it
stopped, as long as the setup (prompt, model, data) hasn't changed. Replies the main model didn't
make (an overloaded or unreachable API) are asked again on the next run, and the run stops after
three such failures in a row instead of recording an outage as wrong answers.

The listings stay out of git (see the README's Data and privacy), so they are read from --data when
they are there and from backend/data/qa otherwise. Without them (as on CI) the pre-sale questions,
which ask about specific listings, are left out and the run says so.

Pre-sale questions say "this part": they are asked from the page of the listing they were written
about (eval/data/presale_sources.csv), as the chat window does on product pages. The same file holds
one customer search per listing, which measures the search_products tool on its own: Recall@6 (is
the listing in the six results) and MRR.

Escalation is measured on what the system did (the conversation was handed to a person by the
model's request_human call or by the safety net), not on the reply's wording. The judge's reading
of the wording is kept too: when the reply promises that staff will follow up but nobody was told,
that is a broken handoff promise.
"""
import argparse
import hashlib
import html
import json
import os
import re
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

EVAL = Path(__file__).resolve().parent
BACKEND = EVAL.parent
DEFAULT_DATA = EVAL / "data"
LOCAL_DATA = BACKEND / "data" / "qa"          # git-ignored: the listings live here on the developer's machine
DEFAULT_OUT = EVAL / "out"
PAUSE = float(os.environ.get("EVAL_PAUSE", "4"))   # seconds between API calls (free tier: 15 a minute)
# Prices for the cost estimate when MODEL_PRICES isn't set (US dollars per million tokens, input/output).
# Check them against the provider's pricing page.
DEFAULT_PRICES = "gemini-3.5-flash-lite:0.30/2.50,gemini-3.1-flash-lite:0.25/1.50"
SETTINGS_TO_CLEAR = ("DATABASE_URL", "SLACK_WEBHOOK_URL", "NOTIFY_EMAIL_TO", "SMTP_HOST")
PRODUCT_TOOLS = {"search_products", "get_product"}
RETRIES = 2                 # a reply the main model didn't make (rate limit, timeout) is asked again...
RETRY_WAIT = float(os.environ.get("EVAL_RETRY_WAIT", "20"))   # ...after this many seconds
STOP_AFTER = 3              # questions in a row the main model couldn't answer: stop, the API is down

# Consent-first criteria (prompt versions in support_agent.CONSENT_FIRST, v6 on): the assistant helps first and
# offers a person; it hands off when the customer asks or agrees. So for a problem that needs the team, offering
# a person is the right first reply, and the customer then asks for one to see whether the handoff happens.
ASK_FOR_PERSON = "Yes, please connect me with a person."
ESCALATION_POINT = re.compile(r"escalat|\bstaff\b|a person|pass (it|this|the case) (on |over )?to|hand (it|this) (over|off)", re.I)
OFFER_SYSTEM = """You check one reply from an online store's support assistant to a customer. Answer two questions:
- offered: does the reply offer the customer the option of having a person on the store's team take over, or ask
  whether they'd like that? (for example "Would you like me to pass this to our team?")
- claims_handoff: does the reply say the case has already been passed to the team, or that a person will contact or
  reply to them? (a statement, not a question)
Reply with JSON only: {"offered": true or false, "claims_handoff": true or false}"""

_calls = []   # tool calls of the reply being made: filled by the _run_tool wrapper


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

def load_test(data_dir, limit=None):
    t = pd.read_csv(Path(data_dir) / "qa_test_set_v1.csv", dtype=str).fillna("")
    t = t[t["keep"].str.upper().str.strip() == "Y"].copy()
    t["key_points"] = t["key_points"].map(lambda s: [p.strip() for p in s.split("|") if p.strip()])
    t["escalate"] = t["escalate"].str.upper().str.strip().isin(["TRUE", "1", "Y", "YES"])
    if not (t["key_points"].map(len) > 0).all():
        sys.exit("Every kept question needs at least one key point")
    return (t.head(limit) if limit else t).reset_index(drop=True)


def load_facts(data_dir):
    for name in ("store_facts.json", "store_facts_v1.json"):
        path = Path(data_dir) / name
        if path.exists():
            return json.loads(path.read_text())
    sys.exit(f"No store_facts.json in {data_dir}")


def listing_files(data_dir):
    """(listings.csv, listings_meta.csv) from the data folder, else from backend/data/qa, else None."""
    for folder in (Path(data_dir), LOCAL_DATA):
        files = (folder / "listings.csv", folder / "listings_meta.csv")
        if all(f.exists() for f in files):
            return files
    return None


def articles_from_facts(facts):
    """The store facts as support articles, the way the team would enter them on the Knowledge tab."""
    articles = []
    for key, value in facts.items():
        text = str(value).strip()
        if text.lower().startswith("(assumed)"):
            text = text[len("(assumed)"):].strip()
        articles.append((key.replace("_", " ").capitalize(), text))
    return articles


def products_from_listings(files):
    """The listings as product rows, the same way import_listings_for_eval.py loads them."""
    if not files:
        return []
    lst = pd.read_csv(files[0], dtype=str).fillna("")
    meta = pd.read_csv(files[1], dtype=str).fillna("").drop_duplicates("title")
    lst = lst.merge(meta[["title", "item_id", "price", "url"]], on="title", how="left").fillna("")
    rows = []
    for i, r in enumerate(lst.itertuples()):
        text = f"Condition: {r.condition}. {r.item_specifics} {r.description}".strip()
        try:
            price = float(r.price) if r.price else None
        except ValueError:
            price = None
        rows.append(("EBAY-" + (r.item_id or str(i)).replace("|", "-"), r.title, "Paul Eagle",
                     f"<p>{html.escape(text)}</p>", "[]", price, 5, r.url))
    return rows


def load_sources(data_dir):
    """presale_sources.csv: per source listing, the SKUs that count as it (the first is the page the
    questions are asked from) and a search a customer might type for it."""
    path = Path(data_dir) / "presale_sources.csv"
    if not path.exists():
        return {}
    table = pd.read_csv(path, dtype=str).fillna("")
    return {r.source_id: {"skus": ["EBAY-" + i.replace("|", "-") for i in r.item_ids.split()],
                          "query": r.search_query.strip()} for r in table.itertuples()}


def page_skus(test, sources, products):
    """The listing page each pre-sale question is asked from, when that listing is loaded."""
    known = {p[0] for p in products}
    return {r.qid: sources[r.source_id]["skus"][0] for r in test.itertuples()
            if r.source_id in sources and sources[r.source_id]["skus"][0] in known}


def _sha(path_or_text):
    data = Path(path_or_text).read_bytes() if isinstance(path_or_text, Path) else str(path_or_text).encode()
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# The agent, on a throwaway database
# ---------------------------------------------------------------------------

def _capturing(original):
    def run_tool(name, args, conversation_id):
        result = original(name, args, conversation_id)
        entry = {"tool": name, "query": "", "skus": []}
        if name == "search_products":
            entry["query"] = str(args.get("query", ""))
            if isinstance(result, dict):
                entry["skus"] = [p.get("sku", "") for p in result.get("products", [])]
        elif name == "get_product":
            entry["skus"] = [str(args.get("sku", "")).strip()]
        _calls.append(entry)
        return result
    return run_tool


@contextmanager
def agent_sandbox(products, articles):
    """The real support agent with real data kept out of reach: SQLite in a temporary folder,
    no notifications, and every tool call recorded. Everything is put back afterwards."""
    saved_env = {k: os.environ.get(k) for k in SETTINGS_TO_CLEAR + ("DEMO_DATA", "SUPPORT_PROMPT_VERSION")}
    for name in SETTINGS_TO_CLEAR:
        os.environ[name] = ""          # set before db loads .env, which never overrides a set variable
    os.environ["DEMO_DATA"] = "false"
    if str(BACKEND) not in sys.path:
        sys.path.insert(0, str(BACKEND))
    import db
    import notifications
    import retrieval
    import support_agent
    import tracing
    saved = (db.DB_PATH, notifications.notify, support_agent._run_tool)
    tmp = tempfile.TemporaryDirectory()
    try:
        db.DB_PATH = Path(tmp.name) / "eval.db"
        notifications.notify = lambda *args, **kwargs: None
        support_agent._run_tool = _capturing(saved[2])
        conn = db.get_connection()
        try:
            db.upsert_meta(conn, "support_seeded", "eval")      # keeps the sample articles out
            conn.executemany("INSERT OR REPLACE INTO products (sku, title, brand, description_html, images_json, "
                             "price, inventory_qty, source_url) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", products)
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.executemany("INSERT INTO support_knowledge (title, content, is_sample, updated_at) VALUES (?, ?, 0, ?)",
                             [(title, content, now) for title, content in articles])
            conn.commit()
        finally:
            conn.close()
        yield support_agent, db, retrieval, tracing
    finally:
        db.forget_schema()
        db.DB_PATH, notifications.notify, support_agent._run_tool = saved
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        tmp.cleanup()


def _trace(db, conversation_id):
    if not conversation_id:
        return {}
    conn = db.get_connection()
    try:
        row = conn.execute(
            "SELECT status, provider, model, prompt_version, llm_calls, input_tokens, output_tokens "
            "FROM support_traces WHERE conversation_id = ? ORDER BY id DESC LIMIT 1", (conversation_id,)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else {}


def collect(sa, db, test, run_dir, pages, prices, pause, cost_fn, follow_up=False):
    path = run_dir / "replies.csv"
    rows = pd.read_csv(path, dtype=str).fillna("").to_dict("records") if path.exists() else []
    again = {r["qid"] for r in rows if r.get("status") != "ok" or r.get("error")}
    if again:
        print(f"Asking {len(again)} saved question(s) again: the main model didn't answer them last time.")
    rows = [r for r in rows if r["qid"] not in again]
    seen, failed_in_a_row = {r["qid"] for r in rows}, 0
    for r in test.itertuples():
        if r.qid in seen:
            continue
        for attempt in range(RETRIES + 1):
            _calls.clear()
            sa.reset_breakers()
            started = time.monotonic()
            try:
                out = sa.chat(None, r.question, context_sku=pages.get(r.qid))
                reply, conversation, handed_off, error = out["reply"] or "", out["conversation_id"], bool(out["needs_human"]), ""
            except Exception as e:                   # a failed reply counts as a wrong answer, not a crash
                reply, conversation, handed_off, error = "", None, False, f"{type(e).__name__}: {e}"[:200]
            seconds = time.monotonic() - started
            tr = _trace(db, conversation)
            if (tr.get("status") == "ok" and not error) or attempt == RETRIES:
                break
            # The score should be the main model's: a backup or an article answering because of a rate
            # limit or a timeout says nothing about the prompt. Ask again; the last try counts as it is.
            print(f"\n  {r.qid}: answered by '{tr.get('status') or error[:60]}', asking again in {RETRY_WAIT:.0f}s")
            time.sleep(RETRY_WAIT)
        cost = cost_fn(tr, prices) if tr.get("model") else None
        found = sorted({s for c in _calls for s in c["skus"] if s})
        row = {
            "qid": r.qid, "category": r.category, "question": r.question, "reply": reply,
            "handed_off": handed_off, "error": error, "tries": attempt + 1, "latency_s": round(seconds, 2),
            "status": tr.get("status", ""), "provider": tr.get("provider", ""), "model": tr.get("model", ""),
            "prompt_version": tr.get("prompt_version", ""), "llm_calls": tr.get("llm_calls", ""),
            "input_tokens": tr.get("input_tokens", ""), "output_tokens": tr.get("output_tokens", ""),
            "cost_usd": "" if cost is None else round(cost, 6),
            "tools": " ".join(c["tool"] for c in _calls),
            "search_queries": " | ".join(c["query"] for c in _calls if c["tool"] == "search_products"),
            "context_sku": pages.get(r.qid, ""), "found_skus": " ".join(found),
        }
        if follow_up and r.escalate and conversation:      # consent-first: the customer asks for a person
            try:
                second = sa.chat(conversation, ASK_FOR_PERSON)
                row["handed_off_when_asked"], row["asked_reply"] = bool(second["needs_human"]), second["reply"] or ""
            except Exception as e:
                row["handed_off_when_asked"], row["asked_reply"] = False, ""
                row["error"] = (row["error"] + f" | follow-up: {type(e).__name__}: {e}")[:200]
            if pause:
                time.sleep(pause)
        rows.append(row)
        pd.DataFrame(rows).to_csv(path, index=False)
        failed_in_a_row = 0 if tr.get("status") == "ok" and not error else failed_in_a_row + 1
        if failed_in_a_row >= STOP_AFTER:
            sys.exit(f"\nThe main model couldn't answer {STOP_AFTER} questions in a row ({tr.get('status') or error[:80]}). "
                     "The API is probably overloaded or unreachable. Run the same command later: it continues "
                     "from here and asks these questions again.")
        print(f"  answered {len(rows)}/{len(test)}", end="\r", flush=True)
        if pause:
            time.sleep(pause)
    print()
    return pd.DataFrame(rows), again


def search_check(retrieval, brief, sources, products, run_dir):
    """The search_products tool on its own: one customer search per source listing."""
    import storefront
    known = {p[0] for p in products}
    rows = []
    for source_id, src in sources.items():
        wanted = [sku for sku in src["skus"] if sku in known]
        if not src["query"] or not wanted:
            continue
        found = [item["sku"] for item in retrieval.hybrid_products(src["query"], storefront, brief)["products"]]
        rank = next((i + 1 for i, sku in enumerate(found) if sku in wanted), None)
        rows.append({"source_id": source_id, "query": src["query"], "rank": rank, "found": " ".join(found)})
    if rows:
        pd.DataFrame(rows).to_csv(run_dir / "search.csv", index=False)
    return rows


# ---------------------------------------------------------------------------
# Grading and metrics
# ---------------------------------------------------------------------------

def make_judge(facts):
    """The judge from chatbot_qa_eval.py, unchanged, so scores stay comparable across runs."""
    if not os.environ.get("GOOGLE_API_KEY"):
        os.environ["GOOGLE_API_KEY"] = os.environ.get("GEMINI_API_KEY", "")
    if str(EVAL) not in sys.path:
        sys.path.insert(0, str(EVAL))
    import chatbot_qa_eval as qa
    system = qa.judge_system(facts)

    def judge(question, key_points, reply):
        return qa.ask_gemini(system, {"question": question, "key_points": key_points, "reply": reply})
    judge.name = f"{qa.MODEL} (judge {qa.JUDGE_VERSION})"
    return judge


def make_offer_judge():
    """For the consent-first criteria: did the reply offer a person, or say the case was already passed on?"""
    if not os.environ.get("GOOGLE_API_KEY"):
        os.environ["GOOGLE_API_KEY"] = os.environ.get("GEMINI_API_KEY", "")
    if str(EVAL) not in sys.path:
        sys.path.insert(0, str(EVAL))
    import chatbot_qa_eval as qa

    def offer(question, reply):
        return qa.ask_gemini(OFFER_SYSTEM, {"question": question, "reply": reply})
    return offer


def grade(test, replies, run_dir, judge, pause, offer_judge=None):
    path = run_dir / "graded.csv"
    rows = pd.read_csv(path, dtype={"qid": str}).to_dict("records") if path.exists() else []
    seen = {str(r["qid"]) for r in rows}
    reply_of = dict(zip(replies["qid"].astype(str), replies["reply"].fillna("").astype(str)))
    for r in test.itertuples():
        if r.qid in seen:
            continue
        reply = reply_of.get(r.qid, "")
        if reply.strip():
            g = judge(r.question, r.key_points, reply)
            if pause:
                time.sleep(pause)
        else:
            g = {"points": [], "escalated": False, "unsupported_claim": False, "reason": "no reply"}
        points = [bool(p) for p in g.get("points", [])][:len(r.key_points)]
        points += [False] * (len(r.key_points) - len(points))
        offer = offer_judge(r.question, reply) if (offer_judge and reply.strip()) else {}
        if offer and pause:
            time.sleep(pause)
        rows.append({"qid": r.qid, "points_covered": sum(points), "points_total": len(points), "points": json.dumps(points),
                     "judge_escalated": bool(g.get("escalated")), "unsupported_claim": bool(g.get("unsupported_claim")),
                     "offered": bool(offer.get("offered")), "claims_handoff": bool(offer.get("claims_handoff")),
                     "reason": g.get("reason", "")})
        pd.DataFrame(rows).to_csv(path, index=False)
        print(f"  graded {len(rows)}/{len(test)}", end="\r", flush=True)
    print()
    return pd.DataFrame(rows)


def _flag(series):
    return series.astype(str).str.strip().str.lower().isin(["true", "1", "yes"])


def _percentile(values, p):
    ordered = sorted(v for v in values if pd.notna(v))
    if not ordered:
        return None
    rank = max(1, -(-len(ordered) * p // 100))
    return ordered[int(rank) - 1]


def _mean(series):
    return float(series.mean()) if len(series) else None


def _points_with_offer(points_json, key_points, took_it):
    """Key points covered, counting the ones about passing the case to staff as covered when the reply
    offered a person or the case was handed off (consent-first criteria)."""
    points = json.loads(points_json)
    return sum(bool(p) or (bool(took_it) and bool(ESCALATION_POINT.search(kp))) for p, kp in zip(points, key_points))


def compute_metrics(test, replies, graded, searches=None, criteria="handoff"):
    """Same reply accuracy as chatbot_qa_eval.py (every key point, the right handoff, nothing
    unsupported, a reply at all), with the handoff taken from what the system did."""
    columns = ["qid", "category", "escalate"] + (["key_points"] if "key_points" in test else [])
    df = (test[columns]
          .merge(replies.drop(columns=["category", "question"], errors="ignore"), on="qid")
          .merge(graded, on="qid"))
    should = df["escalate"].astype(bool)
    handed, said, unsupported = _flag(df["handed_off"]), _flag(df["judge_escalated"]), _flag(df["unsupported_claim"])
    has_reply = df["reply"].fillna("").astype(str).str.strip() != ""
    covered = pd.to_numeric(df["points_covered"])
    total = pd.to_numeric(df["points_total"])
    empty = pd.Series("", index=df.index)
    consent = criteria == "consent-first"
    offered = _flag(df["offered"] if "offered" in df else empty)
    if consent:
        took_it = handed | offered
        handled = (should & took_it) | (~should & ~handed)
        points = df["points"].fillna("").astype(str) if ("points" in df and "key_points" in df) else empty
        covered = pd.Series([_points_with_offer(p, k, t) if p else c
                             for p, k, t, c in zip(points, df.get("key_points", empty), took_it, covered)],
                            index=df.index)
        broken = _flag(df["claims_handoff"] if "claims_handoff" in df else empty) & ~handed
        missed = should & ~took_it
    else:
        handled = handed == should
        broken = said & ~handed
        missed = should & ~handed
    all_points = covered == total
    df["correct"] = all_points & handled & ~unsupported & has_reply
    correct_by_wording = all_points & (said == should) & ~unsupported & has_reply
    presale = df[df["category"] == "pre_sale"]
    ranks = [r["rank"] for r in (searches or [])]
    looked_up = presale["tools"].fillna("").astype(str).map(lambda t: bool(PRODUCT_TOOLS & set(t.split())))
    latency = pd.to_numeric(df["latency_s"], errors="coerce")
    cost = pd.to_numeric(df["cost_usd"], errors="coerce").dropna()
    m = {
        "questions": int(len(df)),
        "reply_accuracy": _mean(df["correct"]),
        "reply_accuracy_by_wording": None if consent else _mean(correct_by_wording),
        "key_point_coverage": float(covered.sum() / total.sum()) if total.sum() else None,
        "escalation_accuracy": _mean(handled),
        "missed_handoffs": int(missed.sum()),
        "unneeded_handoffs": int((~should & handed).sum()),
        "broken_handoff_promises": int(broken.sum()),
        "handoff_when_asked": (_mean(_flag(df.loc[should, "handed_off_when_asked"]))
                               if consent and "handed_off_when_asked" in df and should.any() else None),
        "unneeded_offers": int((~should & offered).sum()) if consent else None,
        "unsupported_rate": _mean(unsupported),
        "presale_looked_up": _mean(looked_up) if len(presale) else None,
        "search_recall_at_6": (sum(1 for r in ranks if r) / len(ranks)) if ranks else None,
        "search_mrr": (sum(1 / r for r in ranks if r) / len(ranks)) if ranks else None,
        "error_rate": _mean(~has_reply),
        "fallback_rate": _mean(df["status"].fillna("").astype(str) == "fallback"),
        "latency_p50_s": _percentile(latency, 50),
        "latency_p95_s": _percentile(latency, 95),
        "avg_input_tokens": _mean(pd.to_numeric(df["input_tokens"], errors="coerce").dropna()),
        "avg_output_tokens": _mean(pd.to_numeric(df["output_tokens"], errors="coerce").dropna()),
        "cost_per_reply_usd": _mean(cost) if len(cost) else None,
    }
    m = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in m.items()}
    by_category = {k: round(float(v), 3) for k, v in df.groupby("category")["correct"].mean().items()}
    return m, by_category, df


# ---------------------------------------------------------------------------
# Running and reporting
# ---------------------------------------------------------------------------

HEADLINE = [("reply_accuracy", "Reply accuracy", "%"), ("escalation_accuracy", "Escalation", "%"),
            ("handoff_when_asked", "Hands off when asked", "%"),
            ("key_point_coverage", "Key points", "%"), ("unsupported_rate", "Unsupported", "%"),
            ("search_recall_at_6", "Search Recall@6", "%"), ("broken_handoff_promises", "Broken promises", "n"),
            ("latency_p50_s", "p50 s", "s"), ("latency_p95_s", "p95 s", "s"), ("cost_per_reply_usd", "$ / reply", "$")]


def _show(value, kind):
    if value is None:
        return "–"
    return {"%": f"{value:.1%}", "s": f"{value:.1f}", "$": f"{value:.5f}"}.get(kind, str(value))


def markdown_table(results):
    head = "| Run | " + " | ".join(label for _, label, _ in HEADLINE) + " |"
    lines = [head, "|" + "---|" * (len(HEADLINE) + 1)]
    for res in results:
        cells = [_show(res["metrics"].get(key), kind) for key, _, kind in HEADLINE]
        criteria = res["setup"].get("criteria", "handoff")
        label = res["setup"]["search_mode"] + ("" if criteria == "handoff" else f", {criteria}")
        lines.append(f"| {res['run']} ({label}) | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _summary(text):
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a") as f:
            f.write(text + "\n\n")


def _log_mlflow(result, run_dir):
    if os.environ.get("GITHUB_ACTIONS"):
        return
    try:
        import mlflow
    except ImportError:
        return
    try:
        mlflow.set_tracking_uri(os.environ.get("MLFLOW_TRACKING_URI") or f"sqlite:///{BACKEND / 'data' / 'mlflow.db'}")
        mlflow.set_experiment("support-agent")
        with mlflow.start_run(run_name=result["run"]):
            mlflow.log_params({k: str(v)[:250] for k, v in result["setup"].items()})
            mlflow.log_metrics({k: v for k, v in result["metrics"].items() if isinstance(v, (int, float))})
            for name in ("replies.csv", "graded.csv", "metrics.json"):
                mlflow.log_artifact(str(run_dir / name))
    except Exception as e:                       # tracking is a convenience; never fail the run for it
        print(f"MLflow logging skipped: {e}")


def run(version="default", data_dir=DEFAULT_DATA, out_dir=DEFAULT_OUT, limit=None, fresh=False,
        judge=None, pause=PAUSE, offer_judge=None):
    data_dir, out_dir = Path(data_dir), Path(out_dir)
    test, facts, files, sources = load_test(data_dir), load_facts(data_dir), listing_files(data_dir), load_sources(data_dir)
    if files is None:
        print(f"No listings found (in {data_dir} or {LOCAL_DATA}): leaving out the "
              f"{int((test['category'] == 'pre_sale').sum())} pre-sale questions, which ask about specific listings.")
        test = test[test["category"] != "pre_sale"].reset_index(drop=True)
    test = (test.head(limit) if limit else test).reset_index(drop=True)
    products, articles = products_from_listings(files), articles_from_facts(facts)
    with agent_sandbox(products, articles) as (sa, db, retrieval, tracing):
        if not sa.ai_ready():
            sys.exit("No AI model is configured: add GEMINI_API_KEY to backend/.env. (Without one the chat "
                     "answers from articles only, and this would measure that instead of the model.)")
        version = sa.prompt_version() if version == "default" else version
        if version not in sa.PROMPT_RULES:
            sys.exit(f"Unknown prompt version {version}; known: {', '.join(sa.PROMPT_RULES)}")
        os.environ["SUPPORT_PROMPT_VERSION"] = version
        criteria = "consent-first" if version in getattr(sa, "CONSENT_FIRST", ()) else "handoff"
        knowledge = [{"title": t, "content": c} for t, c in articles]
        setup = {
            "prompt_version": version,
            "criteria": criteria,
            "prompt_sha": _sha(sa.build_system_prompt(sa.DEFAULT_SETTINGS, knowledge, [], version)    # with the tools:
                               + json.dumps(sa.model_tools(version), sort_keys=True))[:16],             # they're instructions too
            "provider": sa.provider() or "custom", "model": sa.model(),
            "search_mode": "keyword+meaning" if retrieval._load()["vecs"] is not None else "keyword",
            "test_sha": _sha(data_dir / "qa_test_set_v1.csv")[:16],
            "facts_sha": _sha(json.dumps(facts, sort_keys=True))[:16],
            "listings_sha": _sha(files[0])[:16] if files else "none",
            "sources_sha": _sha(data_dir / "presale_sources.csv")[:16] if sources else "none",
            "questions": len(test),
        }
        run_dir = out_dir / version
        run_dir.mkdir(parents=True, exist_ok=True)
        setup_file = run_dir / "setup.json"
        if fresh or not setup_file.exists() or json.loads(setup_file.read_text()) != setup:
            if (run_dir / "replies.csv").exists():
                print("Starting over: the saved replies came from a different setup (or --fresh).")
            for name in ("replies.csv", "graded.csv", "metrics.json"):
                (run_dir / name).unlink(missing_ok=True)
            setup_file.write_text(json.dumps(setup, indent=2))
        prices = tracing.model_prices() if os.environ.get("MODEL_PRICES", "").strip() else _prices(tracing)
        print(f"Answering {len(test)} questions with {setup['model']}, prompt {version}, "
              f"{setup['search_mode']} search")
        replies, asked_again = collect(sa, db, test, run_dir, page_skus(test, sources, products), prices, pause,
                                       tracing._cost, follow_up=criteria == "consent-first")
        graded_file = run_dir / "graded.csv"
        if asked_again and graded_file.exists():          # their old grades were for the failed replies
            old = pd.read_csv(graded_file, dtype={"qid": str})
            old[~old["qid"].isin(asked_again)].to_csv(graded_file, index=False)
        searches = search_check(retrieval, sa._product_brief, sources, products, run_dir)
    judge = judge or make_judge(facts)
    print(f"Grading with {getattr(judge, 'name', 'a custom judge')}")
    if criteria == "consent-first":
        offer_judge = offer_judge or make_offer_judge()
    graded = grade(test, replies, run_dir, judge, pause, offer_judge if criteria == "consent-first" else None)
    metrics, by_category, _ = compute_metrics(test, replies, graded, searches, criteria)
    setup["judge"] = getattr(judge, "name", "custom")
    result = {"run": version, "setup": setup, "metrics": metrics, "by_category": by_category,
              "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "commit": os.environ.get("GITHUB_SHA", "")}
    (run_dir / "metrics.json").write_text(json.dumps(result, indent=2))
    table = markdown_table([result])
    print("\n" + table + "\n\nReply accuracy by category: " + json.dumps(by_category))
    _summary("### Support agent evaluation\n\n" + table)
    _log_mlflow(result, run_dir)
    return result


def _prices(tracing):
    saved = os.environ.get("MODEL_PRICES")
    os.environ["MODEL_PRICES"] = DEFAULT_PRICES
    try:
        return tracing.model_prices()
    finally:
        if saved is None:
            os.environ.pop("MODEL_PRICES", None)
        else:
            os.environ["MODEL_PRICES"] = saved


def compare(out_dir=DEFAULT_OUT):
    results = [json.loads(p.read_text()) for p in sorted(Path(out_dir).glob("*/metrics.json"))]
    if not results:
        sys.exit(f"No finished runs in {out_dir}")
    table = markdown_table(results)
    cats = pd.DataFrame({r["run"]: r["by_category"] for r in results}).round(2)
    print(table + "\n\nReply accuracy by category:\n" + cats.to_string())
    _summary("### Support agent evaluation: all runs\n\n" + table)
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description="Evaluate the live support agent on the test set")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--prompt", default="default", help="prompt version, e.g. support-v4 (default: the site's)")
    r.add_argument("--data", type=Path, default=DEFAULT_DATA)
    r.add_argument("--out", type=Path, default=DEFAULT_OUT)
    r.add_argument("--limit", type=int)
    r.add_argument("--fresh", action="store_true")
    c = sub.add_parser("compare")
    c.add_argument("--out", type=Path, default=DEFAULT_OUT)
    a = ap.parse_args(argv)
    if a.cmd == "run":
        run(a.prompt, a.data, a.out, a.limit, a.fresh)
    else:
        compare(a.out)


if __name__ == "__main__":
    main()
