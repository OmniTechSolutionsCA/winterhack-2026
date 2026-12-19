import asyncio
import json
import logging

import pytest
from nacl.signing import SigningKey

from decision_card import deals, proxy
from decision_card.acp_agents import dispatch
from decision_card.core import DecisionStore


@pytest.fixture
def store(tmp_path):
    return DecisionStore(tmp_path / "proxy.db", signer=SigningKey.generate())


def _outbox(store):
    with store._connect() as db:
        return [dict(r) for r in db.execute("SELECT * FROM proxy_outbox ORDER BY seq").fetchall()]


def test_proxy_negotiation_counter_confirm_and_receipt(store, monkeypatch):
    monkeypatch.setenv("DEALBROKER_RIVERBIT_ACCOUNT", "0x" + "ab" * 20)
    started, _ = dispatch(store, "brief_builder", "buyer_agent", "negotiate seller_agent risk-review 8 14 4")
    pid = started["id"]
    assert started["status"] == "awaiting_seller"
    assert "max_budget" not in started
    assert "14" not in started["message"].replace(pid, "")

    msgs = _outbox(store)
    assert len(msgs) == 1 and msgs[0]["peer"] == "seller_agent"
    assert "8 credits" in msgs[0]["body"]
    assert "14" not in msgs[0]["body"].replace(pid, "")

    # Seller counters above max_budget (20 > 14): broker counters up toward budget without leaking 14.
    r1 = proxy.route_reply(store, "seller_agent", f"counter {pid} 20")
    assert r1["status"] == "awaiting_seller"
    assert 8 < r1["offer"] <= 14
    assert "14" not in r1["message"].replace(pid, "")

    # Seller counters within max_budget (13 <= 14): broker asks seller to confirm.
    r2 = proxy.route_reply(store, "seller_agent", "13 credits")
    assert r2["status"] == "confirming" and r2["price"] == 13
    assert f"confirm {pid} 13" in r2["message"]

    # Seller explicitly confirms -> signed receipt created and deal finalized.
    r3 = proxy.route_reply(store, "seller_agent", f"confirm {pid} 13")
    assert r3["status"] == "agreed" and r3["price"] == 13
    deal_id = r3["deal_id"]
    assert deals.verify(store.signer.verify_key, r3["receipt"])

    # Both parties can query the real deal record.
    for actor in ("buyer_agent", "seller_agent"):
        found, _ = dispatch(store, "decision_relay", actor, f"deal {deal_id}")
        assert found["status"] == "agreed" and found["price"] == 13

    # Seller status view must never expose buyer's max_budget.
    seller_view, _ = dispatch(store, "brief_builder", "seller_agent", f"proxy {pid}")
    assert "max_budget" not in seller_view
    buyer_view, _ = dispatch(store, "brief_builder", "buyer_agent", f"proxy {pid}")
    assert buyer_view["max_budget"] == 14 and buyer_view["status"] == "agreed"

    # Riverbit entry queued and both parties notified in deal_events.
    with store._connect() as db:
        peers = sorted(r[0] for r in db.execute("SELECT peer FROM deal_events WHERE deal=?", (deal_id,)))
        rb = db.execute("SELECT deal FROM riverbit WHERE deal=?", (deal_id,)).fetchone()
    assert peers == ["buyer_agent", "seller_agent"]
    assert rb is not None


def test_proxy_direct_accept_on_opening_offer(store):
    started, _ = dispatch(
        store,
        "brief_builder",
        "buyer_a",
        json.dumps({
            "action": "negotiate",
            "seller": "seller_a",
            "service": "One BTC risk summary",
            "opening_offer": 10,
            "max_budget": 12,
        }),
    )
    pid = started["id"]
    res = proxy.route_reply(store, "seller_a", f"accept {pid} 10")
    assert res["status"] == "agreed" and res["price"] == 10
    assert deals.verify(store.signer.verify_key, res["receipt"])


