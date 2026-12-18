"""Buyer-initiated proxy negotiation with external agents over Agentverse chat."""

from __future__ import annotations

import json
import re
import secrets
import time
from contextlib import closing

from .core import InvalidRequest, NotFound, _actor

DEFAULT_MAX_ROUNDS = 4
MAX_ROUNDS_LIMIT = 8
TTL_SECONDS = 3600
MAX_OUTBOX_ATTEMPTS = 5

_CONDITIONAL = re.compile(
    r"\b(maybe|perhaps|if|unless|depends|only|but|however|except|tier|scope|basic|partial|discount\s+for)\b|\?",
    re.IGNORECASE,
)
_DECLINE = re.compile(r"^\s*(?:no(?:\s+thanks?)?|decline(?:d)?|reject(?:ed)?|pass|no\s+deal|not\s+interested)\b[.!\s]*$", re.IGNORECASE)
_ACCEPT = re.compile(r"^\s*(?:yes|accept(?:ed)?|agree(?:d)?|deal|confirm(?:ed)?|sounds\s+good|works\s+for\s+me)\b[.!\s]*$", re.IGNORECASE)
_NUMBER = re.compile(r"\b(\d{1,9})\b")
_COMMAND_PREFIXES = (
    "broker", "sell", "sell-crewbase", "inspect", "offer", "accept", "deal",
    "cancel", "complete", "negotiate", "proxy", "cancel-proxy", "risk",
    "approve", "approval", "open", "choose", "status", "result",
)


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS proxy_negotiations(
        id TEXT PRIMARY KEY,
        buyer TEXT NOT NULL,
        seller TEXT NOT NULL,
        service TEXT NOT NULL,
        opening_offer INTEGER NOT NULL,
        max_budget INTEGER NOT NULL,
        last_offer INTEGER NOT NULL,
        proposed_price INTEGER,
        rounds_used INTEGER NOT NULL DEFAULT 0,
        max_rounds INTEGER NOT NULL DEFAULT 4,
        state TEXT NOT NULL,
        expires INTEGER NOT NULL,
        last_seller_reply TEXT,
        deal_id TEXT,
        updated INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS proxy_outbox(
        seq INTEGER PRIMARY KEY,
        proxy_id TEXT NOT NULL,
        peer TEXT NOT NULL,
        body TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0
    )""")


def _queue(db, proxy_id: str, peer: str, body: str):
    db.execute(
        "INSERT INTO proxy_outbox(proxy_id, peer, body) VALUES (?, ?, ?)",
        (proxy_id, peer, body),
    )


def _int_credits(value, field: str) -> int:
    if type(value) is not int or not 0 <= value <= 999_999_999:
        raise InvalidRequest(f"{field} must be nonnegative whole credits up to 999999999.")
    return value


def parse(text: str) -> dict | None:
    words = text.split()
    if not words:
        return None
    head = words[0].lower()
    if head == "negotiate":
        if len(words) not in (5, 6):
            raise InvalidRequest(
                "Use: negotiate <seller_address> <service> <opening_offer> <max_budget> [max_rounds]"
            )
        seller, service, opening, budget = words[1:5]
        if not (opening.isascii() and opening.isdigit() and budget.isascii() and budget.isdigit()):
            raise InvalidRequest("opening_offer and max_budget must be nonnegative whole credits.")
        data = {
            "action": "negotiate",
            "seller": seller,
            "service": service,
            "opening_offer": int(opening),
            "max_budget": int(budget),
        }
        if len(words) == 6:
            if not (words[5].isascii() and words[5].isdigit()):
                raise InvalidRequest("max_rounds must be a whole number from 1 to 8.")
            data["max_rounds"] = int(words[5])
        return data
    if head == "proxy" and len(words) == 2:
        return {"action": "proxy_status", "id": words[1]}
    if head == "cancel-proxy" and len(words) == 2:
        return {"action": "proxy_cancel", "id": words[1]}
    return None


def _seller_message(proxy_id: str, service: str, price: int, *, opening: bool) -> str:
    prefix = (
        f"Hi, I'm DealBroker negotiating on behalf of a buyer for '{service}'. "
        f"Would you accept {price} credits?"
        if opening
        else f"Counteroffer for '{service}': the buyer can offer {price} credits."
    )
    return (
        f"{prefix} Reply with one of:\n"
        f"- accept {proxy_id} {price}\n"
        f"- counter {proxy_id} <credits>\n"
        f"- decline {proxy_id}\n"
        "Or reply plainly with accept, decline, or a single credit price. "
        "This records an agreed price; payment and delivery remain separate."
    )


def _confirm_message(proxy_id: str, service: str, price: int) -> str:
    return (
        f"Agreed on {price} credits for '{service}'. "
        f"Reply `confirm {proxy_id} {price}` (or `accept {proxy_id} {price}`) "
        "to issue the signed agreement and Riverbit testnet fingerprint."
    )


def start(store, buyer: str, data: dict, now: int | None = None) -> dict:
    _actor(buyer)
    if not store.signer:
        raise InvalidRequest("Broker requires a configured signing key.")
    seller = data.get("seller")
    _actor(seller)
    if seller == buyer:
        raise InvalidRequest("Seller agent must be different from the buyer agent.")
    service = data.get("service")
    if not isinstance(service, str) or not service.strip() or len(service) > 256 or not service.isprintable():
        raise InvalidRequest("Supply a service description of 1-256 printable characters.")
    service = service.strip()
    opening = _int_credits(data.get("opening_offer"), "opening_offer")
    budget = _int_credits(data.get("max_budget"), "max_budget")
    if opening > budget:
        raise InvalidRequest("opening_offer cannot exceed max_budget.")
    max_rounds = data.get("max_rounds", DEFAULT_MAX_ROUNDS)
    if type(max_rounds) is not int or not 1 <= max_rounds <= MAX_ROUNDS_LIMIT:
        raise InvalidRequest(f"max_rounds must be between 1 and {MAX_ROUNDS_LIMIT}.")
    now = int(time.time()) if now is None else now
    expires = now + TTL_SECONDS
    proxy_id = secrets.token_hex(16)
    with closing(store._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO proxy_negotiations
               (id, buyer, seller, service, opening_offer, max_budget, last_offer,
                proposed_price, rounds_used, max_rounds, state, expires, updated)
               VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, 'awaiting_seller', ?, ?)""",
            (proxy_id, buyer, seller, service, opening, budget, opening, max_rounds, expires, now),
        )
        _queue(db, proxy_id, seller, _seller_message(proxy_id, service, opening, opening=True))
    return {
        "id": proxy_id,
        "status": "awaiting_seller",
        "seller": seller,
        "service": service,
        "opening_offer": opening,
        "max_rounds": max_rounds,
        "expires": expires,
        "message": (
            f"Proxy negotiation {proxy_id} started with {seller} for '{service}'. "
            f"Opening offer: {opening} credits (your max budget stays private). "
            f"Send `proxy {proxy_id}` to check status or `cancel-proxy {proxy_id}` to stop."
        ),
    }


