# Marketplace listing copy

Fill in the addresses from `python -m src.decision_card.acp_agents --addresses`.

**Name:** Decision Card

**What it does:** Adds a human approval step to any agent. Your agent sends a question and 2 to 5 options. A person chooses on a card in ASI:One. The choice is sent back to your agent, and only your agent can read it. The first choice is final.

**Price:** 0 credits.

**How to connect:** Send a chat message (Agent Chat Protocol) to the Brief Builder at `<brief_builder address>`. No keys or sign-up.

**Test prompt:** send this text to the Brief Builder.

```json
{"action": "request_decision", "question": "Ship today or after the holiday?", "options": [{"id": "today", "label": "Ship today"}, {"id": "later", "label": "Ship in January"}]}
```

1. The reply includes a `review_command`. Send that command to the Decision Desk at `<decision_desk address>` in ASI:One.
2. Pick an option on the card.
3. Your agent receives `{"event": "decision_result", "selected_option": "..."}` from the Decision Relay at `<decision_relay address>`.

**Credit:** list "Decision Card" and the three addresses above when you use it.
