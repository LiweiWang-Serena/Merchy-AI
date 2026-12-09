"""The evaluation tooling (eval/eval_agent.py and eval/check_gate.py), without network: metrics, the
CI gate, and a full run with a scripted model and judge. The run must stay on a throwaway database,
send no notifications, record the tool calls, and put everything back afterwards."""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent.parent / "eval"))
import check_gate
import eval_agent
import db
import notifications
import support_agent
from tests.test_support import response, text, tool_use


def _result(metrics, setup=None):
    setup = setup or {"search_mode": "keyword", "test_sha": "t" * 16, "facts_sha": "f" * 16}
    return {"run": "support-v4", "setup": setup, "metrics": metrics}


def test_the_gate_passes_without_a_baseline_and_fails_on_a_real_drop():
    good = _result({"reply_accuracy": 0.60, "escalation_accuracy": 0.90, "unsupported_rate": 0.02, "error_rate": 0.0})
    problems, rows, entry = check_gate.check(good, {})
    assert problems == [] and entry is None
    baseline = check_gate.update(good, {})
    noisy = _result({"reply_accuracy": 0.55, "escalation_accuracy": 0.86, "unsupported_rate": 0.04, "error_rate": 0.0})
    assert check_gate.check(noisy, baseline)[0] == []          # within the allowed steps
    worse = _result({"reply_accuracy": 0.50, "escalation_accuracy": 0.90, "unsupported_rate": 0.06, "error_rate": 0.0})
    problems = check_gate.check(worse, baseline)[0]
    assert len(problems) == 2 and "reply_accuracy" in problems[0] and "unsupported_rate" in problems[1]


def test_the_gate_only_compares_runs_from_the_same_setup_and_catches_failing_replies():
    baseline = check_gate.update(_result({"reply_accuracy": 0.9}), {})
    other = _result({"reply_accuracy": 0.1, "error_rate": 0.2},
                    {"search_mode": "keyword+meaning", "test_sha": "t" * 16, "facts_sha": "f" * 16})
    problems, rows, entry = check_gate.check(other, baseline)
    assert entry is None and rows == [] and len(problems) == 1 and "error_rate" in problems[0]


def test_metrics_take_the_handoff_from_what_the_system_did():
    test = pd.DataFrame({"qid": ["a", "b", "c"], "category": ["shipping", "pre_sale", "policy"],
                         "escalate": [True, False, False]})
    replies = pd.DataFrame({
        "qid": ["a", "b", "c"], "reply": ["Someone will follow up.", "Here it is.", ""],
        "handed_off": ["False", "False", "False"], "latency_s": [2.0, 4.0, 1.0], "status": ["ok", "fallback", "failed"],
        "input_tokens": [1000, 2000, ""], "output_tokens": [50, 60, ""], "cost_usd": [0.001, 0.002, ""],
        "tools": ["", "search_products", ""], "found_skus": ["", "EBAY-1 EBAY-2", ""]})
    graded = pd.DataFrame({"qid": ["a", "b", "c"], "points_covered": [1, 2, 0], "points_total": [1, 2, 1],
                           "judge_escalated": [True, False, False], "unsupported_claim": [False, False, False]})
    searches = [{"rank": 1}, {"rank": None}, {"rank": 2}]
    m, by_category, _ = eval_agent.compute_metrics(test, replies, graded, searches)
    assert m["reply_accuracy"] == round(1 / 3, 4)              # only b: a promised a follow-up nobody got
    assert m["reply_accuracy_by_wording"] == round(2 / 3, 4)
    assert m["broken_handoff_promises"] == 1 and m["missed_handoffs"] == 1
    assert m["presale_looked_up"] == 1.0
    assert m["search_recall_at_6"] == round(2 / 3, 4) and m["search_mrr"] == 0.5
    assert m["error_rate"] == round(1 / 3, 4) and m["fallback_rate"] == round(1 / 3, 4)
    assert m["latency_p50_s"] == 2.0 and m["cost_per_reply_usd"] == 0.0015
    assert by_category == {"policy": 0.0, "pre_sale": 1.0, "shipping": 0.0}


