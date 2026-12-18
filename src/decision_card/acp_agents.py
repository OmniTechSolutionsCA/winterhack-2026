"""Three ACP roles. Import is offline; --live connects to Agentverse mailboxes."""
from __future__ import annotations

import argparse
import json
import os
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

from . import config
from .config import ROLES
from .core import DecisionStore, Finalized, InvalidRequest, NotFound

PUSH_PERIOD_SECONDS = 2.0
_AGENT_DOCS = Path(__file__).resolve().parents[2] / "docs" / "agents"

DESCRIPTIONS = {
    "brief_builder": "Decision Card: send a question and 2-5 options, get a human's choice back.",
    "decision_desk": "Decision Card: where the human reviewer opens a request and chooses.",
    "decision_relay": "Decision Card: returns the recorded choice to the agent that asked.",
}
USAGE = {
    "brief_builder": 'Send JSON: {"action": "request_decision", "question": "...", '
                     '"options": [{"id": "A", "label": "..."}, {"id": "B", "label": "..."}]}',
    "decision_desk": "Send: open <decision_id> <review_code>",
    "decision_relay": 'Send JSON: {"action": "get_decision", "decision_id": "..."}',
}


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


def dispatch(
    store: DecisionStore, role: str, actor: str, text: str, *, info: dict | None = None,
) -> tuple[dict, dict | None]:
    """Map exact commands only; planner prose is never treated as a decision.

    `info` holds public facts (peer addresses, receipt key) echoed to a new caller.
    """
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
                "review_code": created.review_code,
                "review_command": f"open {created.decision_id} {created.review_code}",
                "status": "pending",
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
    agent = Agent(
        name=role, seed=seed, port=port, mailbox=live,
        description=DESCRIPTIONS[role],
        readme_path=str(readme) if live and readme.is_file() else None,
        publish_agent_details=live, report_events=live, enable_agent_inspector=live,
    )
    protocol = Protocol(spec=chat_protocol_spec)
    error_replies = ErrorReplies()

    @protocol.on_message(ChatMessage)
    async def on_chat(ctx: Context, sender: str, msg: ChatMessage):
        await ctx.send(sender, ChatAcknowledgement(
            timestamp=datetime.now(timezone.utc), acknowledged_msg_id=msg.msg_id,
        ))
        text = "\n".join(item.text for item in msg.content if isinstance(item, TextContent))
        if not text.strip():
            return  # session start/end and other non-text content
        body, card = dispatch(store, role, sender, text, info=info)
        if "error" in body and not error_replies.allow(sender, text):
            return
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

    agent.include(protocol, publish_manifest=live)

    if role == "decision_relay":
        @agent.on_interval(period=PUSH_PERIOD_SECONDS)
        async def push(ctx: Context):
            async def send(caller: str, text: str) -> bool:
                status = await ctx.send(caller, ChatMessage(
                    timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                    content=[TextContent(type="text", text=text)],
                ))
                return status.status != DeliveryStatus.FAILED

            await push_results(store, send)

    return agent


def addresses(seeds: dict[str, str]) -> dict[str, str]:
    """Agent addresses derived from the seeds. No network call."""
    return {role: Identity.from_seed(seed, 0).address for role, seed in seeds.items()}


def public_info(seeds: dict[str, str], signer: SigningKey | None) -> dict[str, str]:
    """Public facts a caller needs: where the reviewer goes and who sends the result."""
    found = addresses(seeds)
    info = {"desk_address": found["decision_desk"], "relay_address": found["decision_relay"]}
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
        subprocess.Popen([sys.executable, "-m", __spec__.name, role, "--live",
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
    if args.live and args.role is None:
        return _run_children(port)
    store = _store(signer)
    if args.live:
        build_agent(args.role, seed=seeds[args.role], store=store, info=info,
                    port=port, live=True).run()
        return 0
    bureau = Bureau(port=port)
    for role in ([args.role] if args.role else ROLES):
        bureau.add(build_agent(role, seed=seeds[role], store=store, info=info))
    bureau.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
