"""
The assistants as one LangGraph graph.

    message -> route --customer--> support                       (support_agent.chat, prompt v6)
                     --team------> operations --a change--> approval -> apply
                                              --otherwise-> reply

The router goes by channel, not by what a message says: customer messages come from the chat window on the
site, the team's instructions from the signed-in admin page. So a customer message never reaches a tool that
changes data, whatever it says: a prompt injection in the chat has nothing to work with.

The operations agent turns an instruction into one step at a time with LangChain tools. It looks products up
on its own, but every change (a price, a stock count) stops at the approval node: interrupt() pauses the graph,
the checkpointer saves where it stopped, and a person's decision resumes it. Every proposed change is also
written to the ops_actions table with what became of it. The team's recent messages stay in the thread's
state, so the agent can follow up ("which one?" / "the Honda one").

The checkpointer is PostgreSQL when DATABASE_URL points there (one store for every gunicorn worker), else
SQLite next to the app's database, else memory (tests, or without the checkpoint packages).
"""
import csv
import io
import json
import logging
import operator
import os
import sqlite3
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Optional, TypedDict

from langchain_core.tools import tool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

import db
import inventory
import storefront
import support_agent

logger = logging.getLogger("merchy.agents")
MAX_STEPS = 4              # planning steps per instruction: lookups, then one change or a reply
MAX_MESSAGE_CHARS = 1000
HISTORY_SHOWN = 12         # earlier team messages and replies the planner sees


class AgentState(TypedDict, total=False):
    channel: str                                 # "customer" (the chat window), "team" (the admin page) or "file"
    filename: str                                # an uploaded file's name (channel "file")
    skip: list                                   # changes of a batch the person left unticked ("SKU:field")
    message: str
    conversation_id: Optional[str]
    context_sku: Optional[str]
    visitor_id: Optional[str]                    # the chat window's browser id, for memory
    staff: str
    route: str
    reply: str
    result: dict                                 # what support_agent.chat returned
    proposal: Optional[dict]                     # a change waiting for a person's decision
    decision: str
    history: Annotated[list, operator.add]       # the team thread's messages and replies, kept between turns


# ---------------------------------------------------------------------------
# Tools (LangChain). Lookups run on their own; changes run only after approval.
# ---------------------------------------------------------------------------

@tool
def find_products(query: str) -> list:
    """Look products up by words in the title or the SKU. Returns up to 8, each with sku, title, price and stock."""
    items = storefront.product_page(query, 1, 8)["items"][:8]
    return [{"sku": p["sku"], "title": p["title"], "price": p["price"], "stock": p["inventory_qty"]} for p in items]


@tool
def set_price(sku: str, price: float) -> str:
    """Change a product's price in the store, in US dollars. Runs only after a person approves it."""
    price = round(float(price), 2)
    if not 0 < price < 100_000:
        raise ValueError("A price must be more than $0 and under $100,000.")
    conn = db.get_connection()
    try:
        row = conn.execute("SELECT price FROM products WHERE sku = ?", (sku,)).fetchone()
        if not row:
            raise ValueError(f"Unknown SKU: {sku}")
        conn.execute("UPDATE products SET price = ? WHERE sku = ?", (price, sku))
        conn.commit()
    finally:
        conn.close()
    return f"The price of {sku} is now ${price:.2f} (was {_money(row['price'])})."


@tool
def set_stock(sku: str, quantity: int) -> str:
    """Set how many units of a product are in stock. Runs only after a person approves it."""
    quantity = int(quantity)
    if quantity < 0:
        raise ValueError("Stock can't be negative.")
    product = storefront.get_product(sku)
    if not product:
        raise ValueError(f"Unknown SKU: {sku}")
    shown = int(product["inventory_qty"] or 0)
    conn = db.get_connection()
    try:                                         # the stock ledger is the count of record, as in inventory.py
        inventory.ensure_ledger_table(conn)
        on_hand = conn.execute("SELECT COALESCE(SUM(quantity), 0) FROM inventory_movements WHERE sku = ?",
                               (sku,)).fetchone()[0]
        if quantity == on_hand and quantity != shown:      # the ledger agrees already; the shop's count lagged
            conn.execute("UPDATE products SET inventory_qty = ? WHERE sku = ?", (quantity, sku))
            conn.commit()
    finally:
        conn.close()
    if quantity != on_hand:                      # an adjustment in the ledger, like a manual count
        inventory.record_movement(sku, "adjustment", quantity - on_hand, reference="operations assistant",
                                  note="Set from the admin page, approved by the team")
    return f"The stock of {sku} is now {quantity} (was {shown})."


