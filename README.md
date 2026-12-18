# Gig Check | Winterhack 2026

Private Python starter for checking a band's booking sheet against venue load-in instructions. The synthetic inputs describe a 7 p.m. load-in and a dock that closes at 6:30 p.m. This commit sets up the environment only; the agents, tool adapters, and conflict check are not implemented.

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

Next milestone: one hosted Agentverse agent replies inside ASI:One via Agent Chat Protocol. No deployments, publishing, or marketplace transactions are configured.
