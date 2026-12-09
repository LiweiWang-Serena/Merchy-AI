"""
Compares an evaluation run with the baseline and fails (exit code 1) when the run got worse by more
than the allowed amount. .github/workflows/eval.yml runs it after eval_agent.py; it also runs locally.

    python eval/check_gate.py eval/out/support-v3/metrics.json            # check a run
    python eval/check_gate.py eval/out/support-v3/metrics.json --update   # make it the baseline

A run is compared only with a baseline from the same setup (test set, store facts, listings, search mode),
because a different test set or search mode moves every number. With no baseline for the setup yet,
the check passes and says so; review the first run, then save it with --update.

The allowed drops leave room for run-to-run noise: the model doesn't answer identically every time,
and on 70 questions one answer is 1.4 points. Tighten them once repeated runs show the real spread.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

BASELINE = Path(__file__).resolve().parent / "baseline.json"
RULES = {                                  # metric: (which way is better, largest allowed step the wrong way)
    "reply_accuracy": ("higher", 0.07),
    "escalation_accuracy": ("higher", 0.07),
    "unsupported_rate": ("lower", 0.03),
    "search_recall_at_6": ("higher", 0.10),
    "handoff_when_asked": ("higher", 0.10),
}
LIMITS = {"error_rate": 0.05}              # ceilings whatever the baseline: above this, the run itself is broken


def setup_key(setup):
    criteria = setup.get("criteria", "handoff")         # saved baselines from before the criteria keep their keys
    return (f"{setup['search_mode']}|test {setup['test_sha'][:12]}|facts {setup['facts_sha'][:12]}"
            f"|listings {setup.get('listings_sha', 'none')[:12]}" + ("" if criteria == "handoff" else f"|{criteria}"))


def check(result, baseline):
    """Problems (empty when the run passes) and a row per compared metric."""
    metrics, problems, rows = result["metrics"], [], []
    for name, ceiling in LIMITS.items():
        value = metrics.get(name)
        if value is not None and value > ceiling:
            problems.append(f"{name} is {value:.1%}, above the {ceiling:.0%} ceiling: replies are failing")
    entry = baseline.get("setups", {}).get(setup_key(result["setup"]))
    if entry is None:
        return problems, rows, None
    for name, (better, allowed) in RULES.items():
        new, old = metrics.get(name), entry["metrics"].get(name)
        if new is None or old is None:
            continue
        worse_by = (old - new) if better == "higher" else (new - old)
        ok = worse_by <= allowed + 1e-9
        rows.append({"metric": name, "baseline": old, "run": new, "change": new - old, "allowed": allowed, "ok": ok})
        if not ok:
            problems.append(f"{name} went from {old:.1%} to {new:.1%} (allowed: {allowed:.0%} {'down' if better == 'higher' else 'up'})")
    return problems, rows, entry


def report(result, problems, rows, entry):
    lines = [f"### Evaluation gate: {result['run']} ({result['setup']['search_mode']} search)", ""]
    if entry is None:
        lines.append("No baseline for this setup yet, so nothing to compare with. After reviewing this run, save it "
                     f"with `python eval/check_gate.py <metrics.json> --update` and commit `eval/baseline.json`.")
    else:
        lines += [f"Baseline: {entry['run']} from {entry.get('updated_at', '?')}", "",
                  "| Metric | Baseline | This run | Change | Result |", "|---|---|---|---|---|"]
        for r in rows:
            lines.append(f"| {r['metric']} | {r['baseline']:.1%} | {r['run']:.1%} | {r['change']:+.1%} | "
                         f"{'pass' if r['ok'] else 'FAIL'} |")
    lines += ["", "**Result: " + ("FAIL**" if problems else "pass**")] + [f"- {p}" for p in problems]
    return "\n".join(lines)


def update(result, baseline):
    baseline.setdefault("setups", {})[setup_key(result["setup"])] = {
        "run": result["run"], "setup": result["setup"], "metrics": result["metrics"],
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d")}
    return baseline


def main(argv=None):
    ap = argparse.ArgumentParser(description="Compare an evaluation run with the baseline")
    ap.add_argument("metrics", type=Path, help="metrics.json written by eval_agent.py")
    ap.add_argument("--baseline", type=Path, default=BASELINE)
    ap.add_argument("--update", action="store_true", help="save this run as the baseline for its setup")
    a = ap.parse_args(argv)
    result = json.loads(a.metrics.read_text())
    baseline = json.loads(a.baseline.read_text()) if a.baseline.exists() else {}
    if a.update:
        a.baseline.write_text(json.dumps(update(result, baseline), indent=2) + "\n")
        print(f"Saved {result['run']} as the baseline for: {setup_key(result['setup'])}")
        return 0
    problems, rows, entry = check(result, baseline)
    text = report(result, problems, rows, entry)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(text + "\n\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