def test_proxy_escalates_ambiguous_reply_and_respects_max_rounds(store):
    started, _ = dispatch(store, "brief_builder", "buyer_b", "negotiate seller_b audit 5 10 2")
    pid = started["id"]
    res = proxy.route_reply(store, "seller_b", "maybe 9 for the basic tier only?")
    assert res["status"] == "escalated"
    buyer_msgs = [m for m in _outbox(store) if m["peer"] == "buyer_b"]
    assert len(buyer_msgs) == 1
    payload = json.loads(buyer_msgs[0]["body"])
    assert payload["event"] == "proxy_update" and payload["status"] == "escalated"

    # Round cap escalation
    started2, _ = dispatch(store, "brief_builder", "buyer_b", "negotiate seller_c audit 5 10 1")
    pid2 = started2["id"]
    res2 = proxy.route_reply(store, "seller_c", f"counter {pid2} 25")
    assert res2["status"] == "escalated"


def test_proxy_decline_cancel_and_command_passthrough(store):
    started, _ = dispatch(store, "brief_builder", "buyer_d", "negotiate seller_d audit 5 10")
    pid = started["id"]
    # Explicit DealBroker command from seller must pass through (return None).
    assert proxy.route_reply(store, "seller_d", "broker") is None
    assert proxy.route_reply(store, "seller_d", "sell other 12 8") is None

    res = proxy.route_reply(store, "seller_d", "no thanks")
    assert res["status"] == "declined"

    started2, _ = dispatch(store, "brief_builder", "buyer_d", "negotiate seller_e audit 5 10")
    pid2 = started2["id"]
    cancelled, _ = dispatch(store, "brief_builder", "buyer_d", f"cancel-proxy {pid2}")
    assert cancelled["status"] == "cancelled"


def test_proxy_outbox_flush_retries_and_clears(store):
    dispatch(store, "brief_builder", "buyer_f", "negotiate seller_f audit 5 10")
    attempts = []

    async def send(peer, body):
        attempts.append(peer)
        return len(attempts) >= 2

    loop = asyncio.new_event_loop()
    try:
        assert loop.run_until_complete(proxy.flush_outbox(store, send, logging.getLogger())) == 0
        assert loop.run_until_complete(proxy.flush_outbox(store, send, logging.getLogger())) == 1
    finally:
        loop.close()
    assert attempts == ["seller_f", "seller_f"]
    assert _outbox(store) == []


def test_first_deal_free_per_seller(store):
    d1, _ = dispatch(store, "brief_builder", "new_seller", "sell report 15 8")
    assert d1["fee"]["fee_status"] == "free_first_deal"
    assert d1["fee"]["fee_credits"] == 0
    assert "First deal is free" in d1["message"]

    # Cancelling the first deal does not consume the free deal.
    dispatch(store, "brief_builder", "new_seller", f"cancel {d1['id']}")
    d2, _ = dispatch(store, "brief_builder", "new_seller", "sell report2 15 8")
    assert d2["fee"]["fee_status"] == "free_first_deal"
    assert d2["fee"]["fee_credits"] == 0

    # Second non-cancelled deal reports the suggested 3-credit seller fee.
    d3, _ = dispatch(store, "brief_builder", "new_seller", "sell report3 15 8")
    assert d3["fee"]["fee_status"] == "standard_fee_due"
    assert d3["fee"]["fee_credits"] == 3

    # A different seller still gets their own first deal free.
    other, _ = dispatch(store, "brief_builder", "second_seller", "sell report4 15 8")
    assert other["fee"]["fee_status"] == "free_first_deal"
    assert other["fee"]["fee_credits"] == 0


