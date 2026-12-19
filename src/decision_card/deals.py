"""Private, single-buyer negotiations. Crewbase checkout requires explicit seller configuration."""

import asyncio
import subprocess
import json
import secrets
import time
from contextlib import closing
from uuid import UUID

import httpx
from nacl.exceptions import BadSignatureError

from .core import InvalidRequest, NotFound, _actor

CATALOG = "https://hackathons.crewbasecollective.com/api/marketplace/catalog"
HELP = (
    "Live testnet check: risk BTC 3. Seller: sell <service-name> <ask> <minimum> [firm|balanced|aggressive]. "
    "Privately share the invitation with one buyer. Buyer: inspect <deal-id>, offer <deal-id> <credits>, "
    "then raise your offer or accept <deal-id> <quoted-price>. "
    "Proxy buyer (external seller): negotiate <seller-address> <service> <opening-offer> <max-budget> [max-rounds]. "
    "Both: deal <deal-id> or cancel <deal-id>; proxy <id> or cancel-proxy <id>. Seller: complete <deal-id> after sale. "
    "First deal is free for sellers; suggested seller fee is 3 credits after (manual). Buyer participation is free. "
    "Keep the same agent address. Both parties get signed terms and, once verified, a Riverbit testnet fingerprint link. Standalone agreements do not move funds. For optional Crewbase listings use sell-crewbase <listing-uuid> <ask> <minimum>."
)
SELLER_FEE_CREDITS = 3
FIELDS = {
    "inspect": ("id",),
    "sell": ("listing", "ask", "minimum", "strategy"),
    "offer": ("id", "price"),
    "accept": ("id", "price"),
    "deal": ("id",),
    "cancel": ("id",),
    "complete": ("id",),
    "broker": (),
}


def parse(text):
    words = text.split()
    if words and words[0].lower() == "sell-crewbase":
        return {**parse("sell " + " ".join(words[1:])), "marketplace": "crewbase"}
    if not words or words[0].lower() not in FIELDS:
        return None
    action = words[0].lower()
    args = words[1:]
    if action == "sell" and len(args) == 3:
        args.append("balanced")
    if len(args) != len(FIELDS[action]):
        raise InvalidRequest(HELP)
    data = dict(zip(FIELDS[action], args))
    for key in ("price", "minimum", "ask"):
        if (
            key in data
            and data[key].isascii()
            and data[key].isdigit()
            and len(data[key]) <= 9
        ):
            data[key] = int(data[key])
    return {"action": action, **data}


def signed_bytes(terms):
    return (
        b"dealbroker/v1\0"
        + json.dumps(terms, sort_keys=True, separators=(",", ":")).encode()
    )


def verify(key, receipt):
    """Check authenticity with a pinned VerifyKey. Check status separately for expiry."""
    try:
        key.verify(signed_bytes(receipt["terms"]), bytes.fromhex(receipt["signature"]))
        return True
    except (BadSignatureError, KeyError, ValueError, TypeError):
        return False


def initialize(db):
    from . import crewbase, proxy
    crewbase.initialize(db)
    proxy.initialize(db)
    db.execute("""CREATE TABLE IF NOT EXISTS escrow_options(
        deal TEXT PRIMARY KEY, terms TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS riverbit(
        deal TEXT PRIMARY KEY, account TEXT, sent INTEGER DEFAULT 0,
        checked REAL DEFAULT 0, proof TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS deals(
        id TEXT PRIMARY KEY, listing TEXT, seller TEXT, buyer TEXT, ask INTEGER,
        minimum INTEGER, strategy TEXT, bid INTEGER, quote INTEGER, state TEXT,
        expires INTEGER, receipt TEXT, observed INTEGER)""")
    # Older invitations were all Crewbase listings unless explicitly escrowed.
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    if "marketplace" not in {c[1] for c in db.execute("PRAGMA table_info(deals)")}:
        db.execute("ALTER TABLE deals ADD COLUMN marketplace TEXT NOT NULL DEFAULT 'standalone'")
        db.execute("UPDATE deals SET marketplace='crewbase' WHERE id NOT IN (SELECT deal FROM escrow_options)")
    db.execute("""CREATE TABLE IF NOT EXISTS deal_events(
        seq INTEGER PRIMARY KEY, deal TEXT, peer TEXT, body TEXT, attempts INTEGER DEFAULT 0)""")


