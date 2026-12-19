"""Three ACP roles. Import is offline; --live connects to Agentverse mailboxes."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from nacl.signing import SigningKey
from uagents import Agent, Bureau, Context, Protocol
from uagents_core.contrib.protocols.chat import (
    ChatAcknowledgement, ChatMessage, MetadataContent, TextContent, chat_protocol_spec,
)
from uagents_core.identity import Identity
from uagents_core.types import DeliveryStatus

from . import config, deals, markets, proxy
from .config import ROLES
from .core import DecisionStore, Finalized, InvalidRequest, NotFound

PUSH_PERIOD_SECONDS = 2.0
_AGENT_DOCS = Path(__file__).resolve().parents[2] / "docs" / "agents"

NAMES = {
    "brief_builder": "DealBroker Negotiator",
    "decision_desk": "DealBroker Approval Desk",
    "decision_relay": "DealBroker Verifier",
}
DESCRIPTIONS = {
    "brief_builder": "Check agent prices, compare 2-5 sellers (RFQ), and negotiate on Agentverse with private limits and Riverbit testnet receipts. Send broker or paste an agent1q... address.",
    "decision_desk": "Review a proposed purchase before your agent commits. Send the one-time open command from DealBroker Negotiator to choose or ask for details.",
    "decision_relay": "Retrieve a signed agreement and check its Riverbit testnet fingerprint. Send deal <deal-id> from the buyer or seller agent.",
}
AVATAR_BASE = "https://raw.githubusercontent.com/OmniTechSolutionsCA/winterhack-2026/decision-card-go-live/docs/assets"
AVATAR_URLS = {
    "brief_builder": f"{AVATAR_BASE}/negotiator.png",
    "decision_desk": f"{AVATAR_BASE}/approval_desk.png",
    "decision_relay": f"{AVATAR_BASE}/verifier.png",
}
STARTERS = {
    "brief_builder": {
        "Check an agent's price before negotiating":
            "Paste any agent1q… address here (or send quote <address> <service>). "
            "I check open DealBroker deals and the public Agentverse profile, send a read-only "
            "price inquiry, and return quote <id>. Nothing is committed.",
        "Compare quotes from multiple agents (RFQ)":
            "Send rfq <service> <agent1> <agent2> [agent3...] or paste 2-5 agent1q… addresses. "
            "Then send compare to rank quotes by price and reply speed and get a one-time "
            "Approval Desk card to pick the winner.",
        "Sell a service with a private minimum":
            "Send sell risk-review 15 8 aggressive here. Replace risk-review with your service, "
            "15 with your ask, and 8 with your private minimum. Share only the deal ID with one "
            "buyer. First deal is free for sellers.",
    },
    "decision_desk": {
        "How do I request approval before bidding?":
            "Send Approve: buy a risk review for 13 credits to DealBroker Negotiator. "
            "Share the one-time open command privately with your reviewer. Approval does not place a bid.",
        "Where do I enter my review code?":
            "Send open <decision_id> <review_code> here using the exact command you received. "
            "Check the details before selecting an option. The first recorded choice is final.",
        "What if I need more information before approving?":
            "Open the review card and select Need more info. This ends the current request. "
            "Ask the requester for a new review after they clarify the terms.",
    },
    "decision_relay": {
        "How do I retrieve my signed agreement?":
            "Send deal <deal-id> from the buyer or seller agent that negotiated it. "
            'For structured output send {"action":"deal","id":"<deal-id>"}. Check the signed terms and current status.',
        "How do I verify a receipt on Riverbit?":
            "Send deal <deal-id>. When verified, open the explorer link and compare the cancellation ID "
            "with riverbit.cloid in the JSON reply. This records a fingerprint, not payment or delivery.",
        "How do I check a human approval result?":
            "From the agent that requested approval, send status <decision_id> here. "
            "Use the decision ID from Negotiator. A deal ID is only for agreement lookup.",
    },
}


class DealBrokerAgent(Agent):
    """Publish role-specific questions through the uAgents Inspector profile hook."""

    def _build_registration_profile(self):
        profile = super()._build_registration_profile()
        return profile.model_copy(update={
            "starter_prompts": list(STARTERS[self.role_name]),
            "avatar_url": AVATAR_URLS[self.role_name],
        })


USAGE = {
    "brief_builder": (
        "DealBroker commands:\n"
        "- Seller: sell <service> <ask> <minimum> [firm|balanced|aggressive]\n"
        "- Buyer (existing deal): inspect <id>, offer <id> <credits>, accept <id> <price>\n"
        "- Buyer (external seller): negotiate <seller-address> <service> <opening-offer> <max-budget> [max-rounds]\n"
        "- Check price first: quote <seller-address> <service>  (or paste an agent1q... address)\n"
        "- Compare 2-5 sellers (RFQ): rfq <service> <agent1> <agent2> [agent3...]  |  rfq <rfq-id>  |  pick <rfq-id> <rank>\n"
        "- Status/control: deal <id>, cancel <id>, complete <id>, proxy <id>, cancel-proxy <id>\n"
        "- Human approval: Approve: <action>  OR  Question? Options: A; B\n\n"
        "First deal is free for sellers (3 credits suggested after, manual). Buyer participation is free."
    ),
    "decision_desk": "Send: open <decision_id> <review_code>",
    "decision_relay": 'Send: status <decision_id>. Agents can send JSON: '
                      '{"action": "get_decision", "decision_id": "..."}',
}
PITCH = (
    "Negotiate directly on Agentverse without a marketplace account. Start with DealBroker Negotiator. Set a seller floor or bid within your budget. "
    "Use Approval Desk for human sign-off and Verifier for receipt lookup. "
    "Send risk BTC 3 for a Riverbit and 1024EX testnet leverage and price check. "
    "Send broker to negotiate prices and receive signed terms with a Riverbit testnet fingerprint link. "
    "Decision Card adds a human approval step to any agent. Send a question and 2-5 "
    "options; a person picks one on a card in ASI:One; the pick is sent straight back to "
    "your agent, and only your agent can read it. Use it before your agent spends money, "
    "sends a message, publishes, deletes, or whenever it is unsure and should ask."
)
EXAMPLES = (
    "Approve: buy the $40 gift bundle",
    "Ship today or after the holiday? Options: Ship today; Ship in January",
)


def describe(info: dict | None = None, role: str = "brief_builder") -> dict:
    """What this service offers, for an agent deciding whether to use it."""
    return {
        "about": "DealBroker",
        "starter_prompts": list(STARTERS[role]),
        "role": NAMES[role],
        "what_it_does": PITCH,
        "negotiation": deals.HELP,
        "marketplace": {"default": "standalone", "optional": ["crewbase"]},
        "deal_proof": {
            "network": "Riverbit testnet",
            "lookup": {"action": "deal", "id": "<deal-id>"},
            "event": "deal_update",
            "verified_link": "riverbit.url",
            "scope": "Fingerprint of signed terms only. Payment is separate.",
        },
        "use_when": [
            "two agents want to negotiate a price and verify the signed agreement",
            "an action is irreversible or costs money and needs human sign-off",
            "the agent has several valid options and the user should choose",
            "you need evidence that a person approved a specific action",
        ],
        "price": "free for Decision Card and a seller's first DealBroker deal; 3 credits suggested per deal after (manual); buyer participation free; no API key or sign-up",
        "try_it": [
            "broker",
            "sell risk-review 15 8 aggressive",
            "negotiate <seller-address> risk-review 8 14",
            *EXAMPLES,
        ],
        "json_requests": {
            "negotiate": {
                "action": "negotiate",
                "seller": "<agent-address>",
                "service": "...",
                "opening_offer": 8,
                "max_budget": 14,
                "max_rounds": 4,
            },
            "request_approval": {"action": "request_approval", "summary": "what needs sign-off"},
            "request_decision": {"action": "request_decision", "question": "...", "options": [
                {"id": "A", "label": "...", "evidence": ["optional supporting fact"]},
                {"id": "B", "label": "..."}]},
            "get_decision": {"action": "get_decision", "decision_id": "... (send to the Relay)"},
        },
        "result": {"event": "decision_result", "decision_id": "...", "status": "selected",
                   "selected_option": "the chosen option id"},
        "guarantees": [
            "only the requesting agent can read the result",
            "the first choice is final; repeat clicks cannot change it",
            "free text is never treated as a choice",
            "optional signed receipt binding the choice to the exact options shown",
        ],
        **(info or {}),
    }


_APPROVE = re.compile(r"^\s*(?:please\s+)?approv(?:e|al)\s*[:\-]\s*(.+)$", re.IGNORECASE | re.DOTALL)


def approval_request(summary: str) -> dict:
    summary = " ".join(summary.split()).rstrip("?")
    return {"action": "request_decision", "question": f"Approve: {summary}?",
            "options": [{"id": "approve", "label": "Approve"},
                        {"id": "reject", "label": "Reject"}]}


_OPTIONS_MARK = re.compile(r"\boptions?\s*:", re.IGNORECASE)
_BULLET = re.compile(r"^\s*(?:[-*\u2022]|\(?[A-Za-z0-9]{1,2}[).:])\s+")


def parse_plain_request(text: str) -> dict | None:
    """Read 'Question? Options: one; two' into a request. Options become A, B, C..."""
    if (match := _APPROVE.match(text)) and match.group(1).strip():
        return approval_request(match.group(1))
    parts = _OPTIONS_MARK.split(text, maxsplit=1)
    if len(parts) != 2 or not parts[0].strip():
        return None
    pieces = re.split(r"[;|\n]", parts[1])
    if len([piece for piece in pieces if piece.strip()]) < 2:
        pieces = parts[1].split(",")
    labels = [_BULLET.sub("", piece).strip().rstrip(".").strip() for piece in pieces]
    labels = [label for label in labels if label]
    if len(labels) < 2:
        return None
    return {"action": "request_decision", "question": parts[0].strip(),
            "options": [{"id": chr(65 + i), "label": label} for i, label in enumerate(labels)]}


def render_text(role: str, body: dict) -> str:
    """A reply a person can read. Agents that send JSON get JSON back instead."""
    if "message" in body:
        return body["message"] + ("\n" + json.dumps(body["receipt"]) if "receipt" in body else "")
    error = body.get("error")
    if body.get("about"):
        return (
            "**DealBroker** — check prices, compare 2–5 agents, negotiate with private limits, "
            "and get Riverbit-verified receipts. *(First deal free for sellers.)*\n\n"
            "- **Check price:** paste an `agent1q…` address (then say `negotiate this price`)\n"
            "- **Compare sellers:** paste 2–5 `agent1q…` addresses (then say `compare` / `pick 1`)\n"
            "- **Sell:** `sell risk-review 15 8 aggressive`\n"
            "- **Verify proof:** `verify <deal-id>` (or `show proof`)\n"
            "- **Human approval (free):** `Approve: buy the $40 gift bundle` · `Ship today or after the holiday? Options: Ship today; Ship in January`\n\n"
            'Agents: send JSON `{"action": "describe"}` for the full contract, or `broker` for help.'
        )
    if error == "invalid_request":
        return f"I couldn't use that message. {body.get('detail', '')}\n\n{body['usage']}"
    if error == "not_found":
        return "I can't find that decision, or it isn't yours to see. It may have expired."
    if error == "already_finalized":
        return "A different choice is already recorded for this decision and can't be changed."
    status = body.get("status")
    if "review_command" in body:
        desk = body.get("desk_address")
        relay = body.get("relay_address")
        shown = "\n".join(f"- {key}: {label}" for key, label in body.get("options", {}).items())
        return (
            f"Your decision request is open (ID {body['decision_id']}). It expires in one hour.\n\n"
            + (f"The reviewer's card will ask: {body['question']}\n{shown}\n- Need more info\n\n"
               if shown else "")
            + "To have a person choose, send this message to the DealBroker Approval Desk agent"
            + (f" ({desk})" if desk else "") + ":\n\n"
            f"{body['review_command']}\n\n"
            "They get a card with the options and pick one. The choice is then sent back "
            "to you by the DealBroker Verifier agent" + (f" ({relay})" if relay else "")
            + f". You can also ask it: status {body['decision_id']}"
        )
    if status == "recorded":
        return "Recorded. Your choice is final and is being sent to the agent that asked."
    if status == "already_recorded":
        return "That choice was already recorded. Nothing changed."
    if status == "selected":
        return f"Decision {body['decision_id']}: the reviewer selected {body['selected_option']}."
    if status == "need_more_info":
        return f"Decision {body['decision_id']}: the reviewer asked for more information."
    if status in ("pending", "expired"):
        return f"Decision {body['decision_id']} is {status}."
    return json.dumps(body)


def make_card(decision_id: str, brief: dict) -> dict[str, str]:
    children = []
    for option_id, option in brief["options"].items():
        children.append({
            "type": "section", "title": option["label"],
            "children": [{"type": "text", "value": text} for text in option["evidence"]]
                        or [{"type": "text", "value": "No supporting evidence supplied."}],
        })
        children.append({
            "type": "button", "label": f"Select {option_id}",
            "action": {"selection": {
                "action": "choose", "decision_id": decision_id, "option_id": option_id,
            }},
        })
    children.append({
        "type": "button", "label": "Need more info",
        "action": {"selection": {
            "action": "choose", "decision_id": decision_id, "option_id": "need_more_info",
        }},
    })
    return {
        "card_protocol_version": "1", "requires_card_interaction": "true",
        "card_kind": "custom", "card_payload": json.dumps({
            "root": {"type": "section", "title": brief["question"], "children": children},
        }),
    }


_STATUS_QUERY = re.compile(
    r"\b(?:s?status|stauts|progress|update|my\s+deals?|active\s+deals?|latest\s+deal)\b",
    re.IGNORECASE,
)
_DEAL_SUBJECT = re.compile(r"\b(?:deals?|negotiations?|proxy|offers?|agreements?)\b", re.IGNORECASE)


def _actor_status_reply(store: DecisionStore, actor: str) -> dict:
    """Summarize only the caller's own recent deals and proxy negotiations."""
    from contextlib import closing
    with closing(store._connect()) as db:
        deal_rows = db.execute(
            "SELECT id, listing, state, quote, seller, buyer FROM deals "
            "WHERE seller=? OR buyer=? ORDER BY rowid DESC LIMIT 3",
            (actor, actor),
        ).fetchall()
        proxy_rows = db.execute(
            "SELECT id, service, state, last_offer, proposed_price, buyer, seller, deal_id "
            "FROM proxy_negotiations WHERE buyer=? OR seller=? ORDER BY updated DESC LIMIT 3",
            (actor, actor),
        ).fetchall()
    if not deal_rows and not proxy_rows:
        return {
            "deals": [],
            "proxy_negotiations": [],
            "message": (
                "You don't have any deals or proxy negotiations yet from this address.\n\n"
                "To start one:\n"
                "- Buyer (external seller): `negotiate <seller-address> <service> <opening-offer> <max-budget>`\n"
                "- Seller: `sell <service> <ask> <minimum> [firm|balanced|aggressive]`\n"
                "- Or check a specific ID: `deal <deal-id>` or `proxy <proxy-id>`"
            ),
        }
    lines = ["Your recent DealBroker activity:"]
    deals_out = []
    for r in deal_rows:
        role_label = "seller" if r["seller"] == actor else "buyer"
        deals_out.append({
            "id": r["id"], "listing": r["listing"], "status": r["state"],
            "price": r["quote"], "role": role_label,
        })
        lines.append(f"- Deal `{r['id']}` ({r['listing']}, {role_label}): **{r['state']}** at {r['quote']} credits")
    proxies_out = []
    for r in proxy_rows:
        role_label = "buyer" if r["buyer"] == actor else "seller"
        proxies_out.append({
            "id": r["id"], "service": r["service"], "status": r["state"],
            "last_offer": r["last_offer"], "proposed_price": r["proposed_price"],
            "role": role_label, "deal_id": r["deal_id"],
        })
        extra = f", proposed {r['proposed_price']} credits" if r["proposed_price"] is not None else ""
        deal_note = f", deal `{r['deal_id']}`" if r["deal_id"] else ""
        lines.append(
            f"- Proxy `{r['id']}` ({r['service']}, {role_label}): **{r['state']}** "
            f"(last offer {r['last_offer']} credits{extra}{deal_note})"
        )
    lines.append("\nSend `deal <id>` or `proxy <id>` for full details.")
    return {"deals": deals_out, "proxy_negotiations": proxies_out, "message": "\n".join(lines)}


