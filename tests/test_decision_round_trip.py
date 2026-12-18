import asyncio
import json
from dataclasses import fields

from nacl.signing import SigningKey

from decision_card.acp_agents import ROLES, build_agent, dispatch, push_results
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


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def chosen(store, option="B"):
    req, _ = dispatch_json(store, "brief_builder", "caller", **payload())
    d = req["decision_id"]
    dispatch(store, "decision_desk", "reviewer", f"open {d} {req['review_code']}")
    dispatch(store, "decision_desk", "reviewer", f"choose {d} {option}")
    return d


def collector(outcomes):
    sent = []

    async def send(caller, text):
        sent.append((caller, json.loads(text)))
        outcome = outcomes.pop(0) if outcomes else True
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return sent, send


def test_result_is_pushed_once_to_the_caller_only(tmp_path):
    store = DecisionStore(tmp_path / "db", signer=SigningKey.generate())
    dispatch_json(store, "brief_builder", "other-caller", **payload())  # still pending
    d = chosen(store)
    sent, send = collector([])
    assert run(push_results(store, send)) == 1
    assert run(push_results(store, send)) == 0
    [(caller, body)] = sent
    assert caller == "caller"
    assert body["event"] == "decision_result" and body["decision_id"] == d
    assert body["status"] == "selected" and body["selected_option"] == "B"
    assert body["receipt"]["audience"] == "caller"


def test_need_more_info_is_pushed(tmp_path):
    store = DecisionStore(tmp_path / "db")
    chosen(store, "need_more_info")
    sent, send = collector([])
    run(push_results(store, send))
    assert sent[0][1]["status"] == "need_more_info"


def test_failed_push_retries_then_gives_up_and_poll_still_works(tmp_path):
    store = DecisionStore(tmp_path / "db")
    d = chosen(store)
    sent, send = collector([False, RuntimeError("unreachable")] + [False] * 10)
    for _ in range(8):
        run(push_results(store, send))
    assert len(sent) == 5
    assert dispatch_json(store, "decision_relay", "caller", action="get_decision",
                         decision_id=d)[0]["selected_option"] == "B"


def test_store_from_before_push_gains_delivery_columns(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "db")
    db.execute("""CREATE TABLE decisions (decision_id TEXT PRIMARY KEY, caller TEXT NOT NULL,
        intended_reviewer TEXT NOT NULL, reviewer TEXT, review_code_digest TEXT,
        brief TEXT NOT NULL, expires_at INTEGER NOT NULL, choice TEXT)""")
    db.commit()
    db.close()
    store = DecisionStore(tmp_path / "db")
    chosen(store)
    assert len(store.pending_pushes()) == 1


def test_without_a_named_reviewer_the_code_holder_is_bound(tmp_path):
    store = DecisionStore(tmp_path / "db")
    data = {k: v for k, v in payload().items() if k != "reviewer_address"}
    req, _ = dispatch_json(store, "brief_builder", "caller", **data)
    d = req["decision_id"]
    assert req["review_command"] == f"open {d} {req['review_code']}"
    assert dispatch(store, "decision_desk", "anyone", f"open {d} wrong")[0] == {"error": "not_found"}
    assert dispatch(store, "decision_desk", "first", req["review_command"])[0]["question"]
    # The code is spent: a second holder cannot open or choose.
    assert dispatch(store, "decision_desk", "second", req["review_command"])[0] == {"error": "not_found"}
    assert dispatch(store, "decision_desk", "second", f"choose {d} A")[0] == {"error": "not_found"}
    assert dispatch(store, "decision_desk", "first", f"choose {d} A")[0] == {"status": "recorded"}


def test_reusable_route_takes_an_unrelated_question(tmp_path):
    store = DecisionStore(tmp_path / "db")
    req, _ = dispatch_json(
        store, "brief_builder", "release-bot", action="request_decision",
        question="Ship the release today or after the holiday?",
        options=[{"id": "today", "label": "Ship today", "evidence": ["All checks green"]},
                 {"id": "later", "label": "Ship in January"},
                 {"id": "split", "label": "Ship the fix only"}],
    )
    d = req["decision_id"]
    _, card = dispatch(store, "decision_desk", "lead", req["review_command"])
    labels = [c["label"] for c in json.loads(card["card_payload"])["root"]["children"]
              if c["type"] == "button"]
    assert labels == ["Select today", "Select later", "Select split", "Need more info"]
    dispatch(store, "decision_desk", "lead", f"choose {d} split")
    assert dispatch_json(store, "decision_relay", "release-bot", action="get_decision",
                         decision_id=d)[0]["selected_option"] == "split"


def test_new_request_reply_tells_the_caller_where_to_go(tmp_path):
    from decision_card.acp_agents import addresses, public_info
    seeds = {role: f"test seed {role} only" for role in ROLES}
    key = SigningKey.generate()
    info = public_info(seeds, key)
    assert info["desk_address"] == addresses(seeds)["decision_desk"]
    assert info["receipt_verify_key_hex"] == key.verify_key.encode().hex()
    store = DecisionStore(tmp_path / "db")
    req, _ = dispatch(store, "brief_builder", "caller", json.dumps(payload()), info=info)
    assert req["relay_address"] == addresses(seeds)["decision_relay"]


