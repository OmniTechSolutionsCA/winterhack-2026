import asyncio
import json
import logging
import time
from uuid import uuid4

import pytest
from nacl.signing import SigningKey

from decision_card import deals
from decision_card.acp_agents import dispatch, render_text
from decision_card.core import DecisionStore

LISTING = str(uuid4())


@pytest.fixture
def store(tmp_path):
    return DecisionStore(tmp_path / "test.db", signer=SigningKey.generate())


def ask(store, actor, text):
    return dispatch(store, "brief_builder", actor, text)[0]


def test_flow(store):
    invitation = ask(store, "seller", f"sell {LISTING} 15 8 aggressive")
    ident = invitation["id"]
    assert "minimum" not in str(invitation)
    preview = ask(store, "visitor", f"inspect {ident}")
    assert (
        preview["seller"] == "seller"
        and preview["ask"] == 15
        and "minimum" not in preview
    )
    assert ident in render_text("brief_builder", invitation)
    assert ask(store, "seller", f"offer {ident} 6")["error"]
    counter = ask(store, "buyer", f"offer {ident} 5")
    assert counter["price"] == 13
    assert ask(store, "buyer", f"offer {ident} 5") == counter
    assert ask(store, "other", f"offer {ident} 15") == {"error": "not_found"}
    assert ask(store, "buyer", f"offer {ident} 7")["price"] == 12
    assert ask(store, "buyer", f"accept {ident} 13")["error"]
    agreed = ask(
        store, "buyer", json.dumps({"action": "offer", "id": ident, "price": 9})
    )
    assert agreed["price"] == 9
    assert ask(store, "buyer", f"offer {ident} 10")["error"]
    assert ask(store, "other", f"deal {ident}") == {"error": "not_found"}
    saved = ask(
        DecisionStore(store.path, signer=store.signer), "seller", f"deal {ident}"
    )
    assert saved == agreed
    receipt = saved["receipt"]
    assert deals.verify(store.signer.verify_key, receipt)
    receipt["terms"]["credits"] = 1
    assert not deals.verify(store.signer.verify_key, receipt)
    assert ask(store, "buyer", f"complete {ident}")["error"]
    assert ask(store, "seller", f"complete {ident}")["status"] == "completed"


def test_watch_and_retry(store):
    ident = ask(store, "s", f"sell {LISTING} 15 8 firm")["id"]
    assert ask(store, "b", f"offer {ident} 10")["price"] == 15
    assert ask(store, "b", f"accept {ident} 15")["status"] == "agreed"
    now = int(time.time())
    for enabled, price in [(False, 15), (True, 16), (True, 15), (True, 15)]:
        deals.observe(
            store,
            {
                "settings": {"pricing_enabled": enabled},
                "listings": [{"id": LISTING, "price": price}],
            },
            now,
        )
        assert bool(ask(store, "s", f"deal {ident}")["last_observed_match"]) == (
            enabled and price == 15
        )
    sent = []

    async def send(peer, body):
        sent.append((peer, json.loads(body)))
        return len(sent) > 1

    loop = asyncio.new_event_loop()
    for _ in range(3):
        loop.run_until_complete(deals.monitor(store, send, logging.getLogger()))
    loop.close()
    assert [peer for peer, _ in sent] == ["s", "b", "s"]
    assert all(item["receipt"]["terms"]["credits"] == 15 for _, item in sent)


def test_expiry_and_validation(store):
    for terms in ("12 13", "-1 0", "5 0 bad", "2.5 1"):
        assert ask(store, "s", f"sell {LISTING} {terms}")["error"]
    assert ask(
        store,
        "s",
        json.dumps({"action": "sell", "listing": LISTING, "ask": True, "minimum": 0}),
    )["error"]
    ident = deals.handle(store, "s", deals.parse(f"sell {LISTING} 15 8"), now=10)["id"]
    assert (
        deals.handle(store, "b", deals.parse(f"offer {ident} 0"), now=11)["price"] >= 8
    )
    assert (
        deals.handle(store, "b", deals.parse(f"offer {ident} 15"), now=3610)["status"]
        == "expired"
    )


def test_zero_cancel_and_overbid(store):
    for ask_price, bid in [(0, 0), (12, 99)]:
        ident = ask(store, "s", f"sell {LISTING} {ask_price} 0")["id"]
        assert ask(store, "b", f"offer {ident} {bid}")["price"] == ask_price
        assert ask(store, "b", f"cancel {ident}")["status"] == "cancelled"
        assert ask(store, "s", f"complete {ident}")["error"]


def test_riverbit_receipt(store, monkeypatch):
    from decision_card import riverbit

    account = "0x" + "ab" * 20
    monkeypatch.setenv("DEALBROKER_RIVERBIT_ACCOUNT", account)
    ident = ask(store, "seller", f"sell {LISTING} 15 8 aggressive")["id"]
    ask(store, "buyer", f"offer {ident} 5")
    agreed = ask(store, "buyer", f"accept {ident} 13")
    assert agreed["riverbit"] == {"status": "pending"}
    cloid = "0x" + agreed["registry"]["digest"][:32]
    action = {"type": "cancelByCloid", "cancels": [{"asset": 1, "cloid": cloid}]}
    h = "0x" + "cd" * 32
    tx = {"action": action, "user": account, "hash": h, "block": 42}
    body = {"hash": h, "encodedHex": "0x00"}
    replies = {
        "openOrders": [{"oid": 123}],
        "explorerUserHistory": {"txs": []},
        "explorerTxDetails": {"found": True, "blockHeight": 42, "tx": {"signedActions": [tx]}},
        "explorerBlockDetails": {"height": 42, "hash": "block", "txs": [body]},
    }
    monkeypatch.setattr(riverbit, "info", lambda kind, **kw: replies[kind])
    preview = {"preview": True, "would_do": {"account": account}, "action": action}
    monkeypatch.setattr(riverbit.subprocess, "check_output", lambda *a, **kw: json.dumps(preview))
    calls = []
    monkeypatch.setattr(riverbit.subprocess, "run", lambda args, **kw: calls.append(args))
    riverbit.process(store)
    assert not calls
    replies["openOrders"] = []
    riverbit.process(store)
    riverbit.process(store)
    assert calls == [[".data/riverbit/run", "cancel", "BTC", "--cloid", cloid, "--confirm"]]
    replies["explorerUserHistory"]["txs"].append(tx)
    riverbit.process(store)
    assert ask(store, "buyer", f"deal {ident}")["riverbit"]["status"] == "pending"
    body["encodedHex"] = "0x" + cloid.encode().hex()
    riverbit.process(store)
    riverbit.process(store)
    proof = ask(store, "seller", f"deal {ident}")["riverbit"]
    assert proof["tx_hash"] == h and proof["status"] == "verified"
    assert proof["digest"] == agreed["registry"]["digest"]
    assert len(calls) == 1
    with store._connect() as db:
        peers = [peer for peer, msg in db.execute("SELECT peer,body FROM deal_events")
                 if json.loads(msg).get("riverbit") == proof]
    assert sorted(peers) == ["buyer", "seller"]
