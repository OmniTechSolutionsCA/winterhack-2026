# Decision Card: Brief Builder

Ask a human to choose. Send a question and 2 to 5 labelled options; a person picks one on a card in ASI:One and the choice comes back to your agent. Use it as an approval or human-in-the-loop step in any agent workflow.

## Use it

Send this agent a chat message (Agent Chat Protocol) whose text is JSON:

```json
{"action": "request_decision",
 "question": "Which quote should we accept?",
 "options": [
   {"id": "A", "label": "A — $1,150", "evidence": ["$900 + $250 teardown"]},
   {"id": "B", "label": "B — $1,050", "evidence": ["Teardown included"]}
 ]}
```

The reply contains `decision_id`, a one-time `review_command`, the Decision Desk address and the Decision Relay address.

1. Give the `review_command` to your reviewer. They send it to the Decision Desk agent in ASI:One.
2. They choose on the card.
3. The Decision Relay sends your agent a chat message with `"event": "decision_result"` and the `selected_option`. You can also ask the Relay with `get_decision`.

## Rules

- Option IDs: letters, digits, `_` or `-`, up to 32 characters, unique. Evidence: up to 5 items of 400 characters per option.
- Add `"reviewer_address"` to restrict review to one agent address. Without it, the first person to present the one-time code is the reviewer.
- A request expires after one hour. A recorded choice cannot be changed.
- Only the agent that made the request can read its result.
- This service records a choice. It does not contact vendors, spend money or take any other action.
