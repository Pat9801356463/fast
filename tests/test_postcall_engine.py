import pytest

from app.models import INTENTS, NEXT_ACTIONS, VERDICTS
from app.services.postcall.engine import Facts, decide
from app.services.postcall.schema import Extraction, Merged, Source


def facts(**kw) -> Facts:
    base = dict(
        status="completed", ended_reason="done", customer_turns=3, do_not_call=False, callback_by_tool=False,
        human_by_tool=False, link_confirmed=False, price_flag=False,
    )  # fmt: skip
    return Facts(**{**base, **kw})


def merged(conf=0.95, origin="rules+llm", **signals) -> Merged:
    ex = Extraction(**signals)
    names = [k for k, v in signals.items() if v not in (False, None, "unclear") and not k.startswith("callback_d")]
    return Merged(ex, {n: Source(origin, conf) for n in names})


def test_do_not_call_beats_everything():
    d = decide(facts(do_not_call=True, status="voicemail"), merged(already_renewed=True))
    assert (d.verdict, d.next_action, d.confidence) == ("do_not_call", "suppress", 1.0)


@pytest.mark.parametrize("status", ["no_answer", "failed", "voicemail"])
def test_unanswered_calls_are_unreachable(status):
    d = decide(facts(status=status), None)
    assert (d.verdict, d.next_action) == ("unreachable", "retry_if_permitted")


def test_a_call_where_the_customer_never_spoke_is_unreachable():
    assert decide(facts(customer_turns=0), None).verdict == "unreachable"


def test_wrong_person_goes_to_a_human():
    d = decide(facts(ended_reason="wrong_person"), merged(interest="yes"))
    assert (d.verdict, d.next_action) == ("wrong_person", "manual_review")


# The order is the policy: the most consequential and least reversible signal wins.
@pytest.mark.parametrize(
    ("signals", "extra", "verdict", "action"),
    [
        (dict(opt_out=True, already_renewed=True), dict(), "do_not_call", "suppress"),
        (
            dict(already_renewed=True, wants_human=True, price_objection=True),
            dict(),
            "renewal_claimed",
            "verify_renewal",
        ),
        (
            dict(wants_human=True, price_objection=True, callback_requested=True),
            dict(),
            "human_required",
            "assign_agent",
        ),
        (
            dict(price_objection=True, callback_requested=True, interest="yes"),
            dict(),
            "price_concern",
            "agent_followup",
        ),
        (dict(callback_requested=True, interest="yes"), dict(), "callback_requested", "schedule_callback"),
        (dict(interest="yes"), dict(), "interested", "agent_followup"),
        (dict(interest="yes"), dict(link_confirmed=True), "interested", "send_renewal_link"),
        (dict(interest="no"), dict(), "not_interested", "close_campaign"),
        (dict(), dict(), "unknown", "manual_review"),
    ],
)
def test_priority_order(signals, extra, verdict, action):
    d = decide(facts(**extra), merged(**signals))
    assert (d.verdict, d.next_action) == (verdict, action)


def test_interest_alone_never_sends_a_link():
    assert decide(facts(link_confirmed=False), merged(interest="yes")).next_action != "send_renewal_link"


def test_interested_but_unhappy_with_the_price_keeps_the_intent_to_renew():
    d = decide(facts(price_flag=True), merged(interest="yes"))
    assert (d.intent, d.verdict) == ("renew", "price_concern")


def test_price_settled_by_asking_for_the_link_is_not_open():
    d = decide(facts(link_confirmed=True, price_flag=False), merged(price_objection=True, interest="yes"))
    assert (d.verdict, d.next_action) == ("interested", "send_renewal_link")


def test_price_flag_still_blocks_the_link_when_unsettled():
    d = decide(facts(link_confirmed=True, price_flag=True), merged(interest="yes"))
    assert d.verdict == "price_concern"


def test_agent_price_escalation_is_not_a_request_for_a_person():
    assert decide(facts(price_flag=True, human_by_tool=False), None).verdict == "price_concern"


def test_tool_saved_callback_is_full_confidence():
    d = decide(facts(callback_by_tool=True), None)
    assert (d.verdict, d.confidence) == ("callback_requested", 1.0)


def test_low_confidence_becomes_manual_review_but_keeps_the_guess():
    d = decide(facts(), merged(conf=0.5, origin="conflict", interest="yes"), min_confidence=0.7)
    assert (d.verdict, d.next_action) == ("interested", "manual_review")
    assert d.reason.endswith("low_confidence")


def test_threshold_is_configurable():
    m = merged(conf=0.8, origin="rules", interest="no")
    assert decide(facts(), m, min_confidence=0.7).next_action == "close_campaign"
    assert decide(facts(), m, min_confidence=0.9).next_action == "manual_review"


def test_conflicting_signals_with_nothing_else_go_to_review():
    m = merged(interest="unclear")
    m.conflicts.append("interest")
    d = decide(facts(), m)
    assert (d.reason, d.next_action) == ("signals_conflict", "manual_review")


def test_an_opt_out_only_the_llm_claimed_is_never_acted_on():
    # do-not-call cannot be undone through the API, so a model's word alone is not enough
    d = decide(facts(), merged(origin="llm", conf=0.85, opt_out=True))
    assert (d.verdict, d.next_action, d.reason) == ("unknown", "manual_review", "possible_opt_out")


def test_an_opt_out_the_rules_saw_suppresses():
    d = decide(facts(), merged(origin="rules", conf=0.8, opt_out=True))
    assert (d.verdict, d.next_action) == ("do_not_call", "suppress")


def test_suppress_is_never_downgraded_by_a_low_threshold_gate():
    d = decide(facts(), merged(origin="rules", conf=0.5, opt_out=True), min_confidence=0.99)
    assert d.next_action == "suppress"


def test_prompt_injection_goes_to_a_person_whatever_else_was_said():
    d = decide(facts(suspicious=True), merged(interest="yes"))
    assert (d.verdict, d.next_action, d.reason) == ("unknown", "manual_review", "possible_prompt_injection")


def test_injection_cannot_override_a_recorded_opt_out():
    assert decide(facts(suspicious=True, do_not_call=True), None).next_action == "suppress"


def test_every_decision_fits_the_database_vocabulary():
    for signals in (dict(), dict(interest="yes"), dict(interest="no"), dict(wants_human=True), dict(opt_out=True)):
        for extra in (dict(), dict(link_confirmed=True), dict(status="voicemail"), dict(do_not_call=True)):
            d = decide(facts(**extra), merged(**signals))
            assert d.intent in INTENTS and d.verdict in VERDICTS and d.next_action in NEXT_ACTIONS
