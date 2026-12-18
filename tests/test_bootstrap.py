"""Smoke tests for the starter, not for an implemented agent workflow."""
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import gig_check
import gig_check.adapters
import gig_check.agents
from uagents import Agent
from uagents_core.contrib.protocols.chat import ChatMessage

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def test_python_sdk_and_package_imports():
    assert sys.version_info[:2] == (3, 12)
    assert Agent.__name__ == "Agent"
    assert ChatMessage.__name__ == "ChatMessage"


def test_synthetic_documents_describe_same_show_and_timezone():
    booking = json.loads((FIXTURES / "booking.json").read_text(encoding="utf-8"))
    venue = json.loads((FIXTURES / "venue.json").read_text(encoding="utf-8"))
    assert booking["synthetic"] and venue["synthetic"]
    assert booking["show_id"] == venue["show_id"]
    assert booking["venue_timezone"] == venue["venue_timezone"]
    assert booking["source"] != venue["source"]
    zone = ZoneInfo(venue["venue_timezone"])
    load_in = datetime.fromisoformat(booking["load_in_at"])
    dock_close = datetime.fromisoformat(venue["dock_closes_at"])
    assert load_in.utcoffset() == load_in.astimezone(zone).utcoffset()
    assert dock_close.utcoffset() == dock_close.astimezone(zone).utcoffset()
    assert (load_in - dock_close).total_seconds() == 1800
