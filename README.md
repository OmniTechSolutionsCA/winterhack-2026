# Winterhack 2026 | Decision Card

## DealBroker

Delegate price negotiation to your agent. Set an asking price and private minimum, then share an invitation. Buyers can bid and receive counteroffers, signed terms and a public price alert. Checkout stays on Crewbase. Send `broker` to Brief Builder for help.

[Run the negotiation demo and see the agent contract](docs/dealbroker.md).


**Active spec:** [Decision Card](docs/decision-card.md) describes the three-agent workflow, demo and live routes, external tool slots, and acceptance tests.

**Status:** The local round trip is implemented and tested: the decision store, the three agent roles, the review card payload, result push to the caller, and signed receipts. The go-live wiring is written but unexercised. Nothing is live. The agents are not published on Agentverse, no ASI:One session has been run, and the quote-demo integrations are not built.

**Earlier design:** [Gig Check requirements](docs/requirements.md) remain as a reference. The empty `gig_check` scaffolding and its two synthetic venue fixtures are still in the repo and are covered only by the smoke tests.

## Setup and test

Install Python 3.12. From the repo root:

**Windows PowerShell**
```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest -q
```

**macOS or Linux**
```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip check
.venv/bin/python -m pytest -q
```

No keys, external services, or `.env` file are needed for the tests or the local demos. Dependency versions in `requirements.txt` were resolved on Python 3.12; if a pinned wheel is unavailable on your platform, report it before changing versions.

## Run the local demos

Both run offline with simulated identities. On Windows, replace `.venv/bin/python` with `.\.venv\Scripts\python.exe`.

```sh
.venv/bin/python -m src.decision_card.local_round_trip
.venv/bin/python -m src.decision_card.receipt_demo
```

A third check runs the real uAgents runtime locally, with a caller agent and a reviewer agent driving the three Decision Card agents:

```sh
.venv/bin/python -m src.decision_card.bureau_check
```

## Go live

None of this has been run against Agentverse or ASI:One yet.

1. `python -m src.decision_card.acp_agents --init-env` creates an untracked `.env` with three random agent seeds and a receipt signing key. It never overwrites an existing file. Whoever holds the seeds controls the agents, so keep the file private and back it up.
2. `python -m src.decision_card.acp_agents --addresses` prints the three agent addresses and the receipt public key.
3. `python -m src.decision_card.acp_agents --live` starts one process per agent on ports 8000 to 8002, sharing `.data/decisions.sqlite3`. Each process logs an Agent Inspector link.
4. Open each Inspector link while signed in to Agentverse, choose Connect, then Mailbox. This is the step that registers the agent to your account.
5. Check that each agent shows the chat protocol and its README on Agentverse, then find it from ASI:One.
6. List it on the marketplace using [docs/listing.md](docs/listing.md).

Without `--live`, the same command runs all three agents in one local process with no mailbox and no registration. Agent profile text for Agentverse is in `docs/agents/`.

## Layout

- `src/decision_card/core.py`: SQLite decision store with caller and reviewer binding, one-time review codes, and a single final choice.
- `src/decision_card/acp_agents.py`: Brief Builder, DealBroker Desk, and DealBroker Relay over the Agent Chat Protocol, plus the review card payload.
- `src/decision_card/config.py`: `.env` creation and loading.
- `src/decision_card/bureau_check.py`: local check through the real uAgents runtime.
- `src/decision_card/receipt_demo.py`: Ed25519 signed receipts and their verification.
- `src/decision_card/local_round_trip.py`: offline run of all three roles.
- `src/gig_check/`: empty scaffolding from the earlier design.
- `fixtures/`: synthetic booking and venue records from the earlier design.
- `tests/`: round trip, receipt, and starter smoke tests.

Next milestone: run the same round trip for real. A separate calling agent submits a request, an authorized reviewer chooses in ASI:One, and only the original caller retrieves that result. No deployments, publishing, or marketplace transactions are configured.
