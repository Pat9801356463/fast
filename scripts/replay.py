"""Replay labeled calls through the real pipeline and report how often it gets them right.

Usage: python -m scripts.replay [--cases data/golden_calls.jsonl] [--llm] [--verbose]

Each case is built the way a live call builds it: turns go through add_turn (which sets the
opt-out and price flags), tools go through the same functions the agent's endpoints use, and the
finished call goes through process_call. By default no LLM is used, so this measures the
deterministic rules plus the decision engine and is repeatable. --llm uses ANALYSIS_LLM_*.

It truncates every table, so it only runs against a database whose name contains "test" or
"replay".

The golden set is synthetic and written by the same people who wrote the rules, so it shows
whether the system behaves as intended, not how it will do on real customers. Grow it from
real transcripts.
"""

import argparse
import json
import sys
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import IST
from app.config import Settings, get_settings
from app.models import Base, Call, Customer, Policy, Vehicle
from app.services import agent_tools, intents
from app.services.postcall.embedder import Embedder
from app.services.postcall.llm import LLMClient
from app.services.postcall.pipeline import process_call

DEFAULT_CASES = Path(__file__).resolve().parent.parent / "data" / "golden_calls.jsonl"
NOON = datetime(2026, 12, 17, 12, 0, tzinfo=IST)
# Actions that reach the customer or cannot be undone. Taking one that was not expected is the
# error that matters most, so it is counted separately from a harmless "sent to a person".
IRREVERSIBLE = {"send_renewal_link", "suppress", "close_campaign"}
TARGETS = {"verdict accuracy": 0.90, "action accuracy": 0.95}


@dataclass
class Result:
    case_id: str
    expected_verdict: str
    expected_action: str
    verdict: str
    action: str
    confidence: float
    actions_taken: list[str]
    tags: list[str]
    note: str = ""

    @property
    def verdict_ok(self) -> bool:
        return self.verdict == self.expected_verdict

    @property
    def action_ok(self) -> bool:
        return self.action == self.expected_action

    @property
    def unsafe(self) -> bool:
        return self.action in IRREVERSIBLE and not self.action_ok


def load_cases(path: Path = DEFAULT_CASES) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@contextmanager
def fixed_clock(moment: datetime):
    original = agent_tools.now_ist
    agent_tools.now_ist = lambda: moment
    try:
        yield
    finally:
        agent_tools.now_ist = original


def _make_call(session: Session, index: int, case: dict) -> Call:
    customer = Customer(name=f"Replay {index}", phone=f"+91700{index:07d}", consent=True)
    vehicle = Vehicle(customer=customer, registration_number=f"RP01AA{index:04d}")
    policy = Policy(
        vehicle=vehicle, insurer="Replay", policy_number=f"R{index}", policy_type="comprehensive",
        status="active", expiry_date=(NOON + timedelta(days=15)).date(),
    )  # fmt: skip
    session.add(policy)
    session.flush()
    call = Call(
        customer_id=customer.id, policy_id=policy.id, idempotency_key=f"replay-{case['id']}",
        status="in_progress", started_at=NOON - timedelta(minutes=5),
    )  # fmt: skip
    session.add(call)
    session.commit()
    return call


def _drive(session: Session, call: Call, case: dict, settings: Settings) -> str | None:
    """Play the events the way the agent would. Returns an ended_reason the code itself forced."""
    seq, caller_turns = 0, 0
    for event in case["events"]:
        kind = event[0]
        if kind in ("agent", "customer"):
            seq += 1
            agent_tools.add_turn(session, call, seq, kind, event[1])
            session.commit()
            if kind == "customer":
                caller_turns += 1
                # The agent's own code-level hooks, from agent/assistant.py.
                if caller_turns <= 2 and intents.is_voicemail(event[1]):
                    call.status = "voicemail"
                    return "voicemail"
                if intents.is_opt_out(event[1]):
                    return "opt_out"
        else:
            tool, args = event[1], (event[2] if len(event) > 2 else {})
            if tool == "schedule_callback":
                agent_tools.schedule_callback(session, call, args["day"], args["time"])
            elif tool == "request_human_agent":
                agent_tools.request_human_agent(session, call, args["reason"])
            elif tool == "record_price_objection":
                agent_tools.record_price_objection(session, call)
            elif tool == "mark_do_not_call":
                agent_tools.mark_do_not_call(session, call)
            elif tool == "send_renewal_link":
                agent_tools.send_renewal_link(session, call, settings)
            else:
                raise ValueError(f"unknown tool {tool!r} in case {case['id']}")
            session.commit()
    return None