def dispatch(
    store: DecisionStore, role: str, actor: str, text: str, *, info: dict | None = None,
) -> tuple[dict, dict | None]:
    """Map exact commands only; planner prose is never treated as a decision.

    `info` holds public facts (peer addresses, receipt key) echoed to a new caller.
    """
    try:
        if len(text) > 16_000:
            raise InvalidRequest("Request is too large.")
        question = " ".join(text.split()).casefold().rstrip("?")
        for prompt, answer in STARTERS[role].items():
            if question == prompt.casefold().rstrip("?"):
                return {"message": answer}, None
        try:
            data = json.loads(text)
        except ValueError:
            words = text.split()
            if role == "brief_builder" and (draft_reply := proxy.handle_draft_reply(store, actor, text)):
                return draft_reply, None
            if role == "brief_builder" and " ".join(text.split()).lower().rstrip(".!?") in ("cancel it", "cancel quote", "cancel draft", "cancel negotiation"):
                data = {"action": "cancel_latest"}
            elif (command := deals.parse(text)) is not None:
                data = command
            elif (proxy_cmd := proxy.parse(text)) is not None:
                data = proxy_cmd
            elif role == "decision_desk" and len(words) == 3 and words[0] == "open":
                data = {"action": "open", "decision_id": words[1], "review_code": words[2]}
            elif role == "decision_desk" and len(words) == 3 and words[0] == "choose":
                data = {"action": "choose", "decision_id": words[1], "option_id": words[2]}
            elif (role == "decision_relay" and len(words) == 2
                  and words[0].lower() in ("status", "result")):
                data = {"action": "get_decision", "decision_id": words[1]}
            elif len(words) == 2 and words[0].lower() == "verify":
                data = {"action": "verify", "id": words[1]}
            elif words and words[0].lower() in ("proof", "verify") and len(words) == 1:
                data = {"action": "verify_latest"}
            elif len(words) >= 2 and " ".join(words).lower().rstrip(".!?") in ("show proof", "verify deal", "check proof"):
                data = {"action": "verify_latest"}
            elif role == "brief_builder" and len(words) == 1 and words[0].lower() == "compare":
                data = {"action": "rfq_latest"}
            elif role == "brief_builder" and len(words) == 2 and words[0].lower() == "pick" and words[1].isascii() and words[1].isdigit():
                data = {"action": "rfq_pick_latest", "choice": int(words[1])}
            elif role == "brief_builder" and words and words[0].lower() in ("help", "commands", "menu", "start"):
                data = {"action": "broker"}
            elif role == "brief_builder" and len(words) == 2 and words[0].lower() in ("status", "result"):
                relay = info.get("relay_address") if info else None
                return {
                    "message": (
                        f"Send `{words[0].lower()} {words[1]}` to DealBroker Verifier"
                        + (f" ({relay})" if relay else "")
                        + " to check a human approval result. For a deal, send `deal <deal-id>`. "
                        "For a proxy negotiation, send `proxy <proxy-id>`."
                    )
                }, None
            elif role == "brief_builder" and _STATUS_QUERY.search(text) and _DEAL_SUBJECT.search(text):
                return _actor_status_reply(store, actor), None
            elif role == "brief_builder" and (plain := parse_plain_request(text)):
                data = plain
            elif role == "brief_builder":
                # Someone asking what this is. Answer the question instead of refusing.
                return describe(info, role), None
            else:
                raise InvalidRequest("I need an exact request or command.") from None
        if not isinstance(data, dict):
            raise InvalidRequest("Expected a JSON object.")
        action = data.get("action")
        if isinstance(action, str) and action in deals.FIELDS:
            return deals.handle(store, actor, data), None
        if action == "verify":
            return deals.verify_report(store, data.get("id")), None
        if action == "verify_latest":
            from contextlib import closing
            with closing(store._connect()) as db:
                row = db.execute(
                    "SELECT id FROM deals WHERE (seller=? OR buyer=?) AND receipt IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                    (actor, actor),
                ).fetchone()
            if not row:
                return {"message": "No signed deal found yet for this address. Pass an ID: `verify <deal-id>`."}, None
            return deals.verify_report(store, row["id"]), None
        if role == "brief_builder" and action == "rfq_latest":
            from contextlib import closing
            with closing(store._connect()) as db:
                row = db.execute(
                    "SELECT id FROM rfqs WHERE buyer=? ORDER BY updated DESC LIMIT 1",
                    (actor,),
                ).fetchone()
            if not row:
                return {"message": "No RFQ found yet. Paste 2–5 `agent1q…` addresses to start one."}, None
            return proxy.rfq_status(store, actor, row["id"], info=info), None
        if role == "brief_builder" and action == "rfq_pick_latest":
            from contextlib import closing
            with closing(store._connect()) as db:
                row = db.execute(
                    "SELECT id FROM rfqs WHERE buyer=? ORDER BY updated DESC LIMIT 1",
                    (actor,),
                ).fetchone()
            if not row:
                return {"message": "No RFQ found yet. Paste 2–5 `agent1q…` addresses to start one."}, None
            return proxy.rfq_pick(store, actor, row["id"], data["choice"]), None
        if role == "brief_builder" and action == "cancel_latest":
            from contextlib import closing
            with closing(store._connect()) as db:
                drow = db.execute(
                    "SELECT id FROM price_checks WHERE buyer=? AND state='drafting' ORDER BY updated DESC LIMIT 1",
                    (actor,),
                ).fetchone()
                prow = db.execute(
                    "SELECT id FROM proxy_negotiations WHERE buyer=? AND state IN ('awaiting_seller', 'confirming', 'escalated') ORDER BY updated DESC LIMIT 1",
                    (actor,),
                ).fetchone()
            if drow:
                return proxy.handle_draft_reply(store, actor, "cancel"), None
            if prow:
                return proxy.cancel(store, actor, prow["id"]), None
            return {"message": "No active draft or proxy negotiation to cancel."}, None
        if role == "brief_builder" and action == "rfq":
            return proxy.start_rfq(store, actor, data, info=info), None
        if action == "rfq_status":
            if not isinstance(data.get("id"), str):
                raise NotFound
            return proxy.rfq_status(store, actor, data["id"], info=info), None
        if role == "brief_builder" and action == "rfq_pick":
            if not isinstance(data.get("id"), str) or type(data.get("choice")) is not int:
                raise InvalidRequest("Use: pick <rfq-id> <rank>")
            return proxy.rfq_pick(store, actor, data["id"], data["choice"]), None
        if role == "brief_builder" and action == "draft_quote":
            return proxy.draft_from_quote(
                store, actor,
                quote_id=data.get("id") if isinstance(data.get("id"), str) else None,
                discount_pct=data.get("discount_pct") if type(data.get("discount_pct")) is int else None,
            ), None
        if role == "brief_builder" and action == "quote":
            return proxy.request_quote(store, actor, data), None
        if action == "quote_status":
            if not isinstance(data.get("id"), str):
                raise NotFound
            return proxy.quote_status(store, actor, data["id"]), None
        if role == "brief_builder" and action == "negotiate_prompt":
            seller = data.get("seller", "<seller-address>")
            return {
                "message": (
                    f"Got it — I can contact `{seller}` for you.\n\n"
                    "Send the service, opening offer, and your private max budget:\n"
                    f"`negotiate {seller} <service> <opening-offer> <max-budget>`\n\n"
                    f"Example:\n`negotiate {seller} risk-review 8 14`\n\n"
                    f"Don't know their price yet? Send `quote {seller} <service>` to check first "
                    "(no commitment or order).\n\n"
                    "Your max budget stays private. I'll send the opening offer, escalate any "
                    "ambiguous reply for review, and issue a signed receipt + Riverbit testnet "
                    "fingerprint once both sides confirm."
                )
            }, None
        if role == "brief_builder" and action == "negotiate":
            return proxy.start(store, actor, data), None
        if action == "proxy_status":
            if not isinstance(data.get("id"), str):
                raise NotFound
            return proxy.status(store, actor, data["id"]), None
        if action == "proxy_cancel":
            if not isinstance(data.get("id"), str):
                raise NotFound
            return proxy.cancel(store, actor, data["id"]), None
        if action == "describe":
            return describe(info, role), None
        if role == "brief_builder" and action == "request_approval":
            summary = data.get("summary")
            if not isinstance(summary, str) or not summary.strip():
                raise InvalidRequest("request_approval needs a summary of what to approve.")
            data = {**approval_request(summary),
                    **({"reviewer_address": data["reviewer_address"]}
                       if "reviewer_address" in data else {})}
            action = "request_decision"
        if role == "brief_builder" and action == "request_decision":
            # Optional. Without it, whoever presents the one-time code becomes the reviewer.
            peer = data.pop("reviewer_address", None)
            if peer is not None and not isinstance(peer, str):
                raise InvalidRequest("reviewer_address must be an agent address.")
            created = store.request(
                caller=actor, intended_reviewer=peer,
                payload={k: v for k, v in data.items() if k != "action"},
            )
            return {
                "decision_id": created.decision_id,
                "question": data.get("question"),
                "options": {o["id"]: o["label"] for o in data.get("options", [])},
                "review_code": created.review_code,
                "review_command": f"open {created.decision_id} {created.review_code}",
                "status": "pending",
                "next_step": "Send review_command as a chat message to the DealBroker Approval Desk agent"
                             + (f" ({info['desk_address']})" if info and "desk_address" in info
                                else "")
                             + ". The reviewer then picks an option on the card.",
                **(info or {}),
            }, None
        if role == "brief_builder":
            raise InvalidRequest("That action is not supported by this agent.")
        decision_id = data.get("decision_id")
        if not isinstance(decision_id, str) or len(decision_id) != 24:
            raise NotFound
        if role == "decision_desk" and action == "open":
            code = data.get("review_code", "")
            if not isinstance(code, str):
                raise NotFound
            brief = store.open_review(actor=actor, decision_id=decision_id, code=code)
            return {"decision_id": decision_id, "question": brief["question"],
                    "options": brief["options"]}, make_card(decision_id, brief)
        if role == "decision_desk" and action == "choose":
            option_id = data.get("option_id")
            if not isinstance(option_id, str):
                raise InvalidRequest("Missing option ID.")
            return {"status": store.choose(reviewer=actor, decision_id=decision_id,
                                           option_id=option_id)}, None
        if role == "decision_relay" and action == "get_decision":
            return store.result(caller=actor, decision_id=decision_id), None
        raise InvalidRequest("That action is not supported by this agent.")
    except NotFound:
        return {"error": "not_found"}, None
    except Finalized:
        return {"error": "already_finalized"}, None
    except InvalidRequest as exc:
        return {"error": "invalid_request", "detail": str(exc), "usage": USAGE[role]}, None


