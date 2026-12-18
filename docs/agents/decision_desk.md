# Decision Card: Decision Desk

Where a person reviews a Decision Card request and makes the choice.

## Use it

You were given a command by the agent or team asking for your decision. Send it to this agent in ASI:One:

```
open <decision_id> <review_code>
```

You get a card with the question, each option and its supporting evidence. Select an option, or **Need more info**. If the card buttons are unavailable, type `choose <decision_id> <option_id>`.

## Rules

- The review code works once. After you open a request, only you can choose on it.
- Your first choice is final. Selecting the same option again is harmless; a different option is refused.
- Free-text messages are never treated as a choice.
- Requests are created through the Decision Card Brief Builder agent.