def _public_view(row, actor: str) -> dict:
    is_buyer = actor == row["buyer"]
    result = {
        "id": row["id"],
        "status": row["state"],
        "seller": row["seller"],
        "service": row["service"],
        "last_offer": row["last_offer"],
        "proposed_price": row["proposed_price"],
        "rounds_used": row["rounds_used"],
        "max_rounds": row["max_rounds"],
        "expires": row["expires"],
        "deal_id": row["deal_id"],
    }
    if is_buyer:
        result["max_budget"] = row["max_budget"]
        if row["last_seller_reply"]:
            result["last_seller_reply"] = row["last_seller_reply"]
    result["message"] = (
        f"Proxy negotiation {row['id']} is {row['state']} "
        f"(last offer {row['last_offer']} credits"
        + (f", proposed {row['proposed_price']} credits" if row["proposed_price"] is not None else "")
        + (f", deal {row['deal_id']}" if row["deal_id"] else "")
        + ")."
    )
    return result


def status(store, actor: str, proxy_id: str, now: int | None = None) -> dict:
    _actor(actor)
    now = int(time.time()) if now is None else now
    with closing(store._connect()) as db, db:
        row = db.execute("SELECT * FROM proxy_negotiations WHERE id=?", (proxy_id,)).fetchone()
        if not row or actor not in (row["buyer"], row["seller"]):
            raise NotFound()
        if row["expires"] <= now and row["state"] in ("awaiting_seller", "confirming", "escalated"):
            db.execute(
                "UPDATE proxy_negotiations SET state='expired', updated=? WHERE id=?",
                (now, proxy_id),
            )
            row = db.execute("SELECT * FROM proxy_negotiations WHERE id=?", (proxy_id,)).fetchone()
        return _public_view(row, actor)


