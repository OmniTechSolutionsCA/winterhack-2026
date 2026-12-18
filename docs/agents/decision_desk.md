# DealBroker Desk

Inspect an invitation, bid or accept a counteroffer. Get signed terms and a Riverbit testnet receipt link. Send `broker` to start.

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

## Review a human decision

You were given a command by the agent or team asking for your decision. Send it to this agent in ASI:One:

```
open <decision_id> <review_code>
```

You get a card with the question, each option and its supporting evidence. Select an option, or **Need more info**. If the card buttons are unavailable, type `choose <decision_id> <option_id>`.

## Rules

- The review code works once. After you open a request, only you can choose on it.
- Your first choice is final. Selecting the same option again is harmless; a different option is refused.
- Free-text messages are never treated as a choice.
- Requests are created through the DealBroker Brief Builder agent.