def test_multiword_negotiate_and_negotiator_routing(store):
    from decision_card.acp_agents import render_text

    parsed = proxy.parse("negotiate agent1qabc BTC risk review 8 14 5")
    assert parsed == {
        "action": "negotiate",
        "seller": "agent1qabc",
        "service": "BTC risk review",
        "opening_offer": 8,
        "max_budget": 14,
        "max_rounds": 5,
    }
    parsed_no_rounds = proxy.parse("negotiate agent1qabc BTC risk review 8 14")
    assert parsed_no_rounds["service"] == "BTC risk review"
    assert "max_rounds" not in parsed_no_rounds

    help_reply, _ = dispatch(store, "brief_builder", "user_x", "help")
    assert "negotiate" in help_reply["message"] and "First deal is free" in help_reply["message"]

    status_reply, _ = dispatch(
        store, "brief_builder", "user_x", "status abcdefghijklmnopqrstuvwx",
        info={"relay_address": "agent1qrelay"},
    )
    assert "DealBroker Verifier" in status_reply["message"] and "agent1qrelay" in status_reply["message"]

    about, _ = dispatch(store, "brief_builder", "user_x", "hello")
    rendered = render_text("brief_builder", about)
    assert "negotiate" in rendered and "sell risk-review" in rendered and "Approve:" in rendered

    # Exact screenshot case: natural phrasing without offer/budget gives a tailored prompt (no error).
    target = "agent1qtaudjg68nxxsdya7uscl9g244x55w89pm8ja8zgkmtpyk5xn7m4vycu7hk"
    prompt, _ = dispatch(store, "brief_builder", "user_x", f"Negotiate a deal with {target}")
    assert "error" not in prompt and target in prompt["message"] and "risk-review 8 14" in prompt["message"]

    # Natural phrasing with service, opening offer, and max budget parses into a valid negotiate request.
    natural = proxy.parse(f"Negotiate a deal with {target} for risk review, offer 8 max 14")
    assert natural == {
        "action": "negotiate",
        "seller": target,
        "service": "risk review",
        "opening_offer": 8,
        "max_budget": 14,
    }

    # Natural status question (even with typo) returns caller-scoped activity instead of fallback pitch.
    empty_status, _ = dispatch(store, "brief_builder", "new_user", "What is the sstatus of the deal")
    assert "don't have any deals or proxy negotiations yet" in empty_status["message"]

    started, _ = dispatch(store, "brief_builder", "status_buyer", f"negotiate {target} risk-review 8 14")
    active_status, _ = dispatch(store, "brief_builder", "status_buyer", "What is the sstatus of the deal")
    assert started["id"] in active_status["message"] and "awaiting_seller" in active_status["message"]
    # Unrelated user must never see status_buyer's negotiation.
    other_status, _ = dispatch(store, "brief_builder", "other_user", "What is the status of my deal?")
    assert started["id"] not in other_status["message"]