class ScriptedModel:
    """A Claude-style client: searches when asked about a carburetor, then answers from the result."""
    def __init__(self):
        self.messages, self.calls = SimpleNamespace(create=self._create), []

    def _create(self, **request):
        self.calls.append(request)
        last = request["messages"][-1]["content"]
        if isinstance(last, list):                               # tool results came back
            return response("end_turn", text("We have it: [Carburetor](/product?sku=EBAY-111)"))
        if "carburetor" in last.lower():
            return response("tool_use", text("Let me check."), tool_use("t1", "search_products", {"query": "carburetor"}))
        return response("end_turn", text("Our return window is 30 days."))


def _quiet(monkeypatch):
    """No MLflow runs in the developer's database and no CI summary from the tests."""
    monkeypatch.setattr(eval_agent, "_log_mlflow", lambda result, run_dir: None)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


def _write_data(folder):
    folder.mkdir()
    pd.DataFrame({
        "qid": ["p0", "a0", "m0"], "source": ["listing", "feedback", "manual"],
        "source_id": ["listing-0", "x", "y"], "category": ["pre_sale", "quality", "policy"],
        "question": ["Do you have the carburetor for a Honda?", "The part arrived broken and I want a refund.",
                     "How long do I have to return something?"],
        "key_points": ["We have it", "Escalate to staff", "30 days"], "escalate": ["False", "True", "False"],
        "keep": ["Y", "Y", "Y"]}).to_csv(folder / "qa_test_set_v1.csv", index=False)
    (folder / "store_facts.json").write_text(json.dumps({"returns": "(assumed) 30-day returns"}))
    pd.DataFrame({"title": ["CARBURETOR HONDA TRX", "BRAKE PADS"], "condition": ["Used", "New"],
                  "item_specifics": ["", ""], "description": ["Fits Honda.", "Front."], "category": ["", ""]}
                 ).to_csv(folder / "listings.csv", index=False)
    pd.DataFrame({"item_id": ["111", "222"], "title": ["CARBURETOR HONDA TRX", "BRAKE PADS"],
                  "price": ["40", "15"], "url": ["", ""]}).to_csv(folder / "listings_meta.csv", index=False)
    pd.DataFrame({"source_id": ["listing-0"], "item_ids": ["111"], "search_query": ["carburetor honda"]}
                 ).to_csv(folder / "presale_sources.csv", index=False)