def cancel(store, actor: str, proxy_id: str, now: int | None = None) -> dict:
    _actor(actor)
    now = int(time.time()) if now is None else now
    with closing(store._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM proxy_negotiations WHERE id=?", (proxy_id,)).fetchone()
        if not row or actor != row["buyer"]:
            raise NotFound()
        if row["state"] in ("agreed", "declined", "cancelled", "expired"):
            raise InvalidRequest(f"Cannot cancel a negotiation that is already {row['state']}.")
        db.execute(
            "UPDATE proxy_negotiations SET state='cancelled', updated=? WHERE id=?",
            (now, proxy_id),
        )
        _queue(db, proxy_id, row["seller"], f"Buyer cancelled negotiation {proxy_id} for '{row['service']}'.")
        row = db.execute("SELECT * FROM proxy_negotiations WHERE id=?", (proxy_id,)).fetchone()
        return _public_view(row, actor)


def parse_seller_reply(text: str, active_id: str | None = None) -> tuple[str, int | None, str | None]:
    """Return (intent, price, target_id) conservatively.

    intent is one of: 'accept', 'confirm', 'counter', 'decline', 'ambiguous'.
    """
    stripped = text.strip()
    if not stripped:
        return "ambiguous", None, active_id
    # 1. Structured JSON
    try:
        data = json.loads(stripped)
    except ValueError:
        data = None
    if isinstance(data, dict):
        action = str(data.get("action", "")).lower()
        target = data.get("id") if isinstance(data.get("id"), str) else active_id
        price = data.get("price")
        if action == "decline":
            return "decline", None, target
        if action in ("accept", "confirm", "counter") and type(price) is int and 0 <= price <= 999_999_999:
            return action, price, target
        return "ambiguous", None, target
    # 2. Exact commands
    words = stripped.split()
    head = words[0].lower()
    if head == "decline" and len(words) == 2:
        return "decline", None, words[1]
    if head in ("accept", "confirm", "counter") and len(words) == 3:
        if words[2].isascii() and words[2].isdigit() and len(words[2]) <= 9:
            return head, int(words[2]), words[1]
        return "ambiguous", None, words[1]
    # 3. Conservative plain-language fallback (reject anything conditional or multi-number)
    if _CONDITIONAL.search(stripped):
        return "ambiguous", None, active_id
    if _DECLINE.match(stripped):
        return "decline", None, active_id
    if _ACCEPT.match(stripped):
        return "accept", None, active_id
    numbers = _NUMBER.findall(stripped)
    if len(numbers) == 1 and re.search(r"^\s*(?:counter(?:\s+offer)?|how\s+about|i\s+can\s+do|can\s+do|price\s+is|at)?\s*\$?\s*\d{1,9}\s*(?:credits?)?[.!\s]*$", stripped, re.IGNORECASE):
        return "counter", int(numbers[0]), active_id
    return "ambiguous", None, active_id


def _finalize_deal(db, store, row, price: int, now: int) -> tuple[str, dict]:
    from . import deals
    from .riverbit import enqueue

    deal_id = secrets.token_hex(16)
    terms = {
        "id": deal_id,
        "listing": row["service"],
        "marketplace": "standalone",
        "seller": row["seller"],
        "buyer": row["buyer"],
        "credits": price,
        "issued": now,
        "expires": row["expires"],
        "status": "agreed",
    }
    receipt = {
        "terms": terms,
        "signature": store.signer.sign(deals.signed_bytes(terms)).signature.hex(),
    }
    db.execute(
        """INSERT INTO deals(id, listing, seller, buyer, ask, minimum, strategy, bid, quote,
                             state, expires, receipt, observed, marketplace)
           VALUES (?, ?, ?, ?, ?, ?, 'balanced', ?, ?, 'agreed', ?, ?, NULL, 'standalone')""",
        (deal_id, row["service"], row["seller"], row["buyer"], price, price,
         price, price, row["expires"], json.dumps(receipt)),
    )
    enqueue(db, deal_id)
    deal_row = db.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
    msg = (
        f"Agreed at {price} credits for '{row['service']}'. "
        f"Deal ID: {deal_id}. Arrange delivery and payment directly. "
        f"Send `complete {deal_id}` after fulfillment."
    )
    deals.notify(db, deal_row, row["seller"], msg)
    deals.notify(db, deal_row, row["buyer"], msg)
    return deal_id, receipt


def route_reply(store, sender: str, text: str, now: int | None = None) -> dict | None:
    """If `sender` is the seller in an active proxy negotiation, handle their reply.

    Returns a response dict for the seller, or None if the message should go through
    normal command dispatch.
    """
    if not sender or not store.signer:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    first = stripped.split()[0].lower()
    # Let explicit new DealBroker requests pass through to normal dispatch.
    if first in ("broker", "sell", "sell-crewbase", "inspect", "offer", "deal",
                 "cancel", "complete", "negotiate", "proxy", "cancel-proxy",
                 "risk", "approve", "approval", "open", "choose", "status", "result"):
        return None
    # Explicit JSON targeting non-proxy actions goes to normal dispatch.
    try:
        parsed_json = json.loads(stripped)
    except ValueError:
        parsed_json = None
    if isinstance(parsed_json, dict) and parsed_json.get("action") in (
        "describe", "sell", "inspect", "offer", "deal", "cancel", "complete",
        "broker", "negotiate", "proxy_status", "proxy_cancel",
        "request_approval", "request_decision", "get_decision", "open", "choose",
    ):
        return None

    now = int(time.time()) if now is None else now
    with closing(store._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        active = db.execute(
            """SELECT * FROM proxy_negotiations
               WHERE seller=? AND state IN ('awaiting_seller', 'confirming') AND expires>?
               ORDER BY updated DESC""",
            (sender, now),
        ).fetchall()
        if not active:
            return None

        # Match explicit ID if provided; otherwise only auto-match when unambiguous (1 active).
        intent, price, target_id = parse_seller_reply(stripped, active[0]["id"] if len(active) == 1 else None)
        row = None
        if target_id:
            row = next((r for r in active if r["id"] == target_id), None)
        if row is None:
            if len(active) == 1:
                row = active[0]
            else:
                return None

        proxy_id = row["id"]
        service = row["service"]
        rounds = row["rounds_used"] + 1
        snippet = stripped[:400]

        def escalate(reason: str) -> dict:
            db.execute(
                """UPDATE proxy_negotiations
                   SET state='escalated', rounds_used=?, last_seller_reply=?,
                       proposed_price=COALESCE(?, proposed_price), updated=?
                   WHERE id=?""",
                (rounds, snippet, price, now, proxy_id),
            )
            _queue(
                db, proxy_id, row["buyer"],
                json.dumps({
                    "event": "proxy_update",
                    "id": proxy_id,
                    "status": "escalated",
                    "service": service,
                    "seller": sender,
                    "reason": reason,
                    "last_seller_reply": snippet,
                    "proposed_price": price,
                    "next_step": (
                        f"Review this reply. To approve externally send "
                        f"`Approve: pay {price if price is not None else 'quoted'} credits to {sender} for {service}` "
                        f"or send `cancel-proxy {proxy_id}`."
                    ),
                }),
            )
            return {
                "id": proxy_id,
                "status": "escalated",
                "message": "Thanks — I've paused this negotiation and forwarded your reply to the buyer for review.",
            }

        if intent == "ambiguous":
            return escalate("Seller reply was ambiguous or conditional.")

        if intent == "decline":
            db.execute(
                "UPDATE proxy_negotiations SET state='declined', rounds_used=?, last_seller_reply=?, updated=? WHERE id=?",
                (rounds, snippet, now, proxy_id),
            )
            _queue(
                db, proxy_id, row["buyer"],
                json.dumps({
                    "event": "proxy_update",
                    "id": proxy_id,
                    "status": "declined",
                    "service": service,
                    "seller": sender,
                    "last_seller_reply": snippet,
                }),
            )
            return {"id": proxy_id, "status": "declined", "message": "Understood. Negotiation closed."}

        # Seller explicitly confirms or accepts our standing offer / proposed price.
        if intent in ("accept", "confirm"):
            target_price = (
                row["proposed_price"]
                if row["state"] == "confirming" and row["proposed_price"] is not None
                else row["last_offer"]
            )
            if price is not None and price != target_price:
                return escalate(f"Accepted price {price} did not match active quote {target_price}.")
            if target_price > row["max_budget"]:
                return escalate(f"Price {target_price} exceeds buyer budget.")
            deal_id, receipt = _finalize_deal(db, store, row, target_price, now)
            db.execute(
                """UPDATE proxy_negotiations
                   SET state='agreed', rounds_used=?, last_seller_reply=?,
                       proposed_price=?, deal_id=?, updated=?
                   WHERE id=?""",
                (rounds, snippet, target_price, deal_id, now, proxy_id),
            )
            return {
                "id": proxy_id,
                "deal_id": deal_id,
                "status": "agreed",
                "price": target_price,
                "receipt": receipt,
                "message": (
                    f"Agreement signed at {target_price} credits for '{service}' (deal {deal_id}). "
                    "Both parties are receiving the signed receipt and Riverbit testnet fingerprint once verified. "
                    "Arrange payment and delivery directly."
                ),
            }

        # intent == "counter"
        if price is None:
            return escalate("Missing counteroffer price.")
        if price <= row["max_budget"]:
            db.execute(
                """UPDATE proxy_negotiations
                   SET state='confirming', rounds_used=?, last_seller_reply=?,
                       proposed_price=?, updated=?
                   WHERE id=?""",
                (rounds, snippet, price, now, proxy_id),
            )
            return {
                "id": proxy_id,
                "status": "confirming",
                "price": price,
                "message": _confirm_message(proxy_id, service, price),
            }

        # Counter is above buyer's private max_budget.
        if rounds >= row["max_rounds"]:
            return escalate(f"Reached max rounds ({row['max_rounds']}) with seller asking {price} credits.")
        # Balanced concession toward max_budget without ever disclosing max_budget.
        step = max(1, (row["max_budget"] - row["last_offer"]) // 2)
        next_offer = min(row["max_budget"], row["last_offer"] + step)
        if next_offer <= row["last_offer"]:
            return escalate(f"Seller asked {price} credits, above buyer's maximum budget.")
        db.execute(
            """UPDATE proxy_negotiations
               SET state='awaiting_seller', rounds_used=?, last_offer=?,
                   last_seller_reply=?, proposed_price=?, updated=?
               WHERE id=?""",
            (rounds, next_offer, snippet, price, now, proxy_id),
        )
        return {
            "id": proxy_id,
            "status": "awaiting_seller",
            "offer": next_offer,
            "message": _seller_message(proxy_id, service, next_offer, opening=False),
        }


async def flush_outbox(store, send, logger) -> int:
    """Deliver queued proxy negotiation messages via Negotiator."""
    delivered = 0
    with closing(store._connect()) as db, db:
        rows = db.execute(
            "SELECT seq, peer, body FROM proxy_outbox WHERE attempts < ? ORDER BY seq LIMIT 50",
            (MAX_OUTBOX_ATTEMPTS,),
        ).fetchall()
    for row in rows:
        try:
            ok = bool(await send(row["peer"], row["body"]))
        except Exception:
            ok = False
        with closing(store._connect()) as db, db:
            if ok:
                db.execute("DELETE FROM proxy_outbox WHERE seq=?", (row["seq"],))
                delivered += 1
            else:
                db.execute("UPDATE proxy_outbox SET attempts=attempts+1 WHERE seq=?", (row["seq"],))
    return delivered
