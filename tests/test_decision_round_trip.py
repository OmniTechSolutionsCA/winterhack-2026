import json
from dataclasses import fields

from nacl.signing import SigningKey

from decision_card.acp_agents import ROLES, build_agent, dispatch
from decision_card.core import DecisionStore
from decision_card.local_round_trip import run_demo
from decision_card.receipt_demo import Receipt, verify_receipt


def payload():
    return {"action": "request_decision", "reviewer_address": "reviewer",
            "question": "Pick a vendor", "options": [
                {"id": "A", "label": "Option A"}, {"id": "B", "label": "Option B"},
            ]}


def dispatch_json(store, role, actor, **data):
    return dispatch(store, role, actor, json.dumps(data))


def test_demo_uses_all_roles_and_isolates_callers():
    assert run_demo()["caller_b_attempt_on_a"] == "not_found"


def test_only_intended_reviewer_can_pair_even_with_code(tmp_path):
    store = DecisionStore(tmp_path / "db")
    req, _ = dispatch_json(store, "brief_builder", "caller", **payload())
    d, code = req["decision_id"], req["review_code"]
    assert dispatch(store, "decision_desk", "other", f"open {d} {code}")[0] == {"error": "not_found"}
    assert dispatch(store, "decision_desk", "reviewer", f"open {d} wrong")[0] == {"error": "not_found"}
    when_opened, card = dispatch(store, "decision_desk", "reviewer", f"open {d} {code}")
    assert when_opened["question"] == "Pick a vendor"
    assert json.loads(card["card_payload"])["root"]["type"] == "section"
    assert dispatch(store, "decision_desk", "other", f"choose {d} B")[0] == {"error": "not_found"}


def test_repeat_click_is_safe_and_prose_is_not_accepted(tmp_path):
    store = DecisionStore(tmp_path / "db")
    req, _ = dispatch_json(store, "brief_builder", "caller", **payload())
    d = req["decision_id"]
    dispatch(store, "decision_desk", "reviewer", f"open {d} {req['review_code']}")
    assert dispatch(store, "decision_desk", "reviewer", "The user might prefer B")[0]["error"] == "invalid_request"
    assert dispatch(store, "decision_desk", "reviewer", f"choose {d} B")[0] == {"status": "recorded"}
    assert dispatch(store, "decision_desk", "reviewer", f"choose {d} B")[0] == {"status": "already_recorded"}
    assert dispatch(store, "decision_desk", "reviewer", f"choose {d} A")[0] == {"error": "already_finalized"}
    assert dispatch_json(store, "decision_relay", "caller", action="get_decision",
                         decision_id=d)[0]["selected_option"] == "B"


def test_receiver_can_verify_signed_brief(tmp_path):
    key = SigningKey.generate()
    store = DecisionStore(tmp_path / "db", signer=key)
    req, _ = dispatch_json(store, "brief_builder", "caller", **payload())
    d = req["decision_id"]
    dispatch(store, "decision_desk", "reviewer", f"open {d} {req['review_code']}")
    dispatch(store, "decision_desk", "reviewer", f"choose {d} B")
    result, _ = dispatch_json(store, "decision_relay", "caller", action="get_decision", decision_id=d)
    wire = result["receipt"]
    values = {f.name: wire[f.name] for f in fields(Receipt) if f.name != "signature"}
    receipt = Receipt(**values, signature=bytes.fromhex(wire["signature_hex"]))
    assert verify_receipt(key.verify_key, receipt, expected_decision_id=d,
                          expected_audience="caller", brief=result["brief"])


def test_all_three_agents_construct_without_a_network_call(tmp_path):
    store = DecisionStore(tmp_path / "db")
    agents = [build_agent(role, seed=f"test seed {role} only", store=store) for role in ROLES]
    assert len({a.address for a in agents}) == 3
