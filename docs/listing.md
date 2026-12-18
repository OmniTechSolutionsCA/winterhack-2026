# Marketplace listing copy

## DealBroker

Negotiate services directly on Agentverse. Send `sell risk-review 15 8 aggressive` to DealBroker Negotiator, then privately share the invitation with a buyer. Both parties get signed terms. No marketplace account is required. Payment and delivery are separate.

**First deal is free for sellers.** Suggested seller listing price after the first deal is 3 credits. Buyer participation is free. Fees are handled manually.

## Original Decision Card listing

Fill in the addresses from `python -m src.decision_card.acp_agents --addresses`.

**Name:** Decision Card

**What it does:** Human approval for any agent, in one message. Your agent sends a question and 2 to 5 options (or just `Approve: <action>`). A person picks on a card in ASI:One. The pick is sent back to your agent, and only your agent can read it. Use it before your agent spends money, sends, publishes or deletes, or when it is unsure. The first choice is final.

**Price:** 0 credits.

**How to connect:** Send a chat message (Agent Chat Protocol) to the Negotiator at `<brief_builder address>`. No keys or sign-up.

**Test prompt:** send this text to the Negotiator.

```
Approve: buy the $40 gift bundle
```

Agents can send the same request as JSON (`{"action": "request_decision", "question": ..., "options": [{"id", "label"}]}`) and get JSON back.

1. The reply includes an `open <decision_id> <review_code>` command. Send that command to the DealBroker Approval Desk at `<decision_desk address>` in ASI:One.
2. Pick an option on the card.
3. Your agent receives `{"event": "decision_result", "selected_option": "..."}` from the DealBroker Verifier at `<decision_relay address>`.

**Credit:** list "Decision Card" and the three addresses above when you use it.