MAX_BATCH = 200          # changes in one batch; more, and the team is asked to narrow it down
MAX_FILE_CHARS = 200_000
TITLE_LIMIT = 80         # eBay's limit for a title: a longer one is flagged in the preview


def _title_matches(text):
    """Products whose title contains the text, in any case, by SKU."""
    pattern = "%" + text.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    conn = db.get_connection()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT sku, title, price, inventory_qty FROM products WHERE LOWER(title) LIKE ? ESCAPE '\\' ORDER BY sku",
            (pattern,))]
    finally:
        conn.close()


@tool
def count_products(text: str) -> dict:
    """Count the products whose title contains this text (any case). Returns the count and up to 5 examples."""
    found = _title_matches(text.strip())
    return {"text": text, "count": len(found), "examples": [f"{p['sku']}: {p['title']}" for p in found[:5]]}


@tool
def rename_products(find: str, replace: str) -> list:
    """Replace text in the title of every product whose title contains it (any case). The team sees every
    product's old and new title first; nothing changes until a person approves."""
    return _rename_changes(find, replace)


def _rename_changes(find, replace):
    pattern, changes = re.compile(re.escape(find), re.I), []
    for p in _title_matches(find):
        new = re.sub(r"\s+", " ", pattern.sub(lambda m: replace, p["title"])).strip()
        if new != p["title"]:
            changes.append(_change(p, "title", p["title"], new))
    return changes


def _change(product, field, old, new):
    """One row of a batch, with a warning the preview shows in red."""
    warning = ""
    if field == "price":
        old_price = float(old) if old is not None else None
        if new < 1:
            warning = "under $1"
        elif old_price and new < old_price / 2:
            warning = "more than half off"
        elif old_price and new > old_price * 2:
            warning = "more than doubles"
    elif field == "stock" and new == 0:
        warning = "out of stock"
    elif field == "title" and len(new) > TITLE_LIMIT:
        warning = f"over {TITLE_LIMIT} characters"
    return {"sku": product["sku"], "title": product["title"], "field": field, "old": old, "new": new,
            "warning": warning}


def _counted(changes):
    """'2 prices, 1 title': how many of each kind of change."""
    parts = []
    for field, one, many in (("price", "price", "prices"), ("stock", "stock count", "stock counts"),
                             ("title", "title", "titles")):
        n = sum(c["field"] == field for c in changes)
        if n:
            parts.append(f"{n} {one if n == 1 else many}")
    return ", ".join(parts)


def change_key(change):
    return f"{change['sku']}:{change['field']}"


READ_TOOLS = {t.name: t for t in (find_products, count_products)}
WRITE_TOOLS = {t.name: t for t in (set_price, set_stock, rename_products)}


def _money(value):
    return "no price" if value is None else f"${float(value):.2f}"


def _tool_text():
    described = []
    for t in (*READ_TOOLS.values(), *WRITE_TOOLS.values()):
        spec = convert_to_openai_tool(t)["function"]
        described.append(json.dumps({"name": spec["name"], "description": spec["description"],
                                     "parameters": spec["parameters"].get("properties", {})}))
    return "\n".join(described)


# ---------------------------------------------------------------------------
# The planner: one step at a time, as JSON. Tests replace PLANNER.
# ---------------------------------------------------------------------------

