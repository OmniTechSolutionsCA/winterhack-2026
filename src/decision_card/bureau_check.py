"""Run the real uAgents runtime locally: a caller and a reviewer agent drive our three.

No mailbox and no Agentverse registration. Proves the chat handlers, the card
metadata and the result push work outside the dispatcher-only simulation.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from nacl.signing import SigningKey
from uagents import Agent, Bureau, Context, Protocol
from uagents_core.contrib.protocols.chat import (
    ChatAcknowledgement, ChatMessage, MetadataContent, TextContent, chat_protocol_spec,
)

from .acp_agents import ROLES, addresses, build_agent, public_info
from .core import DecisionStore

TIMEOUT_SECONDS = 20


def _chat(text: str) -> ChatMessage:
    return ChatMessage(timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                       content=[TextContent(type="text", text=text)])


def _peer(name: str, on_text) -> Agent:
    agent = Agent(name=name, seed=f"bureau check {name} {uuid4()}", publish_agent_details=False,
                  report_events=False, enable_agent_inspector=False)
    protocol = Protocol(spec=chat_protocol_spec)

    @protocol.on_message(ChatMessage)
    async def on_chat(ctx: Context, sender: str, msg: ChatMessage):
        text = "\n".join(i.text for i in msg.content if isinstance(i, TextContent))
        cards = [i.metadata for i in msg.content if isinstance(i, MetadataContent)]
        await on_text(ctx, sender, text, cards[0] if cards else None)

    @protocol.on_message(ChatAcknowledgement)
    async def on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
        return None

    agent.include(protocol)
    return agent


def main() -> int:
    print("LOCAL RUNTIME CHECK — real uAgents messaging, no ASI:One or Agentverse")
    seen: dict = {}
    with TemporaryDirectory() as folder:
        signer = SigningKey.generate()
        store = DecisionStore(Path(folder) / "state.sqlite3", signer=signer)
        seeds = {role: f"bureau check {role} {uuid4()}" for role in ROLES}
        ours = addresses(seeds)
        info = public_info(seeds, signer)

        async def caller_got(ctx, sender, text, card):
            body = json.loads(text)
            if sender == ours["brief_builder"] and body.get("status") == "open":
                await ctx.send(reviewer.address, _chat(f"offer {body['id']} 5"))
            elif sender == ours["brief_builder"]:
                seen["request_reply_has_addresses"] = body.get("desk_address") == ours["decision_desk"]
                await ctx.send(reviewer.address, _chat(body["review_command"]))  # private hand-off
            elif sender == ours["decision_relay"] and body.get("event") == "decision_result":
                seen["pushed_option"] = body.get("selected_option")
                seen["pushed_receipt"] = bool(body.get("receipt"))

        async def reviewer_got(ctx, sender, text, card):
            if sender == caller.address:
                await ctx.send(ours["decision_desk"], _chat(text))
            elif text.startswith("Countered at 13 credits"):
                ident = text.split("accept ")[1].split()[0]
                await ctx.send(sender, _chat(json.dumps({"action":"offer", "id":ident, "price":9})))
            elif text.startswith("{") and "receipt" in text:
                seen["agreement"] = json.loads(text)["receipt"]["terms"]["credits"]
            elif card:
                root = json.loads(card["card_payload"])["root"]
                pick = next(c["action"]["selection"] for c in root["children"]
                            if c.get("action", {}).get("selection", {}).get("option_id") == "B")
                seen["card_shown"] = True
                await ctx.send(sender, _chat(json.dumps(pick)))
            else:
                seen["choice_reply"] = "recorded" if text.startswith("Recorded.") else text

        caller, reviewer = _peer("caller", caller_got), _peer("reviewer", reviewer_got)

        @caller.on_event("startup")
        async def start(ctx: Context):
            await ctx.send(ours["brief_builder"], _chat(json.dumps({
                "action": "sell", "listing": str(uuid4()), "ask": 15, "minimum": 8,
                "strategy": "aggressive",
            })))
            await ctx.send(ours["brief_builder"], _chat(json.dumps({
                "action": "request_decision",
                "question": "Which quote includes teardown at the lower total?",
                "options": [
                    {"id": "A", "label": "A — $1,150", "evidence": ["$900 + $250 teardown"]},
                    {"id": "B", "label": "B — $1,050", "evidence": ["Teardown included"]},
                ],
            })))

        started = datetime.now(timezone.utc)
        expected = {"agreement": 9, "request_reply_has_addresses": True, "card_shown": True,
                    "choice_reply": "recorded", "pushed_option": "B", "pushed_receipt": True}

        @caller.on_interval(period=0.5)
        async def watchdog(ctx: Context):
            late = (datetime.now(timezone.utc) - started).total_seconds() > TIMEOUT_SECONDS
            if seen == expected or late:
                print(json.dumps(seen, indent=2))
                print("PASS" if seen == expected else "FAIL: timed out")
                sys.stdout.flush()
                os._exit(0 if seen == expected else 1)

        bureau = Bureau(port=int(os.environ.get("DECISION_CARD_CHECK_PORT") or 8799),
                        log_level="WARNING")
        for role in ROLES:
            bureau.add(build_agent(role, seed=seeds[role], store=store, info=info))
        bureau.add(caller)
        bureau.add(reviewer)
        bureau.run()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
