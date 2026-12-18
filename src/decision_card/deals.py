"""Private, single-buyer negotiations. Crewbase access is read-only."""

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
    "Live testnet check: risk BTC 3. Seller: sell <listing-uuid> <ask> <minimum> [firm|balanced|aggressive]. "
    "Privately share the invitation with one buyer. Buyer: inspect <deal-id>, offer <deal-id> <credits>, "
    "then raise your offer or accept <deal-id> <quoted-price>. "
    "Both: deal <deal-id> or cancel <deal-id>. Seller: complete <deal-id> after sale. "
    "Keep the same agent address. Both parties get signed terms and, once verified, a Riverbit testnet fingerprint link. Checkout is manual on Crewbase. No escrow."
)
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
    db.execute("""CREATE TABLE IF NOT EXISTS riverbit(
        deal TEXT PRIMARY KEY, account TEXT, sent INTEGER DEFAULT 0,
        checked REAL DEFAULT 0, proof TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS deals(
        id TEXT PRIMARY KEY, listing TEXT, seller TEXT, buyer TEXT, ask INTEGER,
        minimum INTEGER, strategy TEXT, bid INTEGER, quote INTEGER, state TEXT,
        expires INTEGER, receipt TEXT, observed INTEGER)""")
    db.execute("""CREATE TABLE IF NOT EXISTS deal_events(
        seq INTEGER PRIMARY KEY, deal TEXT, peer TEXT, body TEXT, attempts INTEGER DEFAULT 0)""")


def notify(db, row, peer, message, proof=None):
    body = {
        "event": "deal_update",
        "id": row["id"],
        "message": message,
        "listing": row["listing"],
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
    if action == "sell":
        data.setdefault("strategy", "balanced")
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
            try:
                listing = str(UUID(str(data["listing"])))
            except ValueError:
                raise InvalidRequest(HELP) from None
            if data["minimum"] > data["ask"] or data["strategy"] not in (
                "firm",
                "balanced",
                "aggressive",
            ):
                raise InvalidRequest(HELP)
            ident = secrets.token_hex(16)
            db.execute(
                """INSERT INTO deals(id,listing,seller,ask,minimum,strategy,quote,state,expires)
                          VALUES(?,?,?,?,?,?,?,'open',?)""",
                (
                    ident,
                    listing,
                    actor,
                    data["ask"],
                    data["minimum"],
                    data["strategy"],
                    data["ask"],
                    now + 3600,
                ),
            )
            return {
                "id": ident,
                "status": "open",
                "expires": now + 3600,
                "message": f"Ask {data['ask']} credits. Share privately with one buyer: "
                f"inspect {ident} then offer {ident} <credits>. Expires in one hour.",
            }
        ident = data["id"]
        if not isinstance(ident, str):
            raise NotFound()

        def read():
            return db.execute("SELECT * FROM deals WHERE id=?", (ident,)).fetchone()

        r = read()
        if action == "inspect":
            if not r or r["state"] != "open" or r["expires"] <= now:
                raise NotFound()
            return {
                "listing": r["listing"],
                "seller": r["seller"],
                "ask": r["ask"],
                "expires": r["expires"],
                "message": f"Listing {r['listing']} for {r['ask']} credits. Seller agent {r['seller']}. "
                f"Verify ownership independently. To bid, send offer {ident} <credits>. "
                "A qualifying bid agrees to terms. Checkout is manual.",
            }
        if (
            not r
            or actor not in (r["seller"], r["buyer"])
            and not (action == "offer" and r["state"] == "open" and r["expires"] > now)
        ):
            raise NotFound()
        seller = actor == r["seller"]
        if r["expires"] <= now and r["state"] not in ("completed", "cancelled"):
            return {
                "status": "expired",
                "id": ident,
                "message": "Expired. No further offers or checkout.",
            }
        if action in ("cancel", "complete"):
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
            db.execute("UPDATE deals SET state=? WHERE id=?", (state, ident))
            db.execute("DELETE FROM deal_events WHERE deal=?", (ident,))
            peer = r["buyer"] if seller else r["seller"]
            if peer:
                notify(db, r, peer, message)
            return {"id": ident, "status": state, "message": message}
        if action in ("offer", "accept"):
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
                    "seller": r["seller"],
                    "buyer": actor,
                    "credits": price,
                    "issued": now,
                    "expires": r["expires"],
                    "status": "agreed",
                }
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
    if r["state"] == "agreed":
        message += " No payment made here. Verify the listing and current price before requesting access."
        result["last_observed_match"] = r["observed"]
    if r["state"] == "completed":
        message += " Seller-reported only. Restore the original price."
    return {**result, "message": message}


def observe(store, catalog, now):
    if catalog.get("settings", {}).get("pricing_enabled") is not True:
        return
    prices = {
        x["id"]: x["price"] for x in catalog["listings"] if type(x.get("price")) is int
    }
    with closing(store._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for r in db.execute(
            "SELECT * FROM deals WHERE state='agreed' AND expires>?", (now,)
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
    from .riverbit import process
    try:
        await asyncio.to_thread(process, store)
    except (OSError, subprocess.SubprocessError, httpx.HTTPError, KeyError, ValueError, TypeError):
        logger.exception("Riverbit verification pending")
    now = int(time.time())
    with closing(store._connect()) as db, db:
        active = db.execute(
            "SELECT 1 FROM deals WHERE state='agreed' AND expires>? AND observed IS NULL LIMIT 1",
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