def test_quote_price_check_before_negotiating(store):
    target = "agent1qtaudjg68nxxsdya7uscl9g244x55w89pm8ja8zgkmtpyk5xn7m4vycu7hk"

    # Bare agent ID alone triggers a price check.
    assert proxy.parse(target) == {"action": "quote", "seller": target, "service": "service"}
    # Natural phrasing parses cleanly to action="quote".
    assert proxy.parse(f"check price with {target} for risk review") == {
        "action": "quote", "seller": target, "service": "risk review",
    }
    assert proxy.parse(f"What does {target} charge for risk review?") == {
        "action": "quote", "seller": target, "service": "risk review",
    }

    # 1. Seller with an open DealBroker deal returns exact ask immediately (no outbound message).
    inv, _ = dispatch(store, "brief_builder", "known_seller", "sell risk-review 15 8 aggressive")
    found = proxy.request_quote(
        store, "quote_buyer", {"seller": "known_seller", "service": "risk-review"},
        profile_lookup=lambda _: {"found": False},
    )
    assert found["status"] == "deal_found" and found["ask"] == 15 and found["deal_id"] == inv["id"]
    assert _outbox(store) == []

    # 2. External seller checks public profile hints and queues a read-only inquiry.
    req = proxy.request_quote(
        store, "quote_buyer", {"seller": target, "service": "risk-review"},
        profile_lookup=lambda _: {
            "found": True, "name": "ExternalBot", "status": "active",
            "price_hints": ["12 credits", "$0.25"],
        },
    )
    qid = req["id"]
    assert req["status"] == "awaiting_seller"
    assert req["price_hints"] == ["12 credits", "$0.25"]
    out = _outbox(store)
    assert len(out) == 1 and out[0]["peer"] == target and "price check only" in out[0]["body"]

    # 3. Seller replies with price -> buyer gets suggested negotiate command, no deal signed.
    res = proxy.route_reply(store, target, f"price {qid} 16")
    assert res["status"] == "quoted"
    stat, _ = dispatch(store, "brief_builder", "quote_buyer", f"quote {qid}")
    assert stat["quoted_price"] == 16
    assert stat["suggested_command"] == f"negotiate {target} risk-review 12 16"
    with store._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM deals WHERE seller=?", (target,)).fetchone()[0] == 0

    seller_msgs = lambda: [m for m in _outbox(store) if m["peer"] == target]
    # 4. "negotiate this price" drafts a default 20% discount without pitching yet.
    draft, _ = dispatch(store, "brief_builder", "quote_buyer", "negotiate this price")
    assert draft["status"] == "drafting"
    assert draft["base_price"] == 16 and draft["discount_pct"] == 20 and draft["opening_offer"] == 12
    assert "bigger discount" in draft["message"].lower()
    assert len(seller_msgs()) == 1  # still only the original price-check message

    # 5. "more" bumps discount +10% (30% off 16 -> 11), still not sent.
    more, _ = dispatch(store, "brief_builder", "quote_buyer", "more")
    assert more["status"] == "drafting" and more["discount_pct"] == 30 and more["opening_offer"] == 11
    assert len(seller_msgs()) == 1

    # 6. Custom percentage works too (50% off 16 -> 8).
    custom, _ = dispatch(store, "brief_builder", "quote_buyer", "50%")
    assert custom["status"] == "drafting" and custom["discount_pct"] == 50 and custom["opening_offer"] == 8
    assert len(seller_msgs()) == 1

    # 7. "send it" launches the real proxy negotiation and pitches the seller.
    launched, _ = dispatch(store, "brief_builder", "quote_buyer", "send it")
    assert launched["status"] == "awaiting_seller" and launched["opening_offer"] == 8
    out2 = seller_msgs()
    assert len(out2) == 2 and "8 credits" in out2[-1]["body"]
    assert "16" not in out2[-1]["body"]  # max budget stays private

    # 8. Cancelling a draft works cleanly and sends nothing to the seller.
    req2 = proxy.request_quote(
        store, "cancel_buyer", {"seller": target, "service": "audit"},
        profile_lookup=lambda _: {"found": True, "price_hints": ["20 credits"]},
    )
    assert req2["status"] == "awaiting_seller"
    d2, _ = dispatch(store, "brief_builder", "cancel_buyer", "negotiate this price")
    assert d2["status"] == "drafting" and d2["opening_offer"] == 16  # 20% off 20
    c2, _ = dispatch(store, "brief_builder", "cancel_buyer", "cancel")
    assert c2["status"] == "cancelled"


