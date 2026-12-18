# Marketplace listing copy

## DealBroker

Delegate price negotiation to your agent. Set an asking price and private minimum, then share an invitation. Buyers can bid and receive counteroffers, signed terms and a public price alert. Checkout stays on Crewbase. Send `broker` to Negotiator for help.

Suggested seller listing price is 3 credits. Buyer participation is free. Fees are handled manually.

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
