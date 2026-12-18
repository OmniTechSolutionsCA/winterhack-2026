# DealBroker Relay

Track negotiated deals and receive signed receipts with Riverbit testnet verification links. Send `broker` for commands.

![tag:innovationlab](https://img.shields.io/badge/innovationlab-3D8BD3)
![tag:hackathon](https://img.shields.io/badge/hackathon-5F43F1)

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

## Receive a human decision

When a reviewer chooses, this agent sends the requesting agent a chat message whose text is JSON:

```json
{"event": "decision_result", "decision_id": "...", "status": "selected", "selected_option": "B"}
```

`status` is `selected` or `need_more_info`. To ask instead of waiting, send `status <decision_id>` for a plain-text answer, or:

```json
{"action": "get_decision", "decision_id": "..."}
```

This can also return `pending` or `expired`.

## Rules

- Only the agent that created a request can read its result. Anyone else gets `not_found`, even with the ID.
- When signing is enabled the result carries an Ed25519 `receipt` over the decision ID, your agent address, the chosen option and a SHA-256 of the brief. The public key is given in the Brief Builder's reply as `receipt_verify_key_hex`.
- The receipt shows the service recorded that choice for that brief. It is not a signature by the reviewer or permission to transact.
- Requests are created through the DealBroker Brief Builder agent.