def fee_info(db, seller, exclude_deal=None):
    """Advisory fee tier per seller address. Does not block or debit balances."""
    if exclude_deal:
        row = db.execute(
            "SELECT COUNT(*) FROM deals WHERE seller=? AND state!='cancelled' AND id!=?",
            (seller, exclude_deal),
        ).fetchone()
    else:
        row = db.execute(
            "SELECT COUNT(*) FROM deals WHERE seller=? AND state!='cancelled'",
            (seller,),
        ).fetchone()
    prior = row[0] if row else 0
    if prior == 0:
        return {
            "fee_credits": 0,
            "fee_status": "free_first_deal",
            "fee_note": "First deal is free.",
        }
    return {
        "fee_credits": SELLER_FEE_CREDITS,
        "fee_status": "standard_fee_due",
        "fee_note": f"Suggested seller fee: {SELLER_FEE_CREDITS} credits (manual). First deal was free.",
    }


def notify(db, row, peer, message, proof=None):
    body = {
        "event": "deal_update",
        "id": row["id"],
        "message": message,
        "listing": row["listing"],
        "marketplace": row["marketplace"],
        "expires": row["expires"],
    }
    if proof:
        body["riverbit"] = proof
    if row["receipt"]:
        body["receipt"] = json.loads(row["receipt"])
    db.execute(
        "INSERT INTO deal_events(deal,peer,body) VALUES (?,?,?)",
        (row["id"], peer, json.dumps(body)),
    )


