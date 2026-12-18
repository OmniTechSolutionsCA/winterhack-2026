"""Three ACP roles. Import is offline; only run with an approved configuration."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from nacl.signing import SigningKey
from uagents import Agent, Bureau, Context, Protocol
from uagents_core.contrib.protocols.chat import (
    ChatAcknowledgement, ChatMessage, MetadataContent, TextContent, chat_protocol_spec,
)

from .core import DecisionStore, Finalized, InvalidRequest, NotFound

ROLES = ("brief_builder", "decision_desk", "decision_relay")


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


def dispatch(store: DecisionStore, role: str, actor: str, text: str) -> tuple[dict, dict | None]:
    """Map exact commands only; planner prose is never treated as a decision."""
    try:
        if len(text) > 16_000:
            raise InvalidRequest("Request is too large.")
        try:
            data = json.loads(text)
        except ValueError:
            words = text.split()
            if role == "decision_desk" and len(words) == 3 and words[0] == "open":
                data = {"action": "open", "decision_id": words[1], "review_code": words[2]}
            elif role == "decision_desk" and len(words) == 3 and words[0] == "choose":
                data = {"action": "choose", "decision_id": words[1], "option_id": words[2]}
            else:
                raise InvalidRequest("Use an exact JSON request or command.") from None
        if not isinstance(data, dict):
            raise InvalidRequest("Expected a JSON object.")
        action = data.get("action")
        if role == "brief_builder" and action == "request_decision":
            peer = data.pop("reviewer_address", None)
            if not isinstance(peer, str):
                raise InvalidRequest("Supply the intended reviewer address.")
            created = store.request(
                caller=actor, intended_reviewer=peer,
                payload={k: v for k, v in data.items() if k != "action"},
            )
            return {
                "decision_id": created.decision_id,
                "review_code": created.review_code,
                "status": "pending",
            }, None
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
        return {"error": "invalid_request", "detail": str(exc)}, None


def build_agent(role: str, *, seed: str, store: DecisionStore) -> Agent:
    if role not in ROLES or not seed:
        raise ValueError("A role and its private seed are required.")
    agent = Agent(name=role, seed=seed)
    protocol = Protocol(spec=chat_protocol_spec)

    @protocol.on_message(ChatMessage)
    async def on_chat(ctx: Context, sender: str, msg: ChatMessage):
        await ctx.send(sender, ChatAcknowledgement(
            timestamp=datetime.now(timezone.utc), acknowledged_msg_id=msg.msg_id,
        ))
        text = "\n".join(item.text for item in msg.content if isinstance(item, TextContent))
        body, card = dispatch(store, role, sender, text)
        narration = (f"{body['question']} (decision {body['decision_id']}). "
                     "Select a card option or type: choose <decision_id> <option_id>."
                     if card else json.dumps(body))
        content = [TextContent(type="text", text=narration)]
        if card:
            content.append(MetadataContent(type="metadata", metadata=card))
        await ctx.send(sender, ChatMessage(
            timestamp=datetime.now(timezone.utc), msg_id=uuid4(), content=content,
        ))

    @protocol.on_message(ChatAcknowledgement)
    async def on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
        return None

    agent.include(protocol)
    return agent


def main() -> None:
    # No secrets are provided or loaded by default. Keep the database outside Git.
    seeds = [os.environ[f"DECISION_CARD_{role.upper()}_SEED"] for role in ROLES]
    if len(set(seeds)) != len(ROLES):
        raise ValueError("Use three different seeds.")
    key = os.environ.get("DECISION_CARD_SIGNING_SEED_HEX")
    store = DecisionStore(Path(os.environ["DECISION_CARD_DB"]),
                          signer=SigningKey(bytes.fromhex(key)) if key else None)
    bureau = Bureau(port=int(os.getenv("DECISION_CARD_PORT", "8000")))
    for role, seed in zip(ROLES, seeds, strict=True):
        bureau.add(build_agent(role, seed=seed, store=store))
    bureau.run()


if __name__ == "__main__":
    main()