PLANNER_SYSTEM = """You help the team of {store} run the store from its admin page, one step at a time, with these tools:
{tools}
Rules:
- Use find_products whenever you don't know a product's exact SKU. Never guess a SKU.
- set_price and set_stock change exactly one product and one value. If the instruction is unclear, or matches
  several products, ask one short question instead.
- To change text in many products' titles at once, use rename_products; count_products tells how many titles
  contain a text, so use it when the team asks how many. The team sees every product before anything changes.
- You can't do what these tools don't cover (orders, refunds, eBay listings): say so.
- When the product and the new value are clear, call set_price, set_stock or rename_products right away. The app shows the
  change to the team with Approve and Reject buttons, and nothing changes until they press one, so don't ask
  for approval or confirmation in a reply, and never say a change is done.
Reply with JSON only. A tool call: {{"tool": "<name>", "args": {{...}}}}
A reply to the team: {{"tool": "none", "reply": "<short message>"}}"""


_planner_client = None     # (api key, google-genai Client): kept, because a Client closes its connection
                           # when it is garbage-collected, even in the middle of a request


def _genai():
    """The google-genai module and its types, imported when first needed (tests replace this)."""
    from google import genai
    from google.genai import types
    return genai, types


def _client(key):
    global _planner_client
    if _planner_client is None or _planner_client[0] != key:
        _planner_client = (key, _genai()[0].Client(api_key=key))
    return _planner_client[1]


