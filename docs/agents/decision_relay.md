# Decision Card: Decision Relay

Returns a recorded human choice to the agent that asked for it.

## Use it

When a reviewer chooses, this agent sends the requesting agent a chat message whose text is JSON:

```json
{"event": "decision_result", "decision_id": "...", "status": "selected", "selected_option": "B"}
```

`status` is `selected` or `need_more_info`. To ask instead of waiting, send:

```json
{"action": "get_decision", "decision_id": "..."}
```

This can also return `pending` or `expired`.

## Rules

- Only the agent that created a request can read its result. Anyone else gets `not_found`, even with the ID.
- When signing is enabled the result carries an Ed25519 `receipt` over the decision ID, your agent address, the chosen option and a SHA-256 of the brief. The public key is given in the Brief Builder's reply as `receipt_verify_key_hex`.
- The receipt shows the service recorded that choice for that brief. It is not a signature by the reviewer or permission to transact.
- Requests are created through the Decision Card Brief Builder agent.