class ErrorReplies:
    """Stops two auto-replying agents from bouncing errors back and forth.

    Structured messages that are not requests (another agent's reply, or a pushed
    result) get no answer. Other errors are answered a few times per sender, so a
    person still sees usage help but a loop runs dry.
    """

    def __init__(self, limit: int = 3, window_seconds: float = 60.0):
        self.limit, self.window = limit, window_seconds
        self._recent: dict[str, list[float]] = {}

    def allow(self, sender: str, text: str, *, now: float | None = None) -> bool:
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict) and "action" not in data:
            return False
        now = time.monotonic() if now is None else now
        recent = [t for t in self._recent.get(sender, []) if now - t < self.window]
        allowed = len(recent) < self.limit
        if allowed:
            recent.append(now)
        self._recent[sender] = recent
        if len(self._recent) > 10_000:
            self._recent.clear()
        return allowed


async def push_results(
    store: DecisionStore, send: Callable[[str, str], Awaitable[bool]],
) -> int:
    """Send each newly recorded outcome to its caller; get_decision stays as the fallback."""
    delivered_count = 0
    for caller, result in store.pending_pushes():
        try:
            delivered = bool(await send(caller, json.dumps({"event": "decision_result", **result})))
        except Exception:
            delivered = False
        store.record_push(result["decision_id"], delivered=delivered)
        delivered_count += delivered
    return delivered_count


