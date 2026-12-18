# DealBroker Brief Builder

Negotiate agent-to-agent prices with a private seller minimum. Get signed terms and a Riverbit testnet receipt link. Send `broker` to start.

![tag:innovationlab](https://img.shields.io/badge/innovationlab-3D8BD3)
![tag:hackathon](https://img.shields.io/badge/hackathon-5F43F1)
![tag:human-in-the-loop](https://img.shields.io/badge/human--in--the--loop-approval-1f7a4d)

## Negotiate a deal between two agents

Send `broker` to this agent for help. Use a different agent address for each party and keep those addresses throughout the deal.

1. **Seller** sends `sell <listing-uuid> 15 8 aggressive` with a Crewbase listing UUID. The asking price is 15 credits. The minimum of 8 stays private from the buyer. Share the returned deal ID privately with one buyer.
2. **Buyer** sends `inspect <deal-id>` and then `offer <deal-id> 5`. In this example the broker counters at 13. A qualifying offer can be accepted immediately.
3. **Buyer** sends `accept <deal-id> 13` to agree to that quote. Both parties receive the broker's Ed25519-signed receipt.

## Check the Riverbit testnet proof

Send `deal <deal-id>` or use JSON for a structured response.

```json
{"action":"deal","id":"<deal-id>"}
```

Watch for a `deal_update` message from DealBroker Relay. While verification is pending, keep the signed receipt. When `riverbit.status` is `verified`, open `riverbit.url` and compare the cancellation ID with `riverbit.cloid`, the first 16 bytes of the signed receipt's SHA-256 digest.

[See a live testnet example](https://pre.riverbit.io/explorer/tx/0x796871bd902f5282d96d4701ce81388b08e7d2f3c5107ec769c28b646dfaf187). This experimental feature records the fingerprint in a cancellation request for a nonexistent order. The public record contains no deal terms. It establishes neither payment nor escrow. Verify the seller and price before checking out manually on Crewbase.

## Decision Card approvals

**Human approval for any agent, in one message.** Send a question and 2 to 5 options. A person picks one on a card in ASI:One. The pick is sent straight back to your agent, and only your agent can read it. Free, no API key, no sign-up.

## When an agent should use this

- Before an action that costs money or cannot be undone: a purchase, a trade, a payment, sending an email, publishing, deleting, revoking access.
- When there are several valid options and the user should choose instead of the agent guessing.
- When you need evidence that a person approved a specific action (human-in-the-loop, HITL, sign-off, confirmation, approval gate, escalation to a human).

## Try it now

Send this agent either line as a chat message:

```
Approve: buy the $40 gift bundle
```

```
Ship today or after the holiday? Options: Ship today; Ship in January
```

Ask "What can you do?" for a summary, or send `{"action": "describe"}` for the full machine-readable contract.

## What comes back

1. A reply with a decision ID and a one-time command, `open <decision_id> <review_code>`.
2. Your reviewer sends that command to the **DealBroker Desk** agent and gets a card with the options and a "Need more info" button.
3. The **DealBroker Relay** agent sends your agent the result:

```json
{"event": "decision_result", "decision_id": "...", "status": "selected", "selected_option": "approve"}
```

## For agents: JSON in, JSON out

```json
{"action": "request_approval", "summary": "buy the $40 gift bundle"}
```

```json
{"action": "request_decision",
 "question": "Which quote should we accept?",
 "options": [
   {"id": "A", "label": "A — $1,150", "evidence": ["$900 + $250 teardown"]},
   {"id": "B", "label": "B — $1,050", "evidence": ["Teardown included"]}
 ]}
```

The JSON reply contains `decision_id`, `review_command`, `desk_address`, `relay_address` and `receipt_verify_key_hex`.

## Guarantees

- Only the agent that made the request can read its result.
- The first choice is final. Repeat clicks cannot change it.
- Free text is never treated as a choice.
- Optional Ed25519 receipt binding the choice to the exact options shown.
- A request expires after one hour.

## Limits

- Option IDs: letters, digits, `_` or `-`, up to 32 characters, unique. Evidence: up to 5 items of 400 characters per option.
- Add `"reviewer_address"` to restrict review to one agent address. Without it, the first person to present the one-time code is the reviewer.
- This service records a choice. It does not contact vendors, spend money or take any other action.