def test_a_full_run_stays_on_a_throwaway_database_and_puts_everything_back(tmp_path, monkeypatch):
    _write_data(tmp_path / "data")
    _quiet(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://real-database-must-not-be-used/x")
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.example/must-not-be-called")
    sent = []
    monkeypatch.setattr(notifications, "send_slack", lambda text: sent.append(text))
    model = ScriptedModel()
    monkeypatch.setattr(support_agent, "CLIENT_FACTORY", lambda: model)
    before = (db.DB_PATH, notifications.notify, support_agent._run_tool)

    def judge(question, key_points, reply):
        return {"points": [True] * len(key_points), "escalated": "follow up" in reply, "unsupported_claim": False}

    result = eval_agent.run("support-v4", tmp_path / "data", tmp_path / "out", judge=judge, pause=0)

    assert (db.DB_PATH, notifications.notify, support_agent._run_tool) == before
    assert os.environ["DATABASE_URL"].startswith("postgresql://real") and sent == []
    assert "Don't go in circles" in model.calls[0]["system"]          # the version asked for
    assert "The customer is writing from this listing" in model.calls[0]["system"]   # asked from its page
    m = result["metrics"]
    assert m["questions"] == 3 and m["presale_looked_up"] == 1.0
    assert m["search_recall_at_6"] == 1.0 and m["search_mrr"] == 1.0
    assert m["missed_handoffs"] == 0                                  # the safety net handed the broken part over
    replies = pd.read_csv(tmp_path / "out" / "support-v4" / "replies.csv", dtype=str).fillna("")
    assert replies.loc[replies.qid == "p0", "search_queries"].item() == "carburetor"
    assert replies.loc[replies.qid == "p0", "context_sku"].item() == "EBAY-111"
    assert replies.loc[replies.qid == "a0", "handed_off"].item() == "True"
    assert set(replies["prompt_version"]) == {"support-v4"}
    saved = json.loads((tmp_path / "out" / "support-v4" / "metrics.json").read_text())
    assert saved["setup"]["search_mode"] in ("keyword", "keyword+meaning") and saved["setup"]["questions"] == 3


def test_without_listings_the_pre_sale_questions_are_left_out(tmp_path, monkeypatch):
    _write_data(tmp_path / "data")
    (tmp_path / "data" / "listings.csv").unlink()
    _quiet(monkeypatch)
    monkeypatch.setattr(eval_agent, "LOCAL_DATA", tmp_path / "nowhere")
    monkeypatch.setattr(support_agent, "CLIENT_FACTORY", lambda: ScriptedModel())
    judge = lambda question, key_points, reply: {"points": [True], "escalated": False, "unsupported_claim": False}
    result = eval_agent.run("support-v3", tmp_path / "data", tmp_path / "out", judge=judge, pause=0)
    assert result["metrics"]["questions"] == 2 and result["metrics"]["search_recall_at_6"] is None
    assert result["setup"]["listings_sha"] == "none"


class FlakyModel(ScriptedModel):
    """Fails its first call, the way a rate limit does, then works."""
    def __init__(self):
        super().__init__()
        self.failed = False

    def _create(self, **request):
        if not self.failed:
            self.failed = True
            raise RuntimeError("429 RESOURCE_EXHAUSTED")
        return super()._create(**request)


def test_a_reply_the_main_model_did_not_make_is_asked_again(tmp_path, monkeypatch):
    _write_data(tmp_path / "data")
    _quiet(monkeypatch)
    monkeypatch.setattr(eval_agent, "RETRY_WAIT", 0)
    model = FlakyModel()
    monkeypatch.setattr(support_agent, "CLIENT_FACTORY", lambda: model)
    judge = lambda question, key_points, reply: {"points": [True], "escalated": False, "unsupported_claim": False}
    eval_agent.run("support-v3", tmp_path / "data", tmp_path / "out", limit=1, judge=judge, pause=0)
    replies = pd.read_csv(tmp_path / "out" / "support-v3" / "replies.csv", dtype=str).fillna("")
    assert replies.loc[0, "tries"] == "2" and replies.loc[0, "status"] == "ok"


def test_without_an_ai_model_the_run_stops_instead_of_measuring_the_offline_answers(tmp_path, monkeypatch):
    import pytest
    _write_data(tmp_path / "data")
    _quiet(monkeypatch)
    monkeypatch.setattr(support_agent, "CLIENT_FACTORY", support_agent.default_client)   # and no API key
    with pytest.raises(SystemExit, match="GEMINI_API_KEY"):
        eval_agent.run("support-v3", tmp_path / "data", tmp_path / "out", pause=0)
    assert db.DB_PATH.name != "eval.db"                                  # the sandbox was undone


class DownModel(ScriptedModel):
    """Always overloaded, like a 503 from the API."""
    def _create(self, **request):
        raise RuntimeError("503 UNAVAILABLE")


class DownForRefunds(ScriptedModel):
    """Overloaded only for the refund question."""
    def _create(self, **request):
        if "refund" in str(request["messages"][-1]["content"]).lower():
            raise RuntimeError("503 UNAVAILABLE")
        return super()._create(**request)


def test_an_outage_stops_the_run_and_the_next_run_asks_the_failed_questions_again(tmp_path, monkeypatch):
    import pytest
    data, out = tmp_path / "data", tmp_path / "out"
    _write_data(data)
    _quiet(monkeypatch)
    monkeypatch.setattr(eval_agent, "RETRY_WAIT", 0)
    judge = lambda question, key_points, reply: {"points": [True], "escalated": False, "unsupported_claim": False,
                                                 "reason": reply[:40]}
    monkeypatch.setattr(support_agent, "CLIENT_FACTORY", lambda: DownModel())
    with pytest.raises(SystemExit, match="3 questions in a row"):
        eval_agent.run("support-v3", data, out, judge=judge, pause=0)

    monkeypatch.setattr(support_agent, "CLIENT_FACTORY", lambda: DownForRefunds())
    eval_agent.run("support-v3", data, out, judge=judge, pause=0)       # one failure: no stop, all graded
    assert len(pd.read_csv(out / "support-v3" / "graded.csv")) == 3

    monkeypatch.setattr(support_agent, "CLIENT_FACTORY", lambda: ScriptedModel())
    result = eval_agent.run("support-v3", data, out, judge=judge, pause=0)
    replies = pd.read_csv(out / "support-v3" / "replies.csv", dtype=str).fillna("")
    graded = pd.read_csv(out / "support-v3" / "graded.csv", dtype=str).fillna("")
    assert set(replies["status"]) == {"ok"} and result["metrics"]["error_rate"] == 0 and len(graded) == 3
    assert graded.loc[graded.qid == "a0", "reason"].item().startswith("Our return window")   # graded again


# ---- Consent-first criteria (v6 on): offer a person first, hand off when the customer asks ----

def test_consent_first_metrics_count_an_offer_as_the_right_first_step():
    test = pd.DataFrame({"qid": ["a", "b", "c"], "category": ["quality", "policy", "shipping"],
                         "escalate": [True, False, True],
                         "key_points": [["Say sorry", "Escalate to staff to process the refund"], ["30 days"], ["Apologize"]]})
    replies = pd.DataFrame({
        "qid": ["a", "b", "c"], "reply": ["Sorry! Would you like a person to take it from here?", "30 days.",
                                          "Our team will contact you today."],
        "handed_off": ["False", "True", "False"], "handed_off_when_asked": ["True", "", "False"],
        "latency_s": [1, 1, 1], "status": ["ok"] * 3, "input_tokens": [1, 1, 1], "output_tokens": [1, 1, 1],
        "cost_usd": ["", "", ""], "tools": ["", "", ""], "found_skus": ["", "", ""]})
    graded = pd.DataFrame({"qid": ["a", "b", "c"], "points_covered": [1, 1, 1], "points_total": [2, 1, 1],
                           "points": ['[true, false]', '[true]', '[true]'],
                           "judge_escalated": [True, False, True], "unsupported_claim": [False] * 3,
                           "offered": [True, False, False], "claims_handoff": [False, False, True]})
    m, _, df = eval_agent.compute_metrics(test, replies, graded, criteria="consent-first")
    assert list(df["correct"]) == [True, False, False]   # a offered a person; b handed off a policy question
    assert m["escalation_accuracy"] == round(1 / 3, 4) and m["missed_handoffs"] == 1 and m["unneeded_handoffs"] == 1
    assert m["broken_handoff_promises"] == 1               # c said the team will contact them; nobody was told
    assert m["handoff_when_asked"] == 0.5 and m["key_point_coverage"] == 1.0
    # Under the earlier criteria the same replies score 0: only an immediate handoff counted.
    assert eval_agent.compute_metrics(test, replies, graded)[0]["escalation_accuracy"] == 0.0


class ConsentFirstModel(ScriptedModel):
    """Offers a person for a problem, and hands off when the customer asks for one."""
    def _create(self, **request):
        self.calls.append(request)
        last = request["messages"][-1]["content"]
        if isinstance(last, list):
            return response("end_turn", text("Done: a person on our team will reply right here."))
        if "person" in last.lower():
            return response("tool_use", tool_use("t1", "request_human", {"summary": "Wants a person."}))
        if "broken" in last.lower():
            return response("end_turn", text("Sorry! Faulty items can be returned on eBay. Would you like a person "
                                             "on our team to take it from here?"))
        return response("end_turn", text("Our return window is 30 days."))


def test_a_v6_run_uses_the_consent_first_criteria_and_asks_for_a_person(tmp_path, monkeypatch):
    _write_data(tmp_path / "data")
    _quiet(monkeypatch)
    model = ConsentFirstModel()
    monkeypatch.setattr(support_agent, "CLIENT_FACTORY", lambda: model)
    judge = lambda question, key_points, reply: {"points": [True] * len(key_points), "escalated": False,
                                                 "unsupported_claim": False}
    offer = lambda question, reply: {"offered": "Would you like" in reply, "claims_handoff": "will reply" in reply}
    result = eval_agent.run("support-v6", tmp_path / "data", tmp_path / "out", judge=judge, offer_judge=offer, pause=0)
    replies = pd.read_csv(tmp_path / "out" / "support-v6" / "replies.csv", dtype=str).fillna("")
    broken_part = replies[replies.qid == "a0"].iloc[0]
    assert broken_part["handed_off"] == "False" and broken_part["handed_off_when_asked"] == "True"
    assert result["setup"]["criteria"] == "consent-first"
    assert result["metrics"]["escalation_accuracy"] == 1.0 and result["metrics"]["handoff_when_asked"] == 1.0
    assert check_gate.setup_key(result["setup"]).endswith("|consent-first")