def gemini_planner(system, steps):
    """One planning step from Gemini, as a dict. Like the support agent: one retry, then the backup model."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise ValueError("The operations assistant needs GEMINI_API_KEY.")
    main = (os.environ.get("OPS_MODEL") or (support_agent.model() if support_agent.provider() == "gemini" else "")
            or support_agent.DEFAULT_GEMINI_MODEL)
    backup = os.environ.get("SUPPORT_FALLBACK_MODEL", "").strip()
    types = _genai()[1]
    for attempt, model in enumerate([main, main] + ([backup] if backup and backup != main else [])):
        try:
            response = _client(key).models.generate_content(
                model=model, contents="\n\n".join(steps),
                config=types.GenerateContentConfig(system_instruction=system, temperature=0,
                                                   response_mime_type="application/json"))
            return json.loads(response.text)
        except Exception as e:
            logger.warning("Operations planner failed (%s, try %d): %s: %s", model, attempt + 1, type(e).__name__, e)
            if attempt == 0:
                time.sleep(1)
    raise ValueError("The AI service didn't answer. Try again in a moment.")


PLANNER = gemini_planner


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------

def route(state):
    channel = state.get("channel")
    return {"route": "operations" if channel == "team" else "check_file" if channel == "file" else "support"}


def support(state):
    result = support_agent.chat(state.get("conversation_id"), state.get("message"), state.get("context_sku"),
                                state.get("visitor_id"))
    return {"result": result, "reply": result.get("reply") or ""}


def operations(state, config):
    message = state["message"]
    steps = list(state.get("history", []))[-HISTORY_SHOWN:] + [f"Team: {message}"]
    system = PLANNER_SYSTEM.format(store=support_agent.get_settings()["store_name"], tools=_tool_text())
    for _ in range(MAX_STEPS):
        step = PLANNER(system, steps)
        name, args = str(step.get("tool", "none")), step.get("args") or {}
        if name in READ_TOOLS:
            try:
                found = READ_TOOLS[name].invoke(args)
            except Exception as e:
                found = {"error": str(e)}
            steps.append(f"Tool {name}({json.dumps(args)}) returned: {json.dumps(found)[:3000]}")
            continue
        if name in WRITE_TOOLS:
            try:
                proposal = _propose(name, args, config["configurable"]["thread_id"], state.get("staff", ""), message)
            except ValueError as e:
                steps.append(f"Tool {name}({json.dumps(args)}) can't be proposed: {e}")
                continue
            return {"proposal": proposal, "reply": proposal["summary"],
                    "history": [f"Team: {message}", f"Assistant: proposed: {proposal['summary']}"]}
        reply = str(step.get("reply") or "I can look products up and change a price or a stock count.").strip()
        return {"proposal": None, "reply": reply, "history": [f"Team: {message}", f"Assistant: {reply}"]}
    reply = "I couldn't work that out. Try naming the product or its SKU."
    return {"proposal": None, "reply": reply, "history": [f"Team: {message}", f"Assistant: {reply}"]}


FILE_COLUMNS = {"sku": "sku", "price": "price", "new price": "price", "new_price": "price",
                "stock": "stock", "quantity": "stock", "qty": "stock", "new stock": "stock",
                "title": "title", "new title": "title", "new_title": "title"}


def read_changes_file(text):
    """The changes a CSV asks for, and every problem with it. Columns: sku, and any of price, stock, title.
    Values already in the store are left out; a file with any problem is sent back whole."""
    reader = csv.DictReader(io.StringIO((text or "").lstrip("\ufeff")))
    columns = {name: FILE_COLUMNS.get((name or "").strip().lower()) for name in (reader.fieldnames or [])}
    if "sku" not in columns.values():
        return [], ["The file needs a 'sku' column."]
    if not {"price", "stock", "title"} & set(columns.values()):
        return [], ["Add at least one column to change: price, stock or title."]
    changes, problems, seen = [], [], set()
    for line, raw in enumerate(reader, start=2):
        row = {columns[k]: (v or "").strip() for k, v in raw.items() if columns.get(k)}
        if not any(row.values()):
            continue
        sku = row.get("sku", "")
        if not sku:
            problems.append(f"Line {line}: no SKU.")
            continue
        if sku in seen:
            problems.append(f"Line {line}: {sku} appears twice.")
            continue
        seen.add(sku)
        product = storefront.get_product(sku)
        if not product:
            problems.append(f"Line {line}: there's no product with SKU {sku}.")
            continue
        if row.get("price"):
            try:
                price = round(float(row["price"].replace("$", "").replace(",", "")), 2)
            except ValueError:
                problems.append(f"Line {line}: '{row['price']}' isn't a price.")
            else:
                if not 0 < price < 100_000:
                    problems.append(f"Line {line}: a price must be more than $0 and under $100,000.")
                elif product["price"] is None or round(float(product["price"]), 2) != price:
                    changes.append(_change(product, "price", product["price"], price))
        if row.get("stock"):
            try:
                stock = float(row["stock"])
                if not stock.is_integer() or stock < 0:
                    raise ValueError
                stock = int(stock)
            except ValueError:
                problems.append(f"Line {line}: stock must be a whole number, 0 or more (got '{row['stock']}').")
            else:
                if stock != int(product["inventory_qty"] or 0):
                    changes.append(_change(product, "stock", int(product["inventory_qty"] or 0), stock))
        if row.get("title"):
            title = re.sub(r"\s+", " ", row["title"]).strip()
            if title != product["title"]:
                changes.append(_change(product, "title", product["title"], title))
        if len(changes) > MAX_BATCH:
            problems.append(f"More than {MAX_BATCH} changes: split the file.")
            break
    return changes, problems


def check_file(state, config):
    name = state.get("filename") or "the file"
    changes, problems = read_changes_file(state["message"])
    proposal, reply = None, ""
    if problems:
        shown = "\n".join(f"- {p}" for p in problems[:10])
        more = f"\n- and {len(problems) - 10} more" if len(problems) > 10 else ""
        reply = f"{name} wasn't applied. Fix these and upload it again:\n{shown}{more}"
    elif not changes:
        reply = f"Nothing to change: every value in {name} is already the store's."
    else:
        try:
            proposal = _batch_proposal(changes, config["configurable"]["thread_id"], state.get("staff", ""),
                                       f"uploaded {name}", f"Apply {name}: {len(changes)} changes ({_counted(changes)}).")
            reply = proposal["summary"]
        except ValueError as e:
            reply = f"{name} wasn't applied: {e}."
    return {"proposal": proposal, "reply": reply, "history": [f"Team: uploaded {name}", f"Assistant: {reply}"]}


def approval(state):
    answer = interrupt({"proposal": state["proposal"]})         # the graph waits here for a person
    decision, skip = (answer.get("decision"), answer.get("skip") or []) if isinstance(answer, dict) else (answer, [])
    return {"decision": "approve" if str(decision).strip().lower() in ("approve", "approved", "yes") else "reject",
            "skip": [str(k) for k in skip]}


def apply(state):
    proposal = state["proposal"]
    if state.get("decision") != "approve":
        _decide(proposal["action_id"], "rejected", "Rejected by the team.")
        reply = f"Cancelled: {proposal['summary']}"
    elif proposal["tool"] == "batch":
        skip = set(state.get("skip") or [])
        chosen = [c for c in proposal["changes"] if change_key(c) not in skip]
        if not chosen:
            _decide(proposal["action_id"], "rejected", "Nothing was selected.")
            reply = "Nothing was selected, so nothing changed."
        else:
            try:
                result = _apply_batch(chosen)
                if skip:
                    result += f" Left out {len(proposal['changes']) - len(chosen)} unticked."
                _decide(proposal["action_id"], "applied", result)
                reply = f"Done. {result}"
            except Exception as e:
                _decide(proposal["action_id"], "failed", f"Nothing was changed: {e}")
                reply = f"That didn't work, so nothing was changed: {e}"
    else:
        try:
            result = WRITE_TOOLS[proposal["tool"]].invoke(proposal["args"])
            _decide(proposal["action_id"], "applied", result)
            reply = f"Done. {result}"
        except Exception as e:
            _decide(proposal["action_id"], "failed", str(e))
            reply = f"That didn't work: {e}"
    return {"proposal": None, "reply": reply, "history": [f"Assistant: {reply}"]}


def build():
    graph = StateGraph(AgentState)
    for name, node in (("route", route), ("support", support), ("operations", operations),
                       ("check_file", check_file), ("approval", approval), ("apply", apply)):
        graph.add_node(name, node)
    graph.add_edge(START, "route")
    # The branch names ("customer", "team", ...) are what the diagram writes on each arrow.
    graph.add_conditional_edges("route", lambda s: {"operations": "team", "check_file": "file upload"}.get(
                                    s["route"], "customer"),
                                {"customer": "support", "team": "operations", "file upload": "check_file"})
    graph.add_edge("support", END)
    graph.add_conditional_edges("operations", lambda s: "change proposed" if s.get("proposal") else "no change",
                                {"change proposed": "approval", "no change": END})
    graph.add_conditional_edges("check_file", lambda s: "changes found" if s.get("proposal") else "no changes",
                                {"changes found": "approval", "no changes": END})
    graph.add_edge("approval", "apply")
    graph.add_edge("apply", END)
    return graph


# ---------------------------------------------------------------------------
# The proposal log (ops_actions)
# ---------------------------------------------------------------------------

def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _propose(name, args, thread_id, staff, instruction):
    """Check a change and describe it, without making it. Raises ValueError for the planner to fix."""
    try:
        args = WRITE_TOOLS[name].args_schema.model_validate(args).model_dump()
    except Exception as e:
        raise ValueError(f"the arguments don't fit: {e}")
    if name == "rename_products":
        find, new = str(args["find"]).strip(), str(args["replace"])
        if not find:
            raise ValueError("say which text in the titles to replace")
        changes = _rename_changes(find, new)
        if not changes:
            raise ValueError(f"no product title contains '{find}'; check it with count_products")
        return _batch_proposal(changes, thread_id, staff, instruction,
                               f"Rename {len(changes)} products: '{find}' becomes '{new}' in their titles.")
    product = storefront.get_product(str(args["sku"]))
    if not product:
        raise ValueError(f"there's no product with SKU {args['sku']}; look it up with find_products")
    if name == "set_price":
        if not 0 < float(args["price"]) < 100_000:
            raise ValueError("a price must be more than $0 and under $100,000")
        summary = (f"Change the price of {product['title']} ({product['sku']}) from {_money(product['price'])} "
                   f"to ${float(args['price']):.2f}.")
    else:
        if int(args["quantity"]) < 0:
            raise ValueError("stock can't be negative")
        summary = (f"Set the stock of {product['title']} ({product['sku']}) from {int(product['inventory_qty'] or 0)} "
                   f"to {int(args['quantity'])}.")
    conn = db.get_connection()
    try:
        action_id = db.insert_returning_id(
            conn, "INSERT INTO ops_actions (thread_id, staff, instruction, tool, args_json, summary, status, created_at) "
                  "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
            (thread_id, staff or None, instruction[:500], name, json.dumps(args), summary, _now()))
        conn.commit()
    finally:
        conn.close()
    return {"action_id": action_id, "tool": name, "args": args, "summary": summary, "sku": product["sku"]}


def _batch_proposal(changes, thread_id, staff, instruction, summary):
    """Many changes for one decision: logged as one action, applied together or not at all."""
    if len(changes) > MAX_BATCH:
        raise ValueError(f"that's {len(changes)} changes, more than {MAX_BATCH} at once; narrow it down")
    empty = [c["sku"] for c in changes if c["field"] == "title" and not str(c["new"]).strip()]
    if empty:
        raise ValueError(f"that would leave {len(empty)} titles empty (for example {empty[0]})")
    conn = db.get_connection()
    try:
        action_id = db.insert_returning_id(
            conn, "INSERT INTO ops_actions (thread_id, staff, instruction, tool, args_json, summary, status, created_at) "
                  "VALUES (?, ?, ?, 'batch', ?, ?, 'pending', ?)",
            (thread_id, staff or None, instruction[:500], json.dumps({"changes": changes}), summary, _now()))
        conn.commit()
    finally:
        conn.close()
    return {"action_id": action_id, "tool": "batch", "args": {"changes": len(changes)}, "summary": summary,
            "changes": changes}


def _apply_batch(changes):
    """Every change in one transaction: if one fails, none is kept."""
    conn = db.get_connection()
    try:
        for c in changes:
            if not conn.execute("SELECT 1 FROM products WHERE sku = ?", (c["sku"],)).fetchone():
                raise ValueError(f"{c['sku']} is no longer in the store")
            if c["field"] == "price":
                conn.execute("UPDATE products SET price = ? WHERE sku = ?", (float(c["new"]), c["sku"]))
            elif c["field"] == "title":
                conn.execute("UPDATE products SET title = ? WHERE sku = ?", (str(c["new"]), c["sku"]))
            else:
                target = int(c["new"])
                on_hand = conn.execute("SELECT COALESCE(SUM(quantity), 0) FROM inventory_movements WHERE sku = ?",
                                       (c["sku"],)).fetchone()[0]
                if target != on_hand:                    # an adjustment in the stock ledger, as for one product
                    inventory.record_movement(c["sku"], "adjustment", target - on_hand, reference="operations batch",
                                              note="Approved by the team", conn=conn)
                else:
                    conn.execute("UPDATE products SET inventory_qty = ? WHERE sku = ?", (target, c["sku"]))
        conn.commit()
    finally:
        conn.close()                                     # without the commit, closing undoes everything
    return f"Changed {len(changes)}: {_counted(changes)}."


def _decide(action_id, status, result):
    conn = db.get_connection()
    try:
        conn.execute("UPDATE ops_actions SET status = ?, result = ?, decided_at = ? WHERE id = ?",
                     (status, str(result)[:500], _now(), action_id))
        conn.commit()
    finally:
        conn.close()


def recent_actions(limit=20):
    conn = db.get_connection()
    try:
        rows = conn.execute("SELECT id, thread_id, staff, instruction, tool, summary, status, result, created_at, "
                            "decided_at FROM ops_actions ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Compiled graphs and the entry points the app calls
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_customer_graph = None
_team_graph = None
_closers = []              # connections the current checkpointer holds, closed by reset()


def make_checkpointer():
    """Where paused team threads are saved. Built per process (gunicorn forks after loading the app)."""
    url = os.environ.get("DATABASE_URL", "")
    if url.startswith("postgres"):
        try:
            from langgraph.checkpoint.postgres import PostgresSaver
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
        except ImportError:
            logger.warning("langgraph-checkpoint-postgres isn't installed: team threads are kept in memory")
        else:
            # A small pool whose connections are checked before use, so a database restart doesn't break
            # approvals. If the database can't be reached, say so: falling back to memory would make
            # approvals fail whenever the decision lands on the other gunicorn worker.
            pool = ConnectionPool(url, min_size=1, max_size=4, open=True, check=ConnectionPool.check_connection,
                                  kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
            saver = PostgresSaver(pool)
            try:
                saver.setup()
            except Exception as e:
                pool.close()
                raise ValueError(f"The operations assistant can't reach its database: {type(e).__name__}")
            _closers.append(pool.close)
            return saver
    else:
        try:
            from langgraph.checkpoint.sqlite import SqliteSaver
        except ImportError:
            logger.warning("langgraph-checkpoint-sqlite isn't installed: team threads are kept in memory")
        else:
            conn = sqlite3.connect(str(Path(db.DB_PATH).with_name("agent_checkpoints.db")), check_same_thread=False)
            saver = SqliteSaver(conn)
            saver.setup()
            _closers.append(conn.close)
            return saver
    from langgraph.checkpoint.memory import InMemorySaver
    return InMemorySaver()


def customer_graph():
    global _customer_graph
    with _lock:
        if _customer_graph is None:
            _customer_graph = build().compile()            # customer chat keeps its own history in the database
        return _customer_graph


def team_graph():
    global _team_graph
    with _lock:
        if _team_graph is None:
            _team_graph = build().compile(checkpointer=make_checkpointer())
        return _team_graph


def reset():
    """Forget the compiled graphs (tests, or after the database changes)."""
    global _customer_graph, _team_graph
    with _lock:
        _customer_graph = _team_graph = None
        while _closers:
            try:
                _closers.pop()()
            except Exception:
                pass


def customer_message(conversation_id, message, context_sku=None, visitor_id=None):
    """A message from the chat window: through the router to the support agent."""
    state = customer_graph().invoke({"channel": "customer", "message": message, "conversation_id": conversation_id,
                                     "context_sku": context_sku, "visitor_id": visitor_id})
    return state["result"]


def _run(graph, payload, config):
    """Runs the graph and returns the nodes it went through, in order, and its state afterwards."""
    path = []
    for chunk in graph.stream(payload, config, stream_mode="updates"):
        path += [name for name in chunk if name != "__interrupt__"]
    return path, graph.get_state(config)


def team_message(message, thread_id=None, staff=""):
    """An instruction from the admin page. A change comes back as `pending`, waiting for decide()."""
    message = (message or "").strip()
    if not message:
        raise ValueError("Write an instruction first.")
    if len(message) > MAX_MESSAGE_CHARS:
        raise ValueError(f"Keep it under {MAX_MESSAGE_CHARS} characters.")
    thread_id = thread_id or uuid.uuid4().hex
    config = {"configurable": {"thread_id": thread_id}}
    graph = team_graph()
    if graph.get_state(config).next:
        raise ValueError("A change is waiting for your decision. Approve or reject it first.")
    path, state = _run(graph, {"channel": "team", "message": message, "staff": staff}, config)
    waiting = list(state.next)                    # ["approval"] while a change waits for a person
    return {"thread_id": thread_id, "reply": state.values.get("reply", ""),
            "pending": state.values.get("proposal") if waiting else None, "path": path, "waiting_at": waiting}


def upload_file(text, filename="", thread_id=None, staff=""):
    """A CSV of changes from the admin page: checked, then shown for approval like any change."""
    if not (text or "").strip():
        raise ValueError("The file is empty.")
    if len(text) > MAX_FILE_CHARS:
        raise ValueError("The file is too large: split it into smaller files.")
    thread_id = thread_id or uuid.uuid4().hex
    config = {"configurable": {"thread_id": thread_id}}
    graph = team_graph()
    if graph.get_state(config).next:
        raise ValueError("A change is waiting for your decision. Approve or reject it first.")
    path, state = _run(graph, {"channel": "file", "message": text, "filename": (filename or "the file")[:120],
                               "staff": staff}, config)
    waiting = list(state.next)
    return {"thread_id": thread_id, "reply": state.values.get("reply", ""),
            "pending": state.values.get("proposal") if waiting else None, "path": path, "waiting_at": waiting}


def decide(thread_id, decision, skip=None):
    """A person approves or rejects the change their thread is waiting on; for a batch, `skip` lists the
    changes they left unticked ("SKU:field")."""
    if decision not in ("approve", "reject"):
        raise ValueError("Decide with approve or reject.")
    config = {"configurable": {"thread_id": str(thread_id or "")}}
    graph = team_graph()
    if not graph.get_state(config).next:
        raise ValueError("Nothing is waiting for a decision there; it may have been decided already.")
    path, state = _run(graph, Command(resume={"decision": decision, "skip": list(skip or [])}), config)
    return {"thread_id": thread_id, "reply": state.values.get("reply", ""), "pending": None,
            "path": path, "waiting_at": list(state.next)}


# How the admin page shows each node: a plain label, and who decides there (an AI agent, a person, or code).
FLOW_NODES = {
    "__start__": ("A message comes in", "io"),
    "route": ("Route by channel<br/><i>chat window, admin page or uploaded file</i>", "code"),
    "support": ("<b>Support agent</b><br/>replies to customers<br/>"
                "<i>tools: search_products, get_product,<br/>check_order, request_human</i>", "agent"),
    "operations": ("<b>Operations agent</b><br/>carries out the team's instructions<br/>"
                   "<i>tools: find_products, count_products,<br/>set_price, set_stock, rename_products</i>", "agent"),
    "check_file": ("Check the uploaded file<br/><i>SKUs exist, values are valid</i>", "code"),
    "approval": ("<b>Staff approval</b><br/><i>Approve or Reject</i>", "human"),
    "apply": ("Apply or cancel the change", "code"),
    "__end__": ("Reply", "io"),
}
FLOW_STYLES = {
    "agent": "fill:#f3f3f1,stroke:#000000,stroke-width:2px,color:#000000",
    "human": "fill:#fff3d6,stroke:#b07d1f,stroke-width:2px,color:#4a3510",
    "code": "fill:#f3f3f3,stroke:#9a9a9a,color:#333333",
    "io": "fill:#ffffff,stroke:#9a9a9a,color:#333333",
}


def flow_mermaid():
    """The graph as a Mermaid flowchart for the admin page. The nodes and arrows are read from the compiled
    graph (dotted arrows are branches, labelled with the branch's name); FLOW_NODES only says how to show
    them. Node ids stay the graph's own names, which the page's animation looks for."""
    drawn = build().compile().get_graph()
    kind = {node: FLOW_NODES.get(node, (node, "code"))[1] for node in drawn.nodes}
    lines = ["flowchart TD"]
    for node in drawn.nodes:
        label = FLOW_NODES.get(node, (node, "code"))[0].replace('"', "'")
        lines.append(f'    {node}(["{label}"])' if kind[node] == "io" else f'    {node}("{label}")')
    for edge in drawn.edges:
        arrow = "-.->" if edge.conditional else "-->"
        lines.append(f"    {edge.source} {arrow}{f'|{edge.data}|' if edge.data else ''} {edge.target}")
    for name, style in FLOW_STYLES.items():
        lines.append(f"    classDef {name} {style}")
        members = [node for node in drawn.nodes if kind[node] == name]
        if members:
            lines.append(f"    class {','.join(members)} {name}")
    return "\n".join(lines)
