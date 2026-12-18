# Winterhack 2026 | Decision Card

**Active spec:** [Decision Card](docs/decision-card.md) describes the three-agent workflow, demo and live routes, external tool slots, and acceptance tests.

**Earlier design:** [Gig Check requirements](docs/requirements.md) remain as a reference. The current private Python starter still contains the original `gig_check` scaffolding and its two synthetic venue fixtures; Decision Card agents are not implemented in this documentation change.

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

No keys, external services, or `.env` file are needed for the smoke tests. Dependency versions in `requirements.txt` were resolved on Python 3.12; if a pinned wheel is unavailable on your platform, report it before changing versions.

- `src/gig_check/agents/`: reserved for planner, tool runner, and verifier.
- `src/gig_check/adapters/`: reserved for marketplace tool adapters.
- `fixtures/`: synthetic booking and venue records.
- `tests/`: runtime, SDK import, and fixture checks.

Next milestone for Decision Card: a separate calling agent submits a request, an authorized reviewer chooses in ASI:One, and only the original caller retrieves that result. No deployments, publishing, or marketplace transactions are configured.