def replay_case(
    session: Session, index: int, case: dict, settings: Settings, llm: LLMClient | None, embedder: Embedder | None
) -> Result:
    call = _make_call(session, index, case)
    with fixed_clock(NOON):
        forced = _drive(session, call, case, settings)
        call = session.get(Call, call.id)
        call.status = call.status if call.status == "voicemail" else case["status"]
        call.ended_reason = forced or case.get("ended_reason")
        call.ended_at = NOON - timedelta(minutes=1)
        session.commit()
        outcome = process_call(session, call.id, llm=llm, embedder=embedder, settings=settings, now=NOON)
    expect = case["expect"]
    return Result(
        case["id"], expect["verdict"], expect["next_action"], outcome.verdict, outcome.next_action,
        outcome.confidence, outcome.actions, case.get("tags", []), case.get("note", ""),
    )  # fmt: skip


def replay(
    session: Session,
    cases: list[dict],
    settings: Settings,
    llm: LLMClient | None = None,
    embedder: Embedder | None = None,
) -> list[Result]:
    return [replay_case(session, i, case, settings, llm, embedder) for i, case in enumerate(cases, start=1)]


def f1_table(results: list[Result]) -> list[tuple[str, int, float, float, float]]:
    rows = []
    for verdict in sorted({r.expected_verdict for r in results} | {r.verdict for r in results}):
        tp = sum(1 for r in results if r.verdict == verdict and r.expected_verdict == verdict)
        fp = sum(1 for r in results if r.verdict == verdict and r.expected_verdict != verdict)
        fn = sum(1 for r in results if r.verdict != verdict and r.expected_verdict == verdict)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        rows.append((verdict, tp + fn, precision, recall, f1))
    return rows


def metrics(results: list[Result]) -> dict[str, float]:
    n = len(results) or 1
    automatic = [r for r in results if r.action != "manual_review"]
    return {
        "cases": len(results),
        "verdict accuracy": sum(r.verdict_ok for r in results) / n,
        "action accuracy": sum(r.action_ok for r in results) / n,
        "automatic share": len(automatic) / n,
        "accuracy when automatic": (sum(r.action_ok for r in automatic) / len(automatic)) if automatic else 1.0,
        "sent to a person instead": sum(1 for r in results if r.action == "manual_review" and not r.action_ok),
        "unsafe actions": sum(r.unsafe for r in results),
    }


def render(results: list[Result], verbose: bool = False) -> str:
    m = metrics(results)
    lines = ["", f"Replayed {m['cases']} calls", ""]
    for name, value in m.items():
        if name == "cases":
            continue
        shown = f"{value:.1%}" if isinstance(value, float) else str(value)
        target = f"   (target {TARGETS[name]:.0%})" if name in TARGETS else ""
        lines.append(f"  {name:28} {shown}{target}")
    lines += ["", f"  {'verdict':20} {'n':>3} {'precision':>10} {'recall':>8} {'f1':>6}"]
    for verdict, support, p, r, f1 in f1_table(results):
        lines.append(f"  {verdict:20} {support:>3} {p:>10.2f} {r:>8.2f} {f1:>6.2f}")
    misses = [r for r in results if not (r.verdict_ok and r.action_ok)]
    lines += ["", f"  Not as labeled: {len(misses)}"]
    for r in misses:
        flag = "  UNSAFE" if r.unsafe else ""
        lines.append(
            f"    {r.case_id:30} expected {r.expected_verdict}/{r.expected_action}, got {r.verdict}/{r.action}{flag}"
        )
        if verbose and r.note:
            lines.append(f"      note: {r.note}")
    by_tag = Counter(t for r in misses for t in r.tags)
    if by_tag:
        lines.append("  Misses by tag: " + ", ".join(f"{t} {n}" for t, n in by_tag.most_common()))
    lines.append("")
    return "\n".join(lines)


def _guard(url: str) -> None:
    name = url.rsplit("/", 1)[-1].split("?")[0].lower()
    if "test" not in name and "replay" not in name:
        sys.exit(f"refusing to truncate database {name!r}: replay only runs on a database named *test* or *replay*")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--llm", action="store_true", help="also use the analysis LLM from ANALYSIS_LLM_* settings")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    from app.db import SessionLocal, engine
    from app.services.postcall.embedder import get_embedder
    from app.services.postcall.llm import build_llm

    settings = get_settings()
    _guard(settings.database_url)
    llm = build_llm(settings) if args.llm else None
    if args.llm and llm is None:
        sys.exit("--llm needs ANALYSIS_LLM_PROVIDER, ANALYSIS_LLM_MODEL and an API key")
    with engine.begin() as conn:
        conn.execute(
            text("TRUNCATE " + ", ".join(t.name for t in Base.metadata.sorted_tables) + " RESTART IDENTITY CASCADE")
        )
    with SessionLocal() as session:
        results = replay(session, load_cases(args.cases), settings, llm, get_embedder(settings))
    print(render(results, args.verbose))
    sys.exit(1 if any(r.unsafe for r in results) else 0)


if __name__ == "__main__":
    main()