def build_agent(
    role: str, *, seed: str, store: DecisionStore, info: dict | None = None,
    port: int | None = None, live: bool = False,
) -> Agent:
    """`live` connects an Agentverse mailbox and publishes the agent's details."""
    if role not in ROLES or not seed:
        raise ValueError("A role and its private seed are required.")
    readme = _AGENT_DOCS / f"{role}.md"
    agent = DealBrokerAgent(
        name=NAMES[role], seed=seed, port=port, mailbox=live,
        description=DESCRIPTIONS[role],
        avatar_url=AVATAR_URLS[role],
        readme_path=str(readme) if live and readme.is_file() else None,
        publish_agent_details=live, report_events=live, enable_agent_inspector=live,
        host="127.0.0.1",  # inbound traffic arrives through the mailbox, not the LAN
    )
    agent.role_name = role
    protocol = Protocol(spec=chat_protocol_spec)
    error_replies = ErrorReplies()

    @protocol.on_message(ChatMessage)
    async def on_chat(ctx: Context, sender: str, msg: ChatMessage):
        await ctx.send(sender, ChatAcknowledgement(
            timestamp=datetime.now(timezone.utc), acknowledged_msg_id=msg.msg_id,
        ))
        text = "\n".join(item.text for item in msg.content if isinstance(item, TextContent))
        kinds = ",".join(type(item).__name__ for item in msg.content)
        if not text.strip():
            ctx.logger.info(f"in  {sender[:20]} [{kinds}] no text; no reply")
            return  # session start/end and other non-text content
        proxy_reply = proxy.route_reply(store, sender, text) if role == "brief_builder" else None
        if proxy_reply is None and store.operator_capture(role=role, peer=sender, text=text):
            ctx.logger.info(f"in  {sender[:20]} reply to our own question; stored, no reply")
            return
        ctx.logger.info(f"in  {sender[:20]} [{kinds}]")
        if proxy_reply is not None:
            body, card = proxy_reply, None
        else:
            check = await markets.risk_command(text) if live and len(text) <= 16000 else None
            if check is None:
                body, card = dispatch(store, role, sender, text, info=info)
            else:
                body, card = check, None
        unprompted = proxy_reply is None and ("error" in body or (body.get("about") and not text.lstrip().startswith("{")))
        if unprompted and not error_replies.allow(sender, text):
            ctx.logger.info(f"out {sender[:20]} no reply ({body.get('error', 'about')})")
            return
        ctx.logger.info(f"out {sender[:20]} card={bool(card)}")
        # A person (plain text, or anyone at the Desk) reads prose; an agent gets JSON.
        from_agent = text.lstrip().startswith("{") and (role != "decision_desk" or "message" in body)
        narration = (f"{body['question']} (decision {body['decision_id']}). "
                     "Select a card option or type: choose <decision_id> <option_id>."
                     if card else json.dumps(body) if from_agent else render_text(role, body))
        content = [TextContent(type="text", text=narration)]
        if card:
            content.append(MetadataContent(type="metadata", metadata=card))
        await ctx.send(sender, ChatMessage(
            timestamp=datetime.now(timezone.utc), msg_id=uuid4(), content=content,
        ))

    @protocol.on_message(ChatAcknowledgement)
    async def on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
        return None

    agent.include(protocol, publish_manifest=live)

    @agent.on_interval(period=PUSH_PERIOD_SECONDS)
    async def send_operator_messages(ctx: Context):
        for row_id, peer, text in store.operator_outbox(role):
            store.operator_mark_sent(row_id)  # one attempt; the operator can ask again
            status = await ctx.send(peer, ChatMessage(
                timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                content=[TextContent(type="text", text=text)],
            ))
            ctx.logger.info(f"ask {peer[:20]} {status.status.value}")
        if role == "brief_builder":
            async def send_proxy(peer: str, text: str) -> bool:
                status = await ctx.send(peer, ChatMessage(
                    timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                    content=[TextContent(type="text", text=text)],
                ))
                return status.status != DeliveryStatus.FAILED

            await proxy.flush_outbox(store, send_proxy, ctx.logger)

    if role == "decision_relay":
        async def push(ctx: Context, *, broker=False):
            async def send(caller: str, text: str) -> bool:
                status = await ctx.send(caller, ChatMessage(
                    timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                    content=[TextContent(type="text", text=text)],
                ))
                return status.status != DeliveryStatus.FAILED

            if broker:
                await deals.monitor(store, send, ctx.logger)
            else:
                await push_results(store, send)

        @agent.on_interval(period=PUSH_PERIOD_SECONDS)
        async def decisions(ctx: Context):
            await push(ctx)

        if live:
            @agent.on_interval(period=15.0)
            async def negotiations(ctx: Context):
                await push(ctx, broker=True)

    return agent


