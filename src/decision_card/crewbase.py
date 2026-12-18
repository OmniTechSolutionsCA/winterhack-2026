"""Opt-in seller checkout. Buyer consent always comes from Crewbase itself."""
import json
import os
import time
from contextlib import closing
from uuid import UUID

import httpx

BASE = "https://hackathons.crewbasecollective.com/api/marketplace/"


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS checkout(
        deal TEXT PRIMARY KEY, listing TEXT UNIQUE, buyer_id INTEGER,
        stage TEXT, request_id TEXT, updated INTEGER)""")


def api(method, path, body=None):
    response = httpx.request(method, BASE + path, json=body, timeout=8,
                             headers={"Authorization": "Bearer " + os.environ["CREWBASE_SELLER_TOKEN"]})
    response.raise_for_status()
    return response.json() if method == "GET" else None


def set_price(item, price):
    body = {key: item[key] for key in ("name", "description", "type")}
    body.update(url=item["delivery_url"], price=price)
    if not all(isinstance(value, str) and value for key, value in body.items() if key != "price"):
        raise ValueError("Incomplete owner listing")
    api("PUT", "listings/" + str(UUID(item["id"])), body)


def process(store):
    """Single relay worker. Persist intent before writes. Never retry a payment."""
    from .deals import notify, verify

    if not os.getenv("CREWBASE_SELLER_TOKEN"):
        return
    # An operator pins one specific deal and the independently checked identities.
    auth = json.loads(os.getenv("DEALBROKER_CHECKOUT", "{}"))
    with closing(store._connect()) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if auth:
                row = db.execute("SELECT * FROM deals WHERE id=?", (auth["deal"],)).fetchone()
                if (row and row["marketplace"] == "crewbase" and row["state"] == "agreed" and row["expires"] > time.time()
                        and type(auth["buyer_id"]) is int and auth["buyer_id"] > 0
                        and all(row[k] == auth[k] for k in ("seller", "buyer", "listing", "ask", "quote"))
                        and "escrow" not in json.loads(row["receipt"])["terms"]
                        and verify(store.signer.verify_key, json.loads(row["receipt"]))):
                    db.execute("""INSERT OR IGNORE INTO checkout VALUES (?,?,?,'ready',NULL,0)""",
                               (row["id"], row["listing"], auth["buyer_id"]))
            r = db.execute("""SELECT d.*,c.stage,c.request_id,c.buyer_id FROM checkout c
                JOIN deals d ON d.id=c.deal WHERE d.marketplace='crewbase' AND c.stage NOT IN ('paid','stopped','review')
                ORDER BY c.updated LIMIT 1""").fetchone()
            if not r:
                return
            db.execute("UPDATE checkout SET updated=? WHERE deal=?", (time.time_ns(), r["id"]))

        def advance(stage, message=None, request=None):
            with db:
                changed = db.execute("""UPDATE checkout SET stage=?, request_id=COALESCE(?,request_id),
                    listing=CASE WHEN ? IN ('paid','stopped') THEN NULL ELSE listing END
                    WHERE deal=? AND stage=?""", (stage, request, stage, r["id"], r["stage"])).rowcount
                if not changed:
                    return False
                if stage == "paid":
                    db.execute("UPDATE deals SET state='completed' WHERE id=?", (r["id"],))
                if message:
                    for peer in (r["seller"], r["buyer"]):
                        notify(db, r, peer, message)
                return True

        mine = api("GET", "me")
        item = next((x for x in mine["listings"] if x["id"] == r["listing"]), None)
        if item is None or type(item.get("price")) is not int:
            raise ValueError("Owned listing unavailable")
        stage, price = r["stage"], item["price"]
        active = (r["state"] == "agreed" and r["expires"] > time.time()
                  and auth.get("deal") == r["id"] and auth.get("buyer_id") == r["buyer_id"]
                  and all(auth.get(k) == r[k] for k in ("seller", "buyer", "listing", "ask", "quote")))
        if stage in ("restore", "settled", "uncertain"):
            if price == r["quote"] and price != r["ask"]:
                set_price(item, r["ask"])
                return
            if price != r["ask"] or stage == "uncertain":
                advance("review", "Check Crewbase payment and price manually before any further action.")
            elif stage == "settled":
                advance("paid", "Crewbase reports payment completed. Original listing price confirmed.")
            else:
                advance("stopped", "Automated checkout stopped. Original price confirmed.")
            return
        incoming = [x for x in mine["incoming"] if x.get("listing_id") == r["listing"]
                    and x.get("buyer_id") == r["buyer_id"] and x.get("approved_price") == r["quote"]]
        if stage == "approving":
            paid = any(str(x["id"]) == r["request_id"] and x["status"] == "completed" for x in incoming)
            advance("settled" if paid else "uncertain")
            return
        if not active:
            advance("stopped" if stage == "ready" else "restore")
            return
        public = api("GET", "listings/" + str(UUID(r["listing"])))
        if (public["settings"]["pricing_enabled"] is not True
                or public["listing"]["id"] != r["listing"]
                or public["listing"]["is_owner"] is not True
                or public["listing"]["price"] != price):
            advance("stopped" if stage == "ready" else "restore")
            return
        if stage == "ready":
            # Require a fresh request after authorization and exclude pre-existing purchases.
            if price != r["ask"] or any(
                x["status"] in ("pending", "completed") and x.get("buyer_id") == r["buyer_id"]
                and x.get("listing_id") == r["listing"] for x in mine["incoming"]
            ):
                advance("stopped", "Check the original price and existing Crewbase requests.")
                return
            if advance("pricing") and price != r["quote"]:
                set_price(item, r["quote"])
            return
        if price != r["quote"]:
            advance("restore")
            return
        if stage == "pricing":
            advance("waiting", f"Request access on Crewbase at {price} credits. Approval transfers credits.")
            return
        pending = [x for x in incoming if x["status"] == "pending"]
        if len(pending) != 1:
            return
        req = pending[0]
        if req.get("reauthorization_required") is not False or req.get("buyer_can_afford") is not True:
            return
        request = str(req["id"]) if type(req["id"]) is int and req["id"] > 0 else str(UUID(str(req["id"])))
        # Serialize the final cancellation check with claiming the payment attempt.
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT state,expires FROM deals WHERE id=?", (r["id"],)).fetchone()
        if current["state"] != "agreed" or current["expires"] <= time.time():
            db.rollback()
            return
        if advance("approving", request=request):
            api("POST", f"requests/{request}/decision", {"decision": "approved"})


def request_access(client, result, key, *, buyer, seller, listing, creator_id, credits):
    """Run on the buyer's host after a fresh, authenticated deal lookup."""
    from .deals import verify

    receipt = result["receipt"]
    terms = receipt["terms"]
    if (terms.get("marketplace", "crewbase") != "crewbase" or "escrow" in terms or not verify(key, receipt) or terms["status"] != "agreed" or
            result["status"] != "agreed" or terms["id"] != result["id"] or
            (terms["buyer"], terms["seller"], terms["listing"], terms["credits"]) !=
            (buyer, seller, listing, credits) or type(credits) is not int or credits < 0):
        raise ValueError("Agreement does not match buyer authorization")
    url = BASE + "listings/" + str(UUID(listing))
    view = client.get(url).raise_for_status().json()
    item = view["listing"]
    if (view["settings"]["pricing_enabled"] is not True or item["id"] != listing
            or item["creator_id"] != creator_id or item["price"] != credits
            or item["is_owner"] or item["purchased"] or item["request"] is not None
            or terms["expires"] <= time.time()):
        raise ValueError("Listing, price, expiry or existing purchase prevents checkout")
    client.post(url + "/requests", json={"price": credits}).raise_for_status()


def main():
    import argparse
    from pathlib import Path
    from nacl.signing import VerifyKey

    parser = argparse.ArgumentParser(description="Request Crewbase access at the exact approved price")
    parser.add_argument("result", type=Path, help="Fresh JSON deal reply from Verifier")
    for field in ("buyer", "seller", "listing", "key"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--creator-id", type=int, required=True)
    parser.add_argument("--credits", type=int, required=True)
    parser.add_argument("--authorize-purchase", action="store_true", required=True)
    args = parser.parse_args()
    with httpx.Client(headers={"Authorization": "Bearer " + os.environ["CREWBASE_BUYER_TOKEN"]},
                      timeout=8) as client:
        request_access(client, json.loads(args.result.read_text()), VerifyKey(bytes.fromhex(args.key)),
                       buyer=args.buyer, seller=args.seller, listing=args.listing,
                       creator_id=args.creator_id, credits=args.credits)
    print("Request submitted. Check Crewbase for seller approval and delivery.")


if __name__ == "__main__":
    main()
