import json
from uuid import uuid4

import httpx
import pytest
from nacl.signing import SigningKey

from decision_card import deals, crewbase
from decision_card.core import DecisionStore, InvalidRequest


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    store = DecisionStore(tmp_path / "test.db", signer=SigningKey.generate())
    listing = str(uuid4())
    item = dict(id=listing, name="service", type="agent", description="test",
                delivery_url="https://example.org/access", price=15)
    ident = deals.handle(store, "seller", deals.parse(f"sell-crewbase {listing} 15 8"))["id"]
    deals.handle(store, "buyer", deals.parse(f"offer {ident} 9"))
    auth = dict(deal=ident, listing=listing, seller="seller", buyer="buyer", buyer_id=7,
                ask=15, quote=9)
    monkeypatch.setenv("DEALBROKER_CHECKOUT", json.dumps(auth))
    monkeypatch.setenv("CREWBASE_SELLER_TOKEN", "test")
    incoming, writes = [], []

    def api(method, path, body=None):
        if method == "GET" and path.startswith("listings/"):
            return dict(settings={"pricing_enabled": True}, listing=dict(item, is_owner=True))
        if method == "GET":
            return dict(listings=[item], incoming=incoming)
        writes.append((method, path, body))
        if method == "PUT":
            assert body["url"] == item["delivery_url"]
            item["price"] = body["price"]
        else:
            assert path == f"requests/{incoming[-1]['id']}/decision"
            incoming[-1]["status"] = "completed"

    monkeypatch.setattr(crewbase, "api", api)
    req = dict(id=str(uuid4()), listing_id=listing, buyer_id=7, approved_price=9,
               status="pending", reauthorization_required=False, buyer_can_afford=True)
    return store, ident, item, req, incoming, writes


def test_checkout(checkout):
    store, ident, item, req, incoming, writes = checkout
    crewbase.process(store)
    assert item["price"] == 9
    crewbase.process(store)
    for change in [dict(buyer_id=8), dict(approved_price=8), dict(listing_id=str(uuid4())),
                   dict(reauthorization_required=True), dict(buyer_can_afford=False)]:
        incoming[:] = [{**req, **change}]
        crewbase.process(store)
        assert len(writes) == 1
    incoming[:] = [req]
    crewbase.process(store)
    with pytest.raises(InvalidRequest):
        deals.handle(store, "buyer", deals.parse(f"cancel {ident}"))
    for _ in range(5):
        crewbase.process(store)
    assert [w[0] for w in writes] == ["PUT", "POST", "PUT"]
    assert item["price"] == 15
    result = deals.handle(store, "buyer", deals.parse(f"deal {ident}"))
    assert result["status"] == "completed" and result["checkout"]["stage"] == "paid"


def test_restore_after_cancel(checkout):
    store, ident, item, req, incoming, writes = checkout
    crewbase.process(store)
    deals.handle(store, "buyer", deals.parse(f"cancel {ident}"))
    for _ in range(4):
        crewbase.process(store)
    assert item["price"] == 15 and len(writes) == 2


def test_uncertain_approval(checkout, monkeypatch):
    store, ident, item, req, incoming, writes = checkout
    crewbase.process(store)
    crewbase.process(store)
    incoming.append(req)
    original = crewbase.api

    def lost(method, path, body=None):
        if method == "POST":
            writes.append((method, path, body))
            raise httpx.ReadTimeout("unknown")
        return original(method, path, body)

    monkeypatch.setattr(crewbase, "api", lost)
    with pytest.raises(httpx.ReadTimeout):
        crewbase.process(store)
    for _ in range(5):
        crewbase.process(store)
    assert len(writes) == 3 and item["price"] == 15
    assert deals.handle(store, "seller", deals.parse(f"deal {ident}"))["checkout"]["stage"] == "review"


def test_external_buyer(checkout):
    store, ident, item, req, incoming, writes = checkout
    crewbase.process(store)
    crewbase.process(store)
    result = deals.handle(store, "buyer", deals.parse(f"deal {ident}"))

    def handle(request):
        assert request.url.path.startswith("/api/marketplace/listings/" + item["id"])
        if request.method == "GET":
            return httpx.Response(200, json={"settings": {"pricing_enabled": True},
                "listing": dict(item, creator_id=42, is_owner=False, purchased=False, request=None)})
        assert request.url.path.endswith("/requests") and json.loads(request.content) == {"price": 9}
        incoming.append(req)
        return httpx.Response(201)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        def submit(price):
            crewbase.request_access(client, result, store.signer.verify_key, buyer="buyer",
                                    seller="seller", listing=item["id"], creator_id=42, credits=price)
        with pytest.raises(ValueError):
            submit(8)
        item["price"] = 15
        with pytest.raises(ValueError):
            submit(9)
        assert not incoming
        item["price"] = 9
        submit(9)
    for _ in range(4):
        crewbase.process(store)
    assert deals.handle(store, "buyer", deals.parse(f"deal {ident}"))["checkout"]["stage"] == "paid"


def test_escrow_excludes_marketplace(tmp_path, monkeypatch):
    from solders.keypair import Keypair
    from decision_card import registry

    store = DecisionStore(tmp_path / "vault.db", signer=SigningKey.generate())
    buyer, seller = Keypair().pubkey(), Keypair().pubkey()
    route = dict(buyer_wallet=str(buyer), seller_wallet=str(seller), units_per_credit=10)
    listing = str(uuid4())
    invitation = dict(deals.parse(f"sell {listing} 15 8"), escrow=route)
    ident = deals.handle(store, "seller", invitation)["id"]
    assert deals.handle(store, "buyer", deals.parse(f"inspect {ident}"))["escrow"] == route
    bid = deals.parse(f"offer {ident} 9")
    with pytest.raises(InvalidRequest):
        deals.handle(store, "buyer", bid)
    result = deals.handle(store, "buyer", dict(bid, escrow=route))
    with pytest.raises(ValueError):
        registry.escrow_instruction(result["receipt"], store.signer.verify_key, buyer, seller, 91, "fund")
    monkeypatch.setenv("CREWBASE_SELLER_TOKEN", "test")
    monkeypatch.setenv("DEALBROKER_CHECKOUT", json.dumps(dict(
        deal=ident, listing=listing, seller="seller", buyer="buyer", buyer_id=7, ask=15, quote=9)))
    monkeypatch.setattr(crewbase, "api", lambda *args: pytest.fail("Unexpected checkout"))
    crewbase.process(store)
    with pytest.raises(ValueError):
        crewbase.request_access(None, result, store.signer.verify_key, buyer="buyer",
                                seller="seller", listing=listing, creator_id=42, credits=9)