def handle(store, actor, data, now=None):
    _actor(actor)
    action = data["action"]
    if action == "broker":
        return {"message": HELP}
    if not store.signer:
        raise InvalidRequest("Broker requires a configured signing key.")
    data = dict(data)
    escrow = data.pop("escrow", None)
    if escrow is not None:
        from solders.pubkey import Pubkey
        if (action not in ("sell", "offer", "accept") or not isinstance(escrow, dict)
                or set(escrow) != {"buyer_wallet", "seller_wallet", "units_per_credit"}
                or type(escrow["units_per_credit"]) is not int
                or not 1 <= escrow["units_per_credit"] <= 1_000_000_000
                or escrow["buyer_wallet"] == escrow["seller_wallet"]):
            raise InvalidRequest("Invalid escrow terms.")
        try:
            for field in ("buyer_wallet", "seller_wallet"):
                if not Pubkey.from_string(escrow[field]).is_on_curve():
                    raise ValueError()
        except (ValueError, TypeError):
            raise InvalidRequest("Invalid wallet address.") from None
    if action == "sell":
        data.setdefault("strategy", "balanced")
        marketplace = data.pop("marketplace", "standalone")
        if marketplace not in ("standalone", "crewbase") or (escrow and marketplace == "crewbase"):
            raise InvalidRequest("Choose standalone or crewbase. Escrow is separate from Crewbase.")
    if set(data) != {"action", *FIELDS[action]}:
        raise InvalidRequest(HELP)
    for key in ("ask", "minimum", "price"):
        if key in data and (
            type(data[key]) is not int or not 0 <= data[key] <= 999999999
        ):
            raise InvalidRequest("Use nonnegative whole credits up to 999999999.")
    with closing(store._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = int(time.time()) if now is None else now
        if action == "sell":
            listing = data["listing"]
            if (not isinstance(listing, str) or not listing.strip() or len(listing) > 256
                    or not listing.isprintable()):
                raise InvalidRequest("Supply a service description of 1–256 printable characters.")
            listing = listing.strip()
            if marketplace == "crewbase":
                try:
                    listing = str(UUID(listing))
                except ValueError:
                    raise InvalidRequest("Crewbase requires a listing UUID.") from None
            if data["minimum"] > data["ask"] or data["strategy"] not in (
                "firm",
                "balanced",
                "aggressive",
            ):
                raise InvalidRequest(HELP)
            ident = secrets.token_hex(16)
            fee = fee_info(db, actor)
            db.execute(
                """INSERT INTO deals(id,listing,seller,ask,minimum,strategy,quote,state,expires,marketplace)
                          VALUES(?,?,?,?,?,?,?,'open',?,?)""",
                (
                    ident,
                    listing,
                    actor,
                    data["ask"],
                    data["minimum"],
                    data["strategy"],
                    data["ask"],
                    now + 3600,
                    marketplace,
                ),
            )
            if escrow:
                db.execute("INSERT INTO escrow_options VALUES (?,?)", (ident, json.dumps(escrow)))
            return {
                "id": ident,
                "status": "open",
                "marketplace": marketplace,
                "listing": listing,
                "expires": now + 3600,
                "fee": fee,
                "message": f"Ask {data['ask']} credits. {fee['fee_note']} Share privately with one buyer: "
                f"inspect {ident} then offer {ident} <credits>. Expires in one hour.",
            }
        ident = data["id"]
        if not isinstance(ident, str):
            raise NotFound()

        def read():
            return db.execute("SELECT * FROM deals WHERE id=?", (ident,)).fetchone()

        r = read()
        option = db.execute("SELECT terms FROM escrow_options WHERE deal=?", (ident,)).fetchone()
        expected = json.loads(option["terms"]) if option else None
        if action == "inspect":
            if not r or r["state"] != "open" or r["expires"] <= now:
                raise NotFound()
            return {
                "listing": r["listing"],
                "marketplace": r["marketplace"],
                **({"escrow": expected} if expected else {}),
                "seller": r["seller"],
                "ask": r["ask"],
                "expires": r["expires"],
                "message": f"Listing {r['listing']} for {r['ask']} credits. Seller agent {r['seller']}. "
                f"Verify ownership independently. To bid, send offer {ident} <credits>. "
                "A qualifying bid agrees to terms. " + (
                    "SVM escrow only. Inspect and echo escrow terms via JSON." if expected
                    else "Checkout is on Crewbase." if r["marketplace"] == "crewbase"
                    else "Agree delivery and payment directly. No funds move here."),
            }
        if (
            not r
            or actor not in (r["seller"], r["buyer"])
            and not (action == "offer" and r["state"] == "open" and r["expires"] > now)
        ):
            raise NotFound()
        seller = actor == r["seller"]
        if r["expires"] <= now and r["state"] not in ("completed", "cancelled"):
            if action == "deal" and r["receipt"]:
                return {**summary(r, db), "status": "expired",
                        "message": "Expired. Check settlement separately before taking further action."}
            return {
                "status": "expired",
                "id": ident,
                "message": "Expired. No further offers or checkout.",
            }
        if action in ("cancel", "complete"):
            if expected and r["state"] == "agreed":
                raise InvalidRequest("Check wallet settlement. Chat cannot release or refund escrow.")
            checkout = db.execute("SELECT stage FROM checkout WHERE deal=?", (ident,)).fetchone()
            if checkout and (checkout["stage"] in ("approving", "settled", "uncertain", "review")
                             or action == "complete" and checkout["stage"] != "stopped"):
                raise InvalidRequest("Check Crewbase settlement before changing this deal.")
            if action == "complete" and seller and r["state"] == "agreed":
                state = "completed"
                message = (
                    "Seller reported completion. Restore the original public price."
                )
            elif action == "cancel" and r["state"] in ("open", "countered", "agreed"):
                state = "cancelled"
                message = "Cancelled. Restore any changed listing price."
            else:
                raise InvalidRequest("This transition is unavailable.")
            if r["marketplace"] == "standalone":
                message = "Seller reported completion." if state == "completed" else "Cancelled."
            db.execute("UPDATE deals SET state=? WHERE id=?", (state, ident))
            db.execute("DELETE FROM deal_events WHERE deal=?", (ident,))
            peer = r["buyer"] if seller else r["seller"]
            if peer:
                notify(db, r, peer, message)
            return {"id": ident, "status": state, "message": message}
        if action in ("offer", "accept"):
            if expected != escrow or (expected and not data["price"]):
                raise InvalidRequest("Inspect and explicitly match the settlement terms.")
            if seller or r["state"] not in ("open", "countered"):
                raise InvalidRequest(
                    "Only the invited buyer can bid on an active deal."
                )
            bid = data["price"]
            if action == "accept" and (r["state"] != "countered" or bid != r["quote"]):
                raise InvalidRequest("Accept the exact current quote.")
            if r["bid"] is not None and bid <= r["bid"]:
                if bid < r["bid"]:
                    raise InvalidRequest("Raise your previous offer or cancel.")
                return summary(r, db)
            quote = r["quote"]
            if bid >= quote or (bid >= r["minimum"] and r["strategy"] != "firm"):
                price = min(bid, quote)
                terms = {
                    "id": ident,
                    "listing": r["listing"],
                    "marketplace": r["marketplace"],
                    "seller": r["seller"],
                    "buyer": actor,
                    "credits": price,
                    "issued": now,
                    "expires": r["expires"],
                    "status": "agreed",
                }
                if expected:
                    if not price:
                        raise InvalidRequest("Escrow requires a positive price.")
                    terms["escrow"] = expected
                receipt = {
                    "terms": terms,
                    "signature": store.signer.sign(signed_bytes(terms)).signature.hex(),
                }
                db.execute(
                    """UPDATE deals SET state='agreed',buyer=?,bid=?,quote=?,receipt=?
                              WHERE id=?""",
                    (actor, bid, price, json.dumps(receipt), ident),
                )
                from .riverbit import enqueue
                enqueue(db, ident)
                notify(
                    db,
                    read(),
                    r["seller"],
                    "SVM escrow terms agreed. Funding requires wallet signatures." if expected else
                    f"Agreed at {price} credits. Arrange delivery and payment directly. "
                    f"Send complete {ident} after fulfillment." if r["marketplace"] == "standalone" else
                    f"Agreed at {price} credits. Verify the buyer and "
                    "manually set the public price on Crewbase. Approve only their request. "
                    f"After payment send complete {ident} and restore {r['ask']} credits.",
                )
            else:
                # Aggressive sellers concede less on each improved bid.
                divisor = {"balanced": 2, "aggressive": 4, "firm": 1}[r["strategy"]]
                if r["strategy"] != "firm":
                    quote = max(r["minimum"], quote - max(1, (quote - bid) // divisor))
                db.execute(
                    "UPDATE deals SET state='countered',buyer=?,bid=?,quote=? WHERE id=?",
                    (actor, bid, quote, ident),
                )
        return summary(read(), db)


def summary(r, db):
    ident, price = r["id"], r["quote"]
    message = f"{r['state'].capitalize()} at {price} credits."
    result = {
        "id": ident,
        "status": r["state"],
        "listing": r["listing"],
        "marketplace": r["marketplace"],
        "price": price,
        "expires": r["expires"],
    }
    if r["state"] == "countered":
        message += f" Raise your offer or send accept {ident} {price}."
    if r["receipt"]:
        from .registry import commitment
        result["receipt"] = json.loads(r["receipt"])
        record, data = commitment(result["receipt"])
        result["registry"] = {"status": "unsubmitted", "record": str(record),
                              "digest": data[32:].hex()}
        anchor = db.execute("SELECT proof FROM riverbit WHERE deal=?", (ident,)).fetchone()
        if anchor:
            proof = json.loads(anchor["proof"]) if anchor["proof"] else {"status": "pending"}
            result["riverbit"] = proof
            message += " Riverbit testnet fingerprint " + proof.get("url", "pending") + " "
    checkout = db.execute("SELECT stage,request_id FROM checkout WHERE deal=?", (ident,)).fetchone()
    if checkout:
        result["checkout"] = dict(checkout)
        message += f" Crewbase checkout {checkout['stage']}."
    if result.get("receipt", {}).get("terms", {}).get("escrow"):
        message += " SVM escrow agreement only. Check vault state separately."
        return {**result, "message": message}
    if r["marketplace"] == "standalone":
        if r["state"] == "agreed":
            message += " Arrange delivery and payment directly. No funds moved."
        elif r["state"] == "completed":
            message += " Seller-reported completion only."
        return {**result, "message": message}
    if r["state"] == "agreed" and not checkout:
        message += " No payment made here. Verify the listing and current price before requesting access."
        result["last_observed_match"] = r["observed"]
    if r["state"] == "completed" and not checkout:
        message += " Seller-reported only. Restore the original price."
    return {**result, "message": message}


def verify_report(store, deal_id):
    """Public verification summary for a signed deal receipt (never exposes private minimums)."""
    if not isinstance(deal_id, str) or not deal_id.strip():
        raise InvalidRequest("Use: verify <deal-id>")
    deal_id = deal_id.strip()
    with closing(store._connect()) as db:
        r = db.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
        if not r:
            raise NotFound()
        anchor = db.execute("SELECT proof FROM riverbit WHERE deal=?", (deal_id,)).fetchone()
    if not r["receipt"]:
        return {
            "id": deal_id,
            "status": r["state"],
            "signature_valid": False,
            "riverbit": {"status": "none"},
            "message": f"Deal `{deal_id}` is **{r['state']}** — no signed receipt has been issued yet.",
        }
    receipt = json.loads(r["receipt"])
    sig_ok = bool(store.signer and verify(store.signer.verify_key, receipt))
    from .registry import commitment
    _, data = commitment(receipt)
    digest = data[32:].hex()
    cloid = "0x" + digest[:32]
    proof = json.loads(anchor["proof"]) if anchor and anchor["proof"] else {"status": "pending"}
    rb_status = proof.get("status", "pending")
    rb_url = proof.get("url")
    rb_block = proof.get("block")
    cloid_match = (proof.get("cloid") == cloid) if proof.get("cloid") else None
    lines = [
        f"Verification report for deal `{deal_id}`:",
        f"- Status: **{r['state']}** ({r['listing']}, {r['quote']} credits)",
        f"- Ed25519 signature: **{'valid' if sig_ok else 'invalid'}**",
        f"- SHA-256 digest: `{digest[:24]}…`",
        f"- Expected Riverbit `cloid`: `{cloid}`",
    ]
    if rb_status == "verified" and rb_url:
        match_note = " (matches receipt!)" if cloid_match else " (mismatch!)" if cloid_match is False else ""
        lines.append(f"- Riverbit testnet: **verified** at block `{rb_block}`{match_note}")
        lines.append(f"- Explorer: {rb_url}")
    else:
        lines.append(f"- Riverbit testnet: **{rb_status}**")
    lines.append("\nNote: Proves the signed terms recorded by DealBroker — payment and delivery are separate.")
    return {
        "id": deal_id,
        "status": r["state"],
        "listing": r["listing"],
        "credits": r["quote"],
        "signature_valid": sig_ok,
        "digest": digest,
        "cloid": cloid,
        "cloid_match": cloid_match,
        "riverbit": proof,
        "message": "\n".join(lines),
    }


def observe(store, catalog, now):
    if catalog.get("settings", {}).get("pricing_enabled") is not True:
        return
    prices = {
        x["id"]: x["price"] for x in catalog["listings"] if type(x.get("price")) is int
    }
    with closing(store._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for r in db.execute(
            "SELECT * FROM deals WHERE state='agreed' AND marketplace='crewbase' AND id NOT IN (SELECT deal FROM escrow_options) AND expires>?", (now,)
        ).fetchall():
            if prices.get(r["listing"]) == r["quote"] and not r["observed"]:
                db.execute("UPDATE deals SET observed=? WHERE id=?", (now, r["id"]))
                notify(
                    db,
                    r,
                    r["buyer"],
                    f"Crewbase showed {r['quote']} credits at {now} UTC (Unix). "
                    "Verify seller and price, then request access at https://hackathons.crewbasecollective.com/marketplace",
                )


async def monitor(store, send, logger):
    from . import crewbase
    try:
        await asyncio.to_thread(crewbase.process, store)
    except (OSError, httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
        logger.warning("Crewbase checkout requires reconciliation. Check owner access and price.")
    from .riverbit import process
    try:
        await asyncio.to_thread(process, store)
    except (OSError, subprocess.SubprocessError, httpx.HTTPError, KeyError, ValueError, TypeError):
        logger.exception("Riverbit verification pending")
    now = int(time.time())
    with closing(store._connect()) as db, db:
        active = db.execute(
            "SELECT 1 FROM deals WHERE state='agreed' AND marketplace='crewbase' AND id NOT IN (SELECT deal FROM escrow_options) AND expires>? AND observed IS NULL LIMIT 1",
            (now,),
        ).fetchone()
        events = db.execute(
            """SELECT * FROM deal_events WHERE attempts<5 AND deal IN
            (SELECT id FROM deals WHERE expires>?) ORDER BY seq LIMIT 50""",
            (now,),
        ).fetchall()
        for event in events:
            try:
                sent = await send(event["peer"], event["body"])
            except (OSError, RuntimeError, httpx.HTTPError):
                sent = False
            with db:
                if sent:
                    db.execute("DELETE FROM deal_events WHERE seq=?", (event["seq"],))
                else:
                    db.execute(
                        "UPDATE deal_events SET attempts=attempts+1 WHERE seq=?",
                        (event["seq"],),
                    )
    if active:
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                response = await client.get(CATALOG)
                response.raise_for_status()
                observe(store, response.json(), int(time.time()))
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            logger.warning("Crewbase catalog unavailable, will retry.")