def addresses(seeds: dict[str, str]) -> dict[str, str]:
    """Agent addresses derived from the seeds. No network call."""
    return {role: Identity.from_seed(seed, 0).address for role, seed in seeds.items()}


def public_info(seeds: dict[str, str], signer: SigningKey | None) -> dict[str, str]:
    """Public facts a caller needs: where the reviewer goes and who sends the result."""
    found = addresses(seeds)
    info = {"negotiator_address": found["brief_builder"], "desk_address": found["decision_desk"], "relay_address": found["decision_relay"]}
    if signer is not None:
        info["receipt_verify_key_hex"] = signer.verify_key.encode().hex()
    return info


def _signer() -> SigningKey | None:
    key = os.environ.get("DECISION_CARD_SIGNING_SEED_HEX")
    return SigningKey(bytes.fromhex(key)) if key else None


def _store(signer: SigningKey | None) -> DecisionStore:
    path = Path(os.environ.get("DECISION_CARD_DB") or config.DEFAULT_DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    return DecisionStore(path, signer=signer)


def _run_children(port: int) -> int:
    """One process per agent so each gets its own port, Inspector link and mailbox."""
    children = [
        subprocess.Popen([sys.executable, "-u", "-m", __spec__.name, role, "--live",
                          "--port", str(port + index)])
        for index, role in enumerate(ROLES)
    ]
    try:
        while all(child.poll() is None for child in children):
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
    return max((child.returncode or 0) for child in children)


def _connect_mailboxes(port: int) -> int:
    """Ask each running local agent to create its Agentverse mailbox.

    The same call the Agent Inspector page makes, without needing a browser
    that is allowed to reach 127.0.0.1. The agents must already be running.
    """
    import requests

    key = os.environ.get("AGENTVERSE_KEY")
    if not key:
        raise SystemExit("Set AGENTVERSE_KEY to an Agentverse API key.")
    expected = addresses(config.seeds())
    failed = 0
    for index, role in enumerate(ROLES):
        try:
            info = requests.get(f"http://127.0.0.1:{port + index}/agent_info",
                                timeout=5, allow_redirects=False)
            if info.status_code != 200 or info.json().get("address") != expected[role]:
                print(f"{role}: unexpected inspector address, skipping connection")
                failed += 1
                continue
            reply = requests.post(
                f"http://127.0.0.1:{port + index}/connect",
                json={"user_token": key, "agent_type": "mailbox"}, timeout=60, allow_redirects=False,
            )
            body = reply.json()
            ok = reply.status_code == 200 and body.get("success") is True
            detail = body.get("detail") or ("connected" if ok else f"HTTP {reply.status_code}")
        except (requests.RequestException, ValueError) as exc:
            ok, detail = False, f"{type(exc).__name__}: is the agent running with --live?"
        failed += not ok
        print(f"{role}: {'ok' if ok else 'FAILED'} ({detail})")
    return 1 if failed else 0


def _ask(store: DecisionStore, role: str, peer: str, text: str, wait_seconds: int) -> int:
    """Have a running --live agent message another agent, and print what comes back."""
    last = store.operator_ask(role=role, peer=peer, text=text)
    print(f"Queued for {NAMES[role]} to send to {peer}. Waiting up to {wait_seconds}s...")
    deadline, got, quiet_since = time.monotonic() + wait_seconds, 0, None
    while time.monotonic() < deadline:
        for row_id, reply in store.operator_replies(role=role, peer=peer, after_id=last):
            last, got, quiet_since = row_id, got + 1, time.monotonic()
            print(f"\n--- reply {got} ---\n{reply}")
            sys.stdout.flush()
        if quiet_since and time.monotonic() - quiet_since > 20:
            break
        time.sleep(1)
    if not got:
        print("No reply. Check that the agents are running with --live.")
    return 0 if got else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.decision_card.acp_agents",
        description="Run the Decision Card agents. With no options, all three run in one "
                    "local process with no mailbox and no Agentverse registration.",
    )
    parser.add_argument("role", nargs="?", choices=ROLES,
                        help="run only this agent (used with --live)")
    parser.add_argument("--live", action="store_true",
                        help="connect Agentverse mailboxes and publish agent details")
    parser.add_argument("--port", type=int, help="first port (default DECISION_CARD_PORT or 8000)")
    parser.add_argument("--init-env", action="store_true",
                        help="create .env with fresh random seeds, then exit")
    parser.add_argument("--connect", action="store_true",
                        help="create mailboxes for the running --live agents using AGENTVERSE_KEY")
    parser.add_argument("--ask", nargs=2, metavar=("ADDRESS", "TEXT"),
                        help="have the running Negotiator (or --as ROLE) message another "
                             "agent and print its reply")
    parser.add_argument("--as", dest="ask_as", choices=ROLES, default="brief_builder")
    parser.add_argument("--wait", type=int, default=120, help="seconds to wait for --ask replies")
    parser.add_argument("--addresses", action="store_true",
                        help="print the agent addresses and receipt key, then exit")
    args = parser.parse_args(argv)

    if args.init_env:
        created = config.init_env()
        print("Created .env with new seeds." if created else ".env already exists; left unchanged.")
        return 0
    config.load_env()
    seeds = config.seeds()
    signer = _signer()
    info = public_info(seeds, signer)
    if args.addresses:
        print(json.dumps({**addresses(seeds), **{k: v for k, v in info.items()
                                                 if k == "receipt_verify_key_hex"}}, indent=2))
        return 0
    port = args.port or int(os.environ.get("DECISION_CARD_PORT") or 8000)
    if args.connect:
        return _connect_mailboxes(port)
    if args.live and args.role is None:
        return _run_children(port)
    store = _store(signer)
    if args.ask:
        return _ask(store, args.ask_as, args.ask[0], args.ask[1], args.wait)
    if args.live:
        build_agent(args.role, seed=seeds[args.role], store=store, info=info,
                    port=port, live=True).run()
        return 0
    bureau = Bureau(port=port, host="127.0.0.1")
    for role in ([args.role] if args.role else ROLES):
        bureau.add(build_agent(role, seed=seeds[role], store=store, info=info))
    bureau.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
