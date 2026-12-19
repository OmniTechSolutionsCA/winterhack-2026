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
DEFAULT_DISCOUNT_PCT = 20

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
    db.execute("""CREATE TABLE IF NOT EXISTS price_checks(
        id TEXT PRIMARY KEY,
        buyer TEXT NOT NULL,
        seller TEXT NOT NULL,
        service TEXT NOT NULL,
        state TEXT NOT NULL,
        quoted_price INTEGER,
        price_hints TEXT,
        last_seller_reply TEXT,
        expires INTEGER NOT NULL,
        updated INTEGER NOT NULL
    )""")
    cols = {c[1] for c in db.execute("PRAGMA table_info(price_checks)")}
    for col in ("draft_offer", "draft_max", "draft_discount", "created"):
        if col not in cols:
            db.execute(f"ALTER TABLE price_checks ADD COLUMN {col} INTEGER")
    db.execute("""CREATE TABLE IF NOT EXISTS rfqs(
        id TEXT PRIMARY KEY,
        buyer TEXT NOT NULL,
        service TEXT NOT NULL,
        quote_ids TEXT NOT NULL,
        decision_id TEXT,
        state TEXT NOT NULL,
        expires INTEGER NOT NULL,
        updated INTEGER NOT NULL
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


_AGENT_ADDR = re.compile(r"\bagent1[a-z0-9]{50,}\b")
_PRICE_HINT = re.compile(
    r"(?:\$\s*(\d+(?:\.\d{1,2})?)\b|\b(\d+(?:\.\d{1,2})?)\s*(?:credits?|usdc|usd|dollars?)\b|\b(?:fee|price|cost|rate|charge)s?\s*(?:is|of|:|=)?\s*\$?\s*(\d+(?:\.\d{1,2})?)\b)",
    re.IGNORECASE,
)


def extract_price_hints(text: str) -> list[str]:
    """Pull conservative price mentions from profile README or seller replies."""
    found = []
    for m in _PRICE_HINT.finditer(text or ""):
        raw = next((g for g in m.groups() if g), None)
        if not raw:
            continue
        snippet = " ".join(m.group(0).split())
        if snippet not in found:
            found.append(snippet)
        if len(found) >= 5:
            break
    return found


def _suggested_negotiate(seller: str, service: str, price: int | None) -> str:
    if price is not None and price > 0:
        opening = max(1, (price * 3) // 4)
        return f"negotiate {seller} {service} {opening} {price}"
    return f"negotiate {seller} {service} <opening-offer> <max-budget>"


def lookup_agentverse_price(seller: str, timeout: float = 6.0) -> dict:
    """Best-effort public Agentverse profile lookup (never blocks negotiation)."""
    import httpx
    try:
        r = httpx.get(f"https://agentverse.ai/v1/search/agents/{seller}", timeout=timeout)
        if r.status_code != 200:
            return {"found": False}
        data = r.json()
        combined = "\n".join(filter(None, [data.get("description") or "", data.get("readme") or ""]))
        return {
            "found": True,
            "name": data.get("name"),
            "status": data.get("status"),
            "price_hints": extract_price_hints(combined),
        }
    except (httpx.HTTPError, ValueError, TypeError):
        return {"found": False}


def _discounted_offer(base_price: int, discount_pct: int) -> int:
    if base_price <= 0:
        return 0
    return max(1, (base_price * (100 - discount_pct)) // 100)


def _draft_prompt(row, *, note: str = "") -> dict:
    pct = row["draft_discount"]
    base = row["draft_max"]
    offer = row["draft_offer"]
    prefix = f"{note}\n\n" if note else ""
    return {
        "id": row["id"],
        "status": "drafting",
        "seller": row["seller"],
        "service": row["service"],
        "base_price": base,
        "discount_pct": pct,
        "opening_offer": offer,
        "max_budget": base,
        "message": (
            f"{prefix}Draft pitch for **{row['service']}** with `{row['seller']}` (nothing sent yet):\n"
            f"- Quoted/base price (your private max): **{base} credits**\n"
            f"- Proposed opening offer: **{offer} credits** (**{pct}% discount**)\n\n"
            "Want to ask for a bigger discount before I pitch the seller?\n"
            "- Reply **`more`** (bumps discount by +10%)\n"
            "- Reply **`30%`** (or any % from 1–90%)\n"
            "- Reply **`send it`** to pitch the seller now\n"
            "- Reply **`cancel`** to discard"
        ),
    }


def draft_from_quote(
    store, buyer: str, *, quote_id: str | None = None, discount_pct: int | None = None, now: int | None = None,
) -> dict:
    """Prepare a discounted opening-offer draft from a buyer's price check without sending it."""
    _actor(buyer)
    now = int(time.time()) if now is None else now
    pct = DEFAULT_DISCOUNT_PCT if discount_pct is None else max(1, min(90, discount_pct))
    with closing(store._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if quote_id:
            row = db.execute("SELECT * FROM price_checks WHERE id=? AND buyer=?", (quote_id, buyer)).fetchone()
        else:
            row = db.execute(
                """SELECT * FROM price_checks
                   WHERE buyer=? AND state IN ('quoted', 'drafting', 'awaiting_seller') AND expires>?
                   ORDER BY updated DESC LIMIT 1""",
                (buyer, now),
            ).fetchone()
        if not row:
            raise NotFound()
        base = row["quoted_price"] if row["quoted_price"] is not None else row["draft_max"]
        if base is None:
            hints = json.loads(row["price_hints"]) if row["price_hints"] else []
            for h in hints:
                nums = _NUMBER.findall(h)
                if nums:
                    base = int(nums[0])
                    break
        if base is None:
            return {
                "id": row["id"],
                "status": row["state"],
                "message": (
                    f"No numeric price is recorded yet for quote `{row['id']}`. "
                    f"Once the seller replies (or if you have a target price), send:\n"
                    f"`negotiate {row['seller']} {row['service']} <opening-offer> <max-budget>`"
                ),
            }
        offer = _discounted_offer(base, pct)
        db.execute(
            """UPDATE price_checks
               SET state='drafting', draft_offer=?, draft_max=?, draft_discount=?, updated=?
               WHERE id=?""",
            (offer, base, pct, now, row["id"]),
        )
        updated = db.execute("SELECT * FROM price_checks WHERE id=?", (row["id"],)).fetchone()
    return _draft_prompt(updated)


def handle_draft_reply(store, buyer: str, text: str, now: int | None = None) -> dict | None:
    """Handle buyer replies to an active price-check negotiation draft."""
    stripped = text.strip()
    if not stripped:
        return None
    low = stripped.lower().rstrip(".!")
    now = int(time.time()) if now is None else now
    with closing(store._connect()) as db, db:
        row = db.execute(
            "SELECT * FROM price_checks WHERE buyer=? AND state='drafting' AND expires>? ORDER BY updated DESC LIMIT 1",
            (buyer, now),
        ).fetchone()
        if not row:
            return None
        if low in ("send", "send it", "pitch", "pitch it", "confirm", "go ahead", "proceed", "yes", "ok", "okay"):
            seller = row["seller"]
            service = row["service"]
            opening = row["draft_offer"]
            max_budget = row["draft_max"]
            qid = row["id"]
        elif low in ("cancel", "stop", "nevermind", "never mind", "discard"):
            db.execute("UPDATE price_checks SET state='cancelled', updated=? WHERE id=?", (now, row["id"]))
            return {"id": row["id"], "status": "cancelled", "message": "Draft cancelled. Nothing was sent to the seller."}
        elif re.match(r"^(?:more|bigger|deeper|higher|bump|lower\s+offer)(?:\s+discount)?$", low):
            new_pct = min(75, (row["draft_discount"] or DEFAULT_DISCOUNT_PCT) + 10)
            new_offer = _discounted_offer(row["draft_max"], new_pct)
            db.execute(
                "UPDATE price_checks SET draft_discount=?, draft_offer=?, updated=? WHERE id=?",
                (new_pct, new_offer, now, row["id"]),
            )
            updated = db.execute("SELECT * FROM price_checks WHERE id=?", (row["id"],)).fetchone()
            return _draft_prompt(updated, note=f"Bumped discount to {new_pct}%.")
        elif (m := re.match(r"^(?:discount\s+)?(\d{1,2})\s*%?(?:\s+off)?$", low)) and ("%" in low or "discount" in low or "off" in low):
            new_pct = max(1, min(90, int(m.group(1))))
            new_offer = _discounted_offer(row["draft_max"], new_pct)
            db.execute(
                "UPDATE price_checks SET draft_discount=?, draft_offer=?, updated=? WHERE id=?",
                (new_pct, new_offer, now, row["id"]),
            )
            updated = db.execute("SELECT * FROM price_checks WHERE id=?", (row["id"],)).fetchone()
            return _draft_prompt(updated, note=f"Updated discount to {new_pct}%.")
        else:
            return None
    # Launch the real proxy negotiation outside the read lock.
    started = start(store, buyer, {
        "seller": seller,
        "service": service,
        "opening_offer": opening,
        "max_budget": max_budget,
    }, now=now)
    with closing(store._connect()) as db, db:
        db.execute("UPDATE price_checks SET state='negotiating', updated=? WHERE id=?", (now, qid))
    return started


def parse(text: str) -> dict | None:
    words = text.split()
    if not words:
        return None
    head = words[0].lower()
    if head == "quote" and len(words) == 2 and not words[1].startswith("agent1"):
        return {"action": "quote_status", "id": words[1]}
    # "negotiate this price" / "negotiate it" / "negotiate this price 30%"
    if re.match(r"^negotiate\s+(?:this(?:\s+price)?|that(?:\s+price)?|it|the\s+price)(?:\s+(?:at|with)?\s*(\d{1,2})\s*%?(?:\s+off)?)?[.!?]*$", text.strip(), re.IGNORECASE):
        pct_m = re.search(r"(\d{1,2})\s*%", text)
        return {"action": "draft_quote", **({"discount_pct": int(pct_m.group(1))} if pct_m else {})}
    if head in ("quote", "price"):
        addr_match = _AGENT_ADDR.search(text)
        if addr_match:
            seller = addr_match.group(0)
            after_addr = text[addr_match.end():].strip()
            svc_m = re.search(r"\bfor\s+([^?.;\n]+)", after_addr, re.IGNORECASE)
            if svc_m:
                service = svc_m.group(1).strip()
            elif words[1].startswith("agent1"):
                service = " ".join(words[2:]).strip().rstrip("?") or "service"
            else:
                service = "service"
            return {"action": "quote", "seller": seller, "service": service[:256]}
        if len(words) == 2 and head == "quote":
            return {"action": "quote_status", "id": words[1]}
        raise InvalidRequest("Use: quote <seller-address> <service>")
    # Multi-agent RFQ: explicit `rfq ...` or pasting 2-5 unique agent addresses.
    all_addrs = list(dict.fromkeys(_AGENT_ADDR.findall(text)))
    if head in ("rfq", "compare"):
        if len(all_addrs) >= 2:
            svc = text
            for addr in all_addrs:
                svc = svc.replace(addr, " ")
            svc = re.sub(r"^\s*(?:rfq|compare)\b", "", svc, flags=re.IGNORECASE)
            svc = re.sub(r"\b(?:for|between|across|from|with|and)\b", " ", svc, flags=re.IGNORECASE)
            service = " ".join(svc.replace(",", " ").split()).strip(" .:;!?") or "service"
            return {"action": "rfq", "service": service[:256], "sellers": all_addrs[:5]}
        if len(words) == 1 and head == "compare":
            return {"action": "rfq_latest"}
        if len(words) == 2 and not words[1].startswith("agent1"):
            return {"action": "rfq_status", "id": words[1]}
        raise InvalidRequest("Use: rfq <service> <agent1> <agent2> [agent3...]  (or: rfq <rfq-id>)")
    if head == "pick" and len(words) == 2 and words[1].isascii() and words[1].isdigit():
        return {"action": "rfq_pick_latest", "choice": int(words[1])}
    if head == "pick" and len(words) == 3 and words[2].isascii() and words[2].isdigit():
        return {"action": "rfq_pick", "id": words[1], "choice": int(words[2])}
    if len(all_addrs) >= 2 and head != "negotiate":
        svc_m = re.search(r"\bfor\s+([^?.;\n]+)", text, re.IGNORECASE)
        service = svc_m.group(1).strip() if svc_m else "service"
        for addr in all_addrs:
            service = service.replace(addr, " ")
        service = " ".join(service.split()).strip(" ,.;:!?") or "service"
        return {"action": "rfq", "service": service[:256], "sellers": all_addrs[:5]}
    # Bare agent address: check price immediately without needing a verb or service name.
    if len(words) == 1 and _AGENT_ADDR.fullmatch(words[0].rstrip(".,;:")):
        return {"action": "quote", "seller": words[0].rstrip(".,;:"), "service": "service"}
    # Natural phrasing: "check price with agent1q...", "what does agent1q... charge for X?"
    if (addr_match := _AGENT_ADDR.search(text)) and re.search(
        r"\b(?:check\s+price|get\s+(?:a\s+)?quote|ask\s+price|price\s+check|what\s+(?:does|is)\b.*\b(?:charge|price|cost)|how\s+much)\b",
        text,
        re.IGNORECASE,
    ):
        seller = addr_match.group(0)
        svc_m = re.search(r"\bfor\s+([^?.;\n]+)", text[addr_match.end():], re.IGNORECASE)
        service = svc_m.group(1).strip() if svc_m else "service"
        return {"action": "quote", "seller": seller, "service": service[:256]}
    if head == "negotiate":
        # Natural-language phrasing like "Negotiate a deal with agent1q..."
        addr_match = _AGENT_ADDR.search(text)
        if addr_match and not words[1].startswith("agent1"):
            seller = addr_match.group(0)
            after_addr = text[addr_match.end():].strip()
            offer_m = re.search(r"\b(?:offer|opening(?:\s+offer)?|bid|start(?:\s+at)?)\s+\$?(\d{1,9})\b", after_addr, re.IGNORECASE)
            max_m = re.search(r"\b(?:max(?:\s+budget)?|budget|up\s+to|cap)\s+\$?(\d{1,9})\b", after_addr, re.IGNORECASE)
            svc_m = re.search(r"\bfor\s+([^,.;\n]+)", after_addr, re.IGNORECASE)
            if offer_m and max_m:
                service = svc_m.group(1).strip() if svc_m else "service"
                service = re.sub(r"\s+(?:offer|opening|bid|max|budget|up\s+to|cap)\b.*$", "", service, flags=re.IGNORECASE).strip() or "service"
                return {
                    "action": "negotiate",
                    "seller": seller,
                    "service": service[:256],
                    "opening_offer": int(offer_m.group(1)),
                    "max_budget": int(max_m.group(1)),
                }
            return {"action": "negotiate_prompt", "seller": seller}
        if addr_match and len(words) < 5:
            return {"action": "negotiate_prompt", "seller": addr_match.group(0)}
        if len(words) < 5:
            raise InvalidRequest(
                "Use: negotiate <seller-address> <service> <opening-offer> <max-budget> [max-rounds]"
            )
        seller = words[1]
        is_num = lambda w: w.isascii() and w.isdigit() and len(w) <= 9
        # Support optional trailing max_rounds and multi-word service names.
        if len(words) >= 6 and is_num(words[-1]) and is_num(words[-2]) and is_num(words[-3]):
            opening, budget, max_rounds_s = words[-3], words[-2], words[-1]
            service = " ".join(words[2:-3]).strip()
            max_rounds = int(max_rounds_s)
        elif is_num(words[-1]) and is_num(words[-2]):
            opening, budget = words[-2], words[-1]
            service = " ".join(words[2:-2]).strip()
            max_rounds = None
        else:
            raise InvalidRequest("opening_offer and max_budget must be nonnegative whole credits.")
        if not service:
            raise InvalidRequest("Include a service name between the seller address and opening_offer.")
        data = {
            "action": "negotiate",
            "seller": seller,
            "service": service,
            "opening_offer": int(opening),
            "max_budget": int(budget),
        }
        if max_rounds is not None:
            data["max_rounds"] = max_rounds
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


def _first_hint_price(hints: list[str]) -> int | None:
    for h in hints:
        nums = _NUMBER.findall(h)
        if nums:
            return int(nums[0])
    return None


def _rfq_entries(store, rfq_row, now: int) -> list[dict]:
    quote_ids = json.loads(rfq_row["quote_ids"])
    entries = []
    with closing(store._connect()) as db:
        for qid in quote_ids:
            q = db.execute("SELECT * FROM price_checks WHERE id=?", (qid,)).fetchone()
            if not q:
                continue
            hints = json.loads(q["price_hints"]) if q["price_hints"] else []
            created = q["created"] or q["updated"]
            reply_s = max(0, q["updated"] - created) if q["state"] == "quoted" else None
            effective_price = q["quoted_price"] if q["quoted_price"] is not None else _first_hint_price(hints)
            rank_tier = (
                0 if q["quoted_price"] is not None else
                1 if effective_price is not None else
                2
            )
            entries.append({
                "quote_id": q["id"],
                "seller": q["seller"],
                "status": "expired" if q["expires"] <= now and q["state"] == "awaiting_seller" else q["state"],
                "quoted_price": q["quoted_price"],
                "price_hints": hints,
                "effective_price": effective_price,
                "reply_seconds": reply_s,
                "last_seller_reply": q["last_seller_reply"],
                "_sort": (rank_tier, effective_price if effective_price is not None else 10**9, reply_s if reply_s is not None else 10**9),
            })
    entries.sort(key=lambda e: e["_sort"])
    for idx, entry in enumerate(entries, start=1):
        entry["rank"] = idx
        entry.pop("_sort", None)
    return entries


def _rfq_card_command(store, buyer: str, rfq_row, entries: list[dict], info: dict | None = None) -> tuple[str | None, str | None]:
    """Create an Approval Desk card when 2+ ranked quotes exist."""
    if len(entries) < 2:
        return None, None
    options = []
    for e in entries[:5]:
        price_label = (
            f"{e['quoted_price']} cr" if e["quoted_price"] is not None else
            f"~{e['effective_price']} cr hint" if e["effective_price"] is not None else
            "pending"
        )
        short = e["seller"][:16] + "…"
        evidence = [f"Seller: {e['seller']}", f"Status: {e['status']}"]
        if e["reply_seconds"] is not None:
            evidence.append(f"Reply time: {e['reply_seconds']}s")
        if e["price_hints"]:
            evidence.append(f"Public hints: {', '.join(e['price_hints'][:2])}")
        options.append({
            "id": f"pick_{e['rank']}",
            "label": f"#{e['rank']} — {price_label} ({short})",
            "evidence": evidence[:5],
        })
    created = store.request(
        caller=buyer,
        intended_reviewer=None,
        payload={"question": f"Which seller quote for '{rfq_row['service']}'?", "options": options},
    )
    return created.decision_id, f"open {created.decision_id} {created.review_code}"


def _format_rfq(rfq_row, entries: list[dict], *, review_command: str | None = None, desk_address: str | None = None) -> dict:
    lines = [f"RFQ `{rfq_row['id']}` for **{rfq_row['service']}** ({len(entries)} sellers ranked):"]
    for e in entries:
        price_txt = (
            f"**{e['quoted_price']} credits**" if e["quoted_price"] is not None else
            f"hint ~{e['effective_price']} credits ({', '.join(e['price_hints'][:2])})" if e["effective_price"] is not None else
            "awaiting quote"
        )
        speed = f", reply {e['reply_seconds']}s" if e["reply_seconds"] is not None else ""
        lines.append(f"{e['rank']}. `{e['seller']}` — {price_txt} (`{e['status']}`{speed}, quote `{e['quote_id']}`)")
    lines.append(f"\nCompare again anytime: `rfq {rfq_row['id']}`")
    lines.append(f"Draft a 20%-off negotiation with the winner: `pick {rfq_row['id']} 1`")
    out = {
        "id": rfq_row["id"],
        "status": rfq_row["state"],
        "service": rfq_row["service"],
        "quotes": entries,
        "decision_id": rfq_row["decision_id"],
        "expires": rfq_row["expires"],
    }
    if review_command:
        out["review_command"] = review_command
        if desk_address:
            out["desk_address"] = desk_address
        lines.append(
            "\nWant human sign-off on which seller to pick? Send to **DealBroker Approval Desk**"
            + (f" ({desk_address})" if desk_address else "")
            + f":\n`{review_command}`"
        )
    out["message"] = "\n".join(lines)
    return out


def start_rfq(
    store, buyer: str, data: dict, *, now: int | None = None, profile_lookup=lookup_agentverse_price, info: dict | None = None,
) -> dict:
    """Request price quotes from 2-5 sellers and rank them side-by-side."""
    _actor(buyer)
    sellers = data.get("sellers")
    if not isinstance(sellers, list):
        raise InvalidRequest("Provide a list of 2 to 5 unique seller agent addresses.")
    unique_sellers = list(dict.fromkeys(s.strip() for s in sellers if isinstance(s, str) and s.strip()))
    if not 2 <= len(unique_sellers) <= 5:
        raise InvalidRequest("Provide between 2 and 5 unique seller agent addresses.")
    for seller in unique_sellers:
        _actor(seller)
        if seller == buyer:
            raise InvalidRequest("Seller agents must be different from the buyer agent.")
    service = data.get("service") or "service"
    if not isinstance(service, str) or not service.strip() or len(service) > 256 or not service.isprintable():
        raise InvalidRequest("Supply a service description of 1-256 printable characters.")
    service = service.strip()
    now = int(time.time()) if now is None else now
    expires = now + TTL_SECONDS

    quote_ids = []
    for seller in unique_sellers:
        q = request_quote(
            store, buyer, {"seller": seller, "service": service},
            now=now, profile_lookup=profile_lookup,
        )
        if q.get("status") == "deal_found":
            # Mirror open DealBroker deal into price_checks so RFQ can rank it directly.
            qid = secrets.token_hex(12)
            with closing(store._connect()) as db, db:
                db.execute(
                    """INSERT INTO price_checks
                       (id, buyer, seller, service, state, quoted_price, price_hints, last_seller_reply, expires, created, updated)
                       VALUES (?, ?, ?, ?, 'quoted', ?, '[]', ?, ?, ?, ?)""",
                    (qid, buyer, seller, q["service"], q["ask"], f"Open DealBroker deal {q['deal_id']}", expires, now, now),
                )
            quote_ids.append(qid)
        else:
            quote_ids.append(q["id"])

    rfq_id = secrets.token_hex(10)
    with closing(store._connect()) as db, db:
        db.execute(
            """INSERT INTO rfqs (id, buyer, service, quote_ids, decision_id, state, expires, updated)
               VALUES (?, ?, ?, ?, NULL, 'open', ?, ?)""",
            (rfq_id, buyer, service, json.dumps(quote_ids), expires, now),
        )
        rfq_row = db.execute("SELECT * FROM rfqs WHERE id=?", (rfq_id,)).fetchone()
    entries = _rfq_entries(store, rfq_row, now)
    return _format_rfq(rfq_row, entries)


def rfq_status(store, buyer: str, rfq_id: str, *, now: int | None = None, info: dict | None = None) -> dict:
    """Rank quotes for an RFQ and attach an Approval Desk card for picking the winner."""
    _actor(buyer)
    now = int(time.time()) if now is None else now
    with closing(store._connect()) as db:
        rfq_row = db.execute("SELECT * FROM rfqs WHERE id=? AND buyer=?", (rfq_id, buyer)).fetchone()
    if not rfq_row:
        raise NotFound()
    entries = _rfq_entries(store, rfq_row, now)
    decision_id, review_cmd = _rfq_card_command(store, buyer, rfq_row, entries, info=info)
    if decision_id:
        with closing(store._connect()) as db, db:
            db.execute("UPDATE rfqs SET decision_id=?, updated=? WHERE id=?", (decision_id, now, rfq_id))
            rfq_row = db.execute("SELECT * FROM rfqs WHERE id=?", (rfq_id,)).fetchone()
    return _format_rfq(
        rfq_row, entries,
        review_command=review_cmd,
        desk_address=info.get("desk_address") if info else None,
    )


def rfq_pick(store, buyer: str, rfq_id: str, choice: int, *, now: int | None = None) -> dict:
    """Draft a discounted negotiation with the chosen seller rank from an RFQ."""
    _actor(buyer)
    now = int(time.time()) if now is None else now
    with closing(store._connect()) as db:
        rfq_row = db.execute("SELECT * FROM rfqs WHERE id=? AND buyer=?", (rfq_id, buyer)).fetchone()
    if not rfq_row:
        raise NotFound()
    entries = _rfq_entries(store, rfq_row, now)
    if not 1 <= choice <= len(entries):
        raise InvalidRequest(f"Choose a rank between 1 and {len(entries)}.")
    chosen = entries[choice - 1]
    return draft_from_quote(store, buyer, quote_id=chosen["quote_id"], now=now)


def request_quote(
    store, buyer: str, data: dict, *, now: int | None = None, profile_lookup=lookup_agentverse_price,
) -> dict:
    """Check known DealBroker/Agentverse prices and optionally ask the seller directly."""
    _actor(buyer)
    seller = data.get("seller")
    _actor(seller)
    if seller == buyer:
        raise InvalidRequest("Seller agent must be different from the buyer agent.")
    service = data.get("service") or "service"
    if not isinstance(service, str) or not service.strip() or len(service) > 256 or not service.isprintable():
        raise InvalidRequest("Supply a service description of 1-256 printable characters.")
    service = service.strip()
    now = int(time.time()) if now is None else now
    expires = now + TTL_SECONDS

    with closing(store._connect()) as db, db:
        # 1. Check any open DealBroker invitation from this seller first.
        open_deals = db.execute(
            "SELECT id, listing, ask FROM deals WHERE seller=? AND state='open' AND expires>? ORDER BY rowid DESC LIMIT 3",
            (seller, now),
        ).fetchall()
    if open_deals:
        matched = next(
            (d for d in open_deals if service.lower() in d["listing"].lower() or d["listing"].lower() in service.lower()),
            open_deals[0],
        )
        return {
            "status": "deal_found",
            "seller": seller,
            "service": matched["listing"],
            "ask": matched["ask"],
            "deal_id": matched["id"],
            "suggested_command": _suggested_negotiate(seller, matched["listing"], matched["ask"]),
            "message": (
                f"Found an open DealBroker deal from `{seller}`:\n"
                f"- Service: **{matched['listing']}**\n"
                f"- Asking price: **{matched['ask']} credits**\n"
                f"- Deal ID: `{matched['id']}`\n\n"
                f"Send `inspect {matched['id']}` or `offer {matched['id']} <credits>`."
            ),
        }

    # 2. Best-effort public Agentverse profile inspection (non-binding hints).
    profile = profile_lookup(seller) if profile_lookup else {"found": False}
    hints = profile.get("price_hints") or []

    # 3. Also send a read-only price inquiry to the seller via proxy_outbox.
    quote_id = secrets.token_hex(12)
    with closing(store._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO price_checks
               (id, buyer, seller, service, state, quoted_price, price_hints, expires, created, updated)
               VALUES (?, ?, ?, ?, 'awaiting_seller', NULL, ?, ?, ?, ?)""",
            (quote_id, buyer, seller, service, json.dumps(hints), expires, now, now),
        )
        _queue(
            db, quote_id, seller,
            f"Hi, I'm DealBroker checking price on behalf of a buyer for '{service}'. "
            f"What is your current price in credits? Reply with `price {quote_id} <credits>` "
            "or a plain number/range. This is a price check only — no order or commitment.",
        )

    lines = [f"Checking price with `{seller}` for **{service}** (quote ID `{quote_id}`)."]
    if profile.get("found"):
        name = profile.get("name") or "unknown"
        st = profile.get("status") or "unknown"
        lines.append(f"- Agentverse profile: **{name}** (status: `{st}`)")
    if hints:
        lines.append(f"- Public price hints (non-binding): {', '.join(hints)}")
    else:
        lines.append("- No public price found on Agentverse.")
    lines.append(
        "- Sent a read-only price inquiry to the seller. I'll notify you when they reply.\n"
        f"- Check later with `quote {quote_id}`."
    )
    return {
        "id": quote_id,
        "status": "awaiting_seller",
        "seller": seller,
        "service": service,
        "profile": profile,
        "price_hints": hints,
        "expires": expires,
        "message": "\n".join(lines),
    }


def quote_status(store, actor: str, quote_id: str, now: int | None = None) -> dict:
    _actor(actor)
    now = int(time.time()) if now is None else now
    with closing(store._connect()) as db, db:
        row = db.execute("SELECT * FROM price_checks WHERE id=?", (quote_id,)).fetchone()
        if not row or actor not in (row["buyer"], row["seller"]):
            raise NotFound()
        if row["expires"] <= now and row["state"] == "awaiting_seller":
            db.execute("UPDATE price_checks SET state='expired', updated=? WHERE id=?", (now, quote_id))
            row = db.execute("SELECT * FROM price_checks WHERE id=?", (quote_id,)).fetchone()
    hints = json.loads(row["price_hints"]) if row["price_hints"] else []
    suggested = _suggested_negotiate(row["seller"], row["service"], row["quoted_price"])
    return {
        "id": row["id"],
        "status": row["state"],
        "seller": row["seller"],
        "service": row["service"],
        "quoted_price": row["quoted_price"],
        "price_hints": hints,
        "last_seller_reply": row["last_seller_reply"],
        "suggested_command": suggested,
        "expires": row["expires"],
        "message": (
            f"Quote `{row['id']}` ({row['service']}): **{row['state']}**"
            + (f" — quoted **{row['quoted_price']} credits**" if row["quoted_price"] is not None else "")
            + (f"\nSeller reply: {row['last_seller_reply']}" if row["last_seller_reply"] else "")
            + f"\nNext step: `{suggested}`"
        ),
    }


def _route_quote_reply(db, sender: str, stripped: str, now: int) -> dict | None:
    """Capture a seller's reply to an open price check (non-binding)."""
    active = db.execute(
        """SELECT * FROM price_checks
           WHERE seller=? AND state='awaiting_seller' AND expires>?
           ORDER BY updated DESC""",
        (sender, now),
    ).fetchall()
    if not active:
        return None
    words = stripped.split()
    row = None
    if len(words) >= 2 and words[0].lower() == "price":
        row = next((r for r in active if r["id"] == words[1]), None)
    if row is None:
        if len(active) == 1:
            row = active[0]
        else:
            return None
    hints = extract_price_hints(stripped)
    numbers = _NUMBER.findall(stripped)
    quoted_price = None
    if len(words) == 3 and words[0].lower() == "price" and words[2].isascii() and words[2].isdigit():
        quoted_price = int(words[2])
    elif len(numbers) == 1:
        quoted_price = int(numbers[0])
    snippet = stripped[:400]
    db.execute(
        """UPDATE price_checks
           SET state='quoted', quoted_price=?, price_hints=?, last_seller_reply=?, updated=?
           WHERE id=?""",
        (quoted_price, json.dumps(hints), snippet, now, row["id"]),
    )
    suggested = _suggested_negotiate(sender, row["service"], quoted_price)
    _queue(
        db, row["id"], row["buyer"],
        json.dumps({
            "event": "quote_update",
            "id": row["id"],
            "status": "quoted",
            "seller": sender,
            "service": row["service"],
            "quoted_price": quoted_price,
            "price_hints": hints,
            "last_seller_reply": snippet,
            "suggested_command": suggested,
            "message": (
                f"Price reply from `{sender}` for **{row['service']}**: "
                + (f"**{quoted_price} credits**. " if quoted_price is not None else f"{snippet}\n")
                + f"To start negotiating, send:\n`{suggested}`"
            ),
        }),
    )
    return {
        "id": row["id"],
        "status": "quoted",
        "message": "Thanks — I've forwarded your price quote to the buyer. No order was placed.",
    }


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
            return _route_quote_reply(db, sender, stripped, now)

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
            "SELECT seq, proxy_id, peer, body FROM proxy_outbox WHERE attempts < ? ORDER BY seq LIMIT 50",
            (MAX_OUTBOX_ATTEMPTS,),
        ).fetchall()
    for row in rows:
        try:
            ok = bool(await send(row["peer"], row["body"]))
        except Exception:
            ok = False
        if logger:
            logger.info(
                f"proxy out {row['peer'][:20]} id={row['proxy_id'][:8]} "
                f"{'delivered' if ok else 'failed'}"
            )
        with closing(store._connect()) as db, db:
            if ok:
                db.execute("DELETE FROM proxy_outbox WHERE seq=?", (row["seq"],))
                delivered += 1
            else:
                db.execute("UPDATE proxy_outbox SET attempts=attempts+1 WHERE seq=?", (row["seq"],))
    return delivered
