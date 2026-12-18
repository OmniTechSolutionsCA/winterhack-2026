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
    assert "14" not in started["message"]

    msgs = _outbox(store)
    assert len(msgs) == 1 and msgs[0]["peer"] == "seller_agent"
    assert "8 credits" in msgs[0]["body"]
    assert "14" not in msgs[0]["body"]

    # Seller counters above max_budget (20 > 14): broker counters up toward budget without leaking 14.
    r1 = proxy.route_reply(store, "seller_agent", f"counter {pid} 20")
    assert r1["status"] == "awaiting_seller"
    assert 8 < r1["offer"] <= 14
    assert "14" not in r1["message"]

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
