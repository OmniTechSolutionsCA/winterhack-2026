"""Run the three role dispatchers with simulated identities; no network."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from nacl.signing import SigningKey

from .acp_agents import dispatch, push_results
from .core import DecisionStore


def run_demo() -> dict:
    with TemporaryDirectory() as folder:
        store = DecisionStore(Path(folder) / "state.sqlite3", signer=SigningKey.generate())
        request = {
            "action": "request_decision",
            "reviewer_address": "reviewer-demo",
            "question": "Which quote includes teardown at the lower total?",
            "options": [
                {"id": "A", "label": "A — $1,150", "evidence": ["$900 + $250 teardown"]},
                {"id": "B", "label": "B — $1,050", "evidence": ["Teardown included"]},
            ],
        }
        pending, _ = dispatch(store, "brief_builder", "caller-a", json.dumps(request))
        second, _ = dispatch(store, "brief_builder", "caller-b", json.dumps(request))
        decision_id = pending["decision_id"]
        _, card = dispatch(
            store, "decision_desk", "reviewer-demo",
            f"open {decision_id} {pending['review_code']}",
        )
        if not card:
            raise RuntimeError("Review card not rendered.")
        payload = json.loads(card["card_payload"])
        choice = next(e["action"]["selection"] for e in payload["root"]["children"]
                      if e.get("action", {}).get("selection", {}).get("option_id") == "B")
        choice_result, _ = dispatch(store, "decision_desk", "reviewer-demo", json.dumps(choice))
        pushed: list[tuple[str, dict]] = []

        async def deliver(caller: str, text: str) -> bool:
            pushed.append((caller, json.loads(text)))
            return True

        # A private loop: asyncio.run would clear the thread's loop that uAgents expects.
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(push_results(store, deliver))
        finally:
            loop.close()
        poll = json.dumps({"action": "get_decision", "decision_id": decision_id})
        requester_result, _ = dispatch(store, "decision_relay", "caller-a", poll)
        other_result, _ = dispatch(store, "decision_relay", "caller-b", poll)
        second_poll = json.dumps({"action": "get_decision", "decision_id": second["decision_id"]})
        separate_result, _ = dispatch(store, "decision_relay", "caller-b", second_poll)
        output = {
            "card_protocol": card["card_protocol_version"], "record": choice_result["status"],
            "caller_a": requester_result["selected_option"],
            "pushed_to": [caller for caller, _ in pushed],
            "pushed_option": pushed[0][1].get("selected_option") if pushed else None,
            "caller_b_attempt_on_a": other_result["error"],
            "caller_b_own": separate_result["status"],
            "signed_receipt_returned": bool(requester_result.get("receipt")),
        }
        if output != {"card_protocol": "1", "record": "recorded", "caller_a": "B",
                      "pushed_to": ["caller-a"], "pushed_option": "B",
                      "caller_b_attempt_on_a": "not_found", "caller_b_own": "pending",
                      "signed_receipt_returned": True}:
            raise RuntimeError("Round trip did not meet acceptance criteria.")
        return output


if __name__ == "__main__":
    print("LOCAL SIMULATION — no ASI:One session or marketplace calls")
    print(json.dumps(run_demo(), indent=2))