def test_error_replies_cannot_sustain_a_loop():
    from decision_card.acp_agents import ErrorReplies
    replies = ErrorReplies(limit=3, window_seconds=60)
    # Another agent's JSON reply or a pushed result is never answered.
    assert not replies.allow("peer", '{"error": "invalid_request"}')
    assert not replies.allow("peer", '{"event": "decision_result", "status": "selected"}')
    # A person typing prose gets usage help, a bounded number of times.
    assert [replies.allow("peer", "hello?", now=t) for t in (0, 1, 2, 3)] == [True, True, True, False]
    assert replies.allow("peer", "hello?", now=100)
    assert replies.allow("someone-else", '{"action": "nope"}', now=3)


def test_invalid_request_includes_usage(tmp_path):
    store = DecisionStore(tmp_path / "db")
    body, _ = dispatch(store, "decision_desk", "person", "what is this?")
    assert body["error"] == "invalid_request" and "open <decision_id>" in body["usage"]


def test_env_file_is_created_once_and_loaded(tmp_path, monkeypatch):
    from decision_card import config
    env = tmp_path / ".env"
    assert config.init_env(env) and not config.init_env(env)
    first = env.read_text()
    assert env.stat().st_mode & 0o077 == 0
    for role in ROLES:
        monkeypatch.delenv(config.seed_var(role), raising=False)
    monkeypatch.setenv(config.seed_var("brief_builder"), "already set")
    config.load_env(env)
    import os
    assert os.environ[config.seed_var("brief_builder")] == "already set"
    assert len(os.environ[config.seed_var("decision_desk")]) == 64
    assert len(set(config.seeds().values())) == 3 and env.read_text() == first


def test_plain_language_request_and_readable_replies(tmp_path):
    from decision_card.acp_agents import parse_plain_request, render_text
    store = DecisionStore(tmp_path / "db")
    text = "Ship today or after the holiday? Options: Ship today; Ship in January"
    req, _ = dispatch(store, "brief_builder", "person", text,
                      info={"desk_address": "agent1desk", "relay_address": "agent1relay"})
    d = req["decision_id"]
    said = render_text("brief_builder", req)
    assert req["review_command"] in said and "agent1desk" in said and d in said
    opened, card = dispatch(store, "decision_desk", "person", req["review_command"])
    assert opened["options"] == {"A": {"label": "Ship today", "evidence": []},
                                 "B": {"label": "Ship in January", "evidence": []}}
    body, _ = dispatch(store, "decision_relay", "person", f"status {d}")
    assert render_text("decision_relay", body) == f"Decision {d} is pending."
    assert render_text("decision_desk", dispatch(store, "decision_desk", "person", f"choose {d} B")[0]).startswith("Recorded.")
    body, _ = dispatch(store, "decision_relay", "person", f"status {d}")
    assert "selected B" in render_text("decision_relay", body)
    assert [o["label"] for o in parse_plain_request("Pick?\noptions:\n1. Red\n2. Green\n- Blue")["options"]] == ["Red", "Green", "Blue"]
    assert [o["label"] for o in parse_plain_request("Lunch? Options: tacos, ramen")["options"]] == ["tacos", "ramen"]
    assert parse_plain_request("What can you do?") is None
    help_text = render_text("brief_builder", dispatch(store, "brief_builder", "person", "What can you do?")[0])
    assert "Options: Ship today; Ship in January" in help_text


def test_operator_channel_captures_only_replies_from_agents_we_asked(tmp_path):
    store = DecisionStore(tmp_path / "db")
    assert not store.operator_capture(role="brief_builder", peer="closer", text="unsolicited")
    row = store.operator_ask(role="brief_builder", peer="closer", text="Find buyers")
    assert store.operator_outbox("brief_builder") == [(row, "closer", "Find buyers")]
    assert store.operator_outbox("decision_desk") == []
    store.operator_mark_sent(row)
    assert store.operator_outbox("brief_builder") == []
    assert store.operator_capture(role="brief_builder", peer="closer", text="Here are 3 teams")
    assert not store.operator_capture(role="brief_builder", peer="stranger", text="hi")
    assert not store.operator_capture(role="decision_desk", peer="closer", text="hi")
    assert [t for _, t in store.operator_replies(role="brief_builder", peer="closer", after_id=row)] == ["Here are 3 teams"]
    assert not store.operator_capture(role="brief_builder", peer="closer", text="late", window_seconds=-1)


def test_agent_can_learn_what_this_is_and_request_an_approval(tmp_path):
    from decision_card.acp_agents import render_text
    store = DecisionStore(tmp_path / "db")
    about, _ = dispatch(store, "brief_builder", "buyer", "What can you do?")
    assert "error" not in about and "Approve: buy the $40 gift bundle" in render_text("brief_builder", about)
    contract, _ = dispatch_json(store, "brief_builder", "buyer", action="describe")
    assert contract["price"].startswith("free") and "request_approval" in contract["json_requests"]
    req, _ = dispatch(store, "brief_builder", "buyer", "Approve: buy the $40 gift bundle")
    assert req["question"] == "Approve: buy the $40 gift bundle?"
    assert req["options"] == {"approve": "Approve", "reject": "Reject"}
    assert "- approve: Approve" in render_text("brief_builder", req)
    same, _ = dispatch_json(store, "brief_builder", "buyer", action="request_approval",
                            summary="wire $500 to the vendor")
    d = same["decision_id"]
    dispatch(store, "decision_desk", "boss", same["review_command"])
    dispatch(store, "decision_desk", "boss", f"choose {d} reject")
    assert dispatch_json(store, "decision_relay", "buyer", action="get_decision",
                         decision_id=d)[0]["selected_option"] == "reject"
    assert dispatch_json(store, "brief_builder", "buyer", action="request_approval")[0]["error"] == "invalid_request"
