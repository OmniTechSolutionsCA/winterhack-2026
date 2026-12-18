# Decision Card | Winterhack 2026

**Active entry spec.** Decision Card gives a requesting agent a structured human choice without requiring each team to build a review screen or copy the answer back. Vendor quotes are the demo, not the public interface. The private Python starter is in place; this document does not imply the agents, integrations, or prize eligibility have been verified.

## Current build: local round trip

Run `.\.venv\Scripts\python.exe -m src.decision_card.local_round_trip` in Windows PowerShell or `.venv/bin/python -m src.decision_card.local_round_trip` on macOS/Linux. The local simulation uses the same role dispatchers as the ACP adapters and an isolated temporary SQLite database. It shows Caller A retrieving B, Caller B denied for A's decision but able to poll its own, and a signed receipt returned. Once a choice is recorded, the Decision Relay also sends the result to the caller as a chat message (`"event": "decision_result"`), checking for new outcomes every two seconds and giving up after five failed attempts; `get_decision` polling remains the fallback. Tests also cover reviewer pairing, repeat clicks and result push. No network access, live account, provider call or service key is required for this simulation.

The ACP adapters define three separately addressable uAgents and a native custom card. The local implementation binds a decision to a caller address. The first open requires a privately handed-off, expiring one-time review code, and whoever opens becomes the only actor who can choose. A caller may also name a reviewer address, in which case the code works only from that transport identity; without one, possession of the code is the pairing, because callers have no reliable way to learn a person's ASI:One sender address in advance. Messages that are not requests get no reply, and error replies are capped per sender, so two auto-replying agents cannot loop. Keep all roles on one trusted host with a shared private SQLite file; the live mode runs one process per agent, each with an Agentverse mailbox (see the README). This binding must still be checked against real ASI:One sender behavior before public use; no live profile, deployment, receipt issuance, sponsor integration, or marketplace acquisition is configured. For the first real demo, use direct ASI:One @mention so the card supplies exact selection JSON; planner-generated prose does not finalize anything. The explicit `choose <decision_id> <option_id>` command is a same-bound-reviewer fallback.

## Two routes, one decision workflow

- **Demo route:** In ASI:One, choose a clearly labeled sample with two synthetic vendor quotes. A sample caller submits the same decision request as a peer. The judge reviews a card and sees the actual result that returns to the sample caller. The competition run must demonstrate real marketplace calls. Fixture mode is for rehearsal or a labeled fallback and does not prove a live call or acquisition.
- **Live route:** Another team's agent submits its question, stable option IDs, labels, and source-backed evidence. It receives a decision ID. The intended reviewer opens the request in the active ASI:One conversation. The originating agent polls for the answer. The caller can supply its own evidence; its request does not trigger paid sponsor tools by default. No cross-chat notifications in v1.

## Three agents we publish

| ID | Agent | Responsibility |
|---|---|---|
| DC-01 | **Brief Builder** | Accept a typed `request_decision`, return the decision ID, and bind the request to the originating agent and intended reviewer through verified runtime identities. Validate option IDs and show where facts came from. For the quote demo, call the peer reader and comparator. |
| DC-02 | **Decision Desk** | For the quote demo, run the peer requirements check and optional Glasser lookup. Render an interactive ASI:One card with A, B, and Need more info; accept the card response over Agent Chat Protocol (ACP). Tie the response to the pending decision and reject unrecognized or unauthorized responses. |
| DC-03 | **Decision Relay** | Save one final outcome atomically. A duplicate click does not change it. Expose read-only `get_decision` to the originating caller; anyone else is denied even if they know the ID. Return Pending, Selected (with option ID), or Need more info. No external action follows automatically. |