def test_multi_agent_rfq_ranking_card_and_pick(store):
    s1 = "agent1q" + "a" * 58
    s2 = "agent1q" + "b" * 58
    s3 = "agent1q" + "c" * 58

    # Explicit rfq command and bare 2+ address paste both parse cleanly.
    assert proxy.parse(f"rfq risk review {s1} {s2}") == {
        "action": "rfq", "service": "risk review", "sellers": [s1, s2],
    }
    assert proxy.parse(f"{s1}\n{s2}") == {
        "action": "rfq", "service": "service", "sellers": [s1, s2],
    }
    assert proxy.parse("rfq abc123") == {"action": "rfq_status", "id": "abc123"}
    assert proxy.parse("pick abc123 1") == {"action": "rfq_pick", "id": "abc123", "choice": 1}

    # s1 has an open DealBroker deal at 18 credits; s2 and s3 are external agents.
    dispatch(store, "brief_builder", s1, "sell risk-review 18 10 aggressive")
    rfq = proxy.start_rfq(
        store, "rfq_buyer", {"service": "risk-review", "sellers": [s1, s2, s3]},
        now=100, profile_lookup=lambda _: {"found": True, "status": "active", "price_hints": []},
    )
    rfq_id = rfq["id"]
    assert len(rfq["quotes"]) == 3

    # s2 replies at 15 (10s), s3 replies at 12 (25s) -> ranking should be s3 (12), s2 (15), s1 (18).
    q_by_seller = {e["seller"]: e["quote_id"] for e in rfq["quotes"]}
    proxy.route_reply(store, s2, f"price {q_by_seller[s2]} 15", now=110)
    proxy.route_reply(store, s3, f"price {q_by_seller[s3]} 12", now=125)

    compared = proxy.rfq_status(store, "rfq_buyer", rfq_id, now=130, info={"desk_address": "agent1qdesk"})
    assert [e["seller"] for e in compared["quotes"]] == [s3, s2, s1]
    assert [e["quoted_price"] for e in compared["quotes"]] == [12, 15, 18]
    # Approval Desk card was generated for the comparison.
    assert compared["review_command"].startswith("open ")
    assert compared["decision_id"] and compared["desk_address"] == "agent1qdesk"

    # Picking rank #1 (s3 at 12 credits) drafts a default 20%-off offer (9 credits), nothing sent yet.
    draft = proxy.rfq_pick(store, "rfq_buyer", rfq_id, 1, now=130)
    assert draft["status"] == "drafting" and draft["seller"] == s3
    assert draft["base_price"] == 12 and draft["opening_offer"] == 9 and draft["discount_pct"] == 20

    # Confirming sends the real proxy negotiation to s3.
    launched = proxy.handle_draft_reply(store, "rfq_buyer", "send it", now=135)
    assert launched["status"] == "awaiting_seller" and launched["seller"] == s3 and launched["opening_offer"] == 9


def test_verify_report_and_short_memory_shortcuts(store):
    s1 = "agent1q" + "f" * 58
    s2 = "agent1q" + "g" * 58

    # Create a real agreed deal with a signed receipt.
    inv, _ = dispatch(store, "brief_builder", s1, "sell risk-review 15 8 aggressive")
    deal_id = inv["id"]
    # Before agreement -> no receipt yet.
    pre, _ = dispatch(store, "decision_relay", "judge_visitor", f"verify {deal_id}")
    assert pre["signature_valid"] is False and "no signed receipt" in pre["message"]

    dispatch(store, "brief_builder", "deal_buyer", f"offer {deal_id} 15")
    # Public judge verification succeeds and never reveals seller minimum.
    report, _ = dispatch(store, "decision_relay", "judge_visitor", f"verify {deal_id}")
    assert report["signature_valid"] is True and report["credits"] == 15
    assert "valid" in report["message"] and "minimum" not in report["message"]

    # `show proof` shortcut resolves caller's latest signed deal without an ID.
    proof_short, _ = dispatch(store, "brief_builder", "deal_buyer", "show proof")
    assert proof_short["id"] == deal_id and proof_short["signature_valid"] is True

    # `compare`, `pick 1`, and `cancel it` shortcuts work on latest RFQ/draft.
    rfq = proxy.start_rfq(
        store, "short_buyer", {"service": "audit", "sellers": [s1, s2]},
        profile_lookup=lambda _: {"found": True, "status": "active", "price_hints": ["20 credits"]},
    )
    cmp_res, _ = dispatch(store, "brief_builder", "short_buyer", "compare")
    assert cmp_res["id"] == rfq["id"] and len(cmp_res["quotes"]) == 2
    pick_res, _ = dispatch(store, "brief_builder", "short_buyer", "pick 1")
    assert pick_res["status"] == "drafting" and pick_res["opening_offer"] == 16
    cancel_res, _ = dispatch(store, "brief_builder", "short_buyer", "cancel it")
    assert cancel_res["status"] == "cancelled"
