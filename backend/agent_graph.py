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
import json
import logging
import operator
import os
import sqlite3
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
    channel: str                                 # "customer" (the chat window) or "team" (the admin page)
    message: str
    conversation_id: Optional[str]
    context_sku: Optional[str]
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


READ_TOOLS = {t.name: t for t in (find_products,)}
WRITE_TOOLS = {t.name: t for t in (set_price, set_stock)}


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
- A change (set_price or set_stock) is for exactly one product and one value. If the instruction is unclear, or
  matches several products, ask one short question instead.
- You can't do what these tools don't cover (orders, refunds, eBay listings): say so.
- When the product and the new value are clear, call set_price or set_stock right away. The app shows the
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
    return {"route": "operations" if state.get("channel") == "team" else "support"}


def support(state):
    result = support_agent.chat(state.get("conversation_id"), state.get("message"), state.get("context_sku"))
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


def approval(state):
    decision = interrupt({"proposal": state["proposal"]})       # the graph waits here for a person
    return {"decision": "approve" if str(decision).strip().lower() in ("approve", "approved", "yes") else "reject"}


def apply(state):
    proposal = state["proposal"]
    if state.get("decision") != "approve":
        _decide(proposal["action_id"], "rejected", "Rejected by the team.")
        reply = f"Cancelled: {proposal['summary']}"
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
                       ("approval", approval), ("apply", apply)):
        graph.add_node(name, node)
    graph.add_edge(START, "route")
    # The branch names ("customer", "team", ...) are what the diagram writes on each arrow.
    graph.add_conditional_edges("route", lambda s: "team" if s["route"] == "operations" else "customer",
                                {"customer": "support", "team": "operations"})
    graph.add_edge("support", END)
    graph.add_conditional_edges("operations", lambda s: "change proposed" if s.get("proposal") else "no change",
                                {"change proposed": "approval", "no change": END})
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


def customer_message(conversation_id, message, context_sku=None):
    """A message from the chat window: through the router to the support agent."""
    state = customer_graph().invoke({"channel": "customer", "message": message,
                                     "conversation_id": conversation_id, "context_sku": context_sku})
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


def decide(thread_id, decision):
    """A person approves or rejects the change their thread is waiting on."""
    if decision not in ("approve", "reject"):
        raise ValueError("Decide with approve or reject.")
    config = {"configurable": {"thread_id": str(thread_id or "")}}
    graph = team_graph()
    if not graph.get_state(config).next:
        raise ValueError("Nothing is waiting for a decision there; it may have been decided already.")
    path, state = _run(graph, Command(resume=decision), config)
    return {"thread_id": thread_id, "reply": state.values.get("reply", ""), "pending": None,
            "path": path, "waiting_at": list(state.next)}


# How the admin page shows each node: a plain label, and who decides there (an AI agent, a person, or code).
FLOW_NODES = {
    "__start__": ("A message comes in", "io"),
    "route": ("Route by channel<br/><i>chat window or admin page</i>", "code"),
    "support": ("<b>Support agent</b><br/>replies to customers<br/>"
                "<i>tools: search_products, get_product,<br/>check_order, request_human</i>", "agent"),
    "operations": ("<b>Operations agent</b><br/>carries out the team's instructions<br/>"
                   "<i>tools: find_products, set_price, set_stock</i>", "agent"),
    "approval": ("<b>Staff approval</b><br/><i>Approve or Reject</i>", "human"),
    "apply": ("Apply or cancel the change", "code"),
    "__end__": ("Reply", "io"),
}
FLOW_STYLES = {
    "agent": "fill:#e8f0fb,stroke:#2f5d8a,stroke-width:2px,color:#16324f",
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