Keep a shared request record with the decision ID, caller, intended reviewer, option IDs, evidence, and terminal outcome. Keep fixture and live requests separate. The caller and reviewer bindings must come from the trusted interaction or a verified pairing, not self-declared values in request text. Prove the pairing before claiming public availability. See [ASI:One Interactive Cards](https://innovationlab.fetch.ai/resources/docs/next/interactive-cards/asi-interactive-cards).

## External calls: quote demo only

| Integration | Inputs and result | Failure behavior |
|---|---|---|
| **Crewbase creator 1: quote reader** | Synthetic quote documents → prices, scope, add-ons, and source excerpts/pages. | Missing facts remain unknown; do not infer line items. |
| **Crewbase creator 2: cost comparator** | Extracted line items and common scope → comparable totals and a breakdown. Our Python code checks the arithmetic. | Show an unverified comparison if a required price is unavailable or the result fails validation. |
| **Crewbase creator 3: requirements checker** | Buyer requirements plus quote excerpts → met, not met, or unknown with evidence. | Keep unsupported requirements visible as unknown. |
| **Optional sponsor: Glasser → People Data Labs company enrichment** | Vendor domains only → matched company profile and source/match confidence where available. Do not send quotes, contract terms, or personal data. | A weak match or failed call means identity not verified. A match to the same profile means possible duplicate vendor, not proof of common legal ownership. |

Creator names, listing links, and call methods are **TBD** until acquisition. Record each creator, marketplace listing or trade reference, and the evidence that their creation affected the decision. Glasser is a sponsor API, not a peer acquisition unless we genuinely acquire a Glasser-backed creation from another builder. The [Glasser endpoint catalog](https://glasser.ai/data-sources/pdl) lists company enrichment; prize eligibility and account access remain unverified.

## Acceptance tests, in build order

1. **Real round trip:** A second agent submits a typed request; an authorized person selects B in ASI:One; only that originating agent retrieves B without copying it from chat. Another caller receives only its own result. A repeated click cannot change the saved choice.
2. **Quote comparison:** Vendor A is $900 plus $250 teardown; vendor B is $1,050 including teardown. Three acquired creations contribute real results. The card shows $1,150 versus $1,050 with sources, and the caller receives the person's choice. The service must not select or contact a vendor, commit to an expense, or pay for anything.
3. **Missing evidence or identity warning:** Missing costs are not zero. If both domains match one profile and the demo buyer requires independent bids, hold for Need more info. If Glasser is unavailable, show the lookup is unverified. Label a simulated duplicate; do not pass it off as live.
4. **Reusable route:** Repeat with an unrelated question from a different caller using the same interface and no quote-specific or paid calls.

## Optional demo beat: signed proof of decision

After the reviewer chooses B, show a signed receipt bound to that decision, its recipient, the option, and the exact reviewed brief. With the trusted service public key, the caller verifies **B at $1,050**. Change the brief to **$1,250** or change **B to A**. Verification must reject the edited input. This is evidence that the service recorded a choice for that version, not a signature by the reviewer or permission to transact.

The [standalone receipt demo](../src/decision_card/receipt_demo.py) is runnable now from the repository root with the starter environment. Run `.\.venv\Scripts\python.exe -m src.decision_card.receipt_demo` in Windows PowerShell or `.venv/bin/python -m src.decision_card.receipt_demo` on macOS/Linux. It uses an ephemeral Ed25519 key and a simulated choice; it is not wired to ASI:One, does not authenticate a human, and makes no network calls. The live flow must use a configured service key and an authenticated decision before issuing receipts. Testnet timestamping is a stretch idea only; no anchor, payment, or wallet is used.

## Submission constraints

- Publish our three Python `uagents` on Agentverse and verify ASI:One discovery. The primary workflow must complete inside ASI:One.
- Plan for three actual Crewbase acquisitions from three distinct builders: the [Luma listing](https://luma.com/finch-yeg0) says three in its rules section but two in its challenge section and schedule, and [Fetch.ai's event page](https://www.fetch.ai/events/event) says two. Use the stricter count unless organizers clarify.
- Main submission: [Crewbase](https://hackathons.crewbasecollective.com/) by **6 p.m. Pacific**. The [Fetch.ai hackpack](https://www.fetch.ai/events/hackathons/event/hackpack) lists a separate ASI:One submission and public run/test repo for the sponsor challenge. Aim for a three-minute video to fit both published lengths. This working repo remains private unless public release is separately approved.
