"""Offline proof-of-decision demonstration; no live reviewer or chain."""
from __future__ import annotations

import hashlib
import hmac
import json
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from typing import Any

from nacl.exceptions import BadSignatureError
from nacl.signing import SigningKey, VerifyKey

_DOMAIN = b"decision-card/receipt/v1\x00"


def _encode(value: Any) -> bytes:
    # Both sides of this Python-only demo use the same JSON encoding.
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _brief_digest(brief: dict[str, Any]) -> str:
    return hashlib.sha256(_encode(brief)).hexdigest()


@dataclass(frozen=True)
class Receipt:
    decision_id: str
    audience: str
    selected_option: str
    brief_sha256: str
    signature: bytes

    def signed_bytes(self) -> bytes:
        fields = asdict(self)
        del fields["signature"]
        return _DOMAIN + _encode(fields)


def issue_receipt(
    signer: SigningKey, *, decision_id: str, audience: str,
    selected_option: str, brief: dict[str, Any],
) -> Receipt:
    """Sign a recorded choice. A live caller must authenticate the reviewer first."""
    if selected_option not in brief["options"]:
        raise ValueError("selected option was not on the reviewed brief")
    receipt = Receipt(decision_id, audience, selected_option, _brief_digest(brief), b"")
    return replace(receipt, signature=signer.sign(receipt.signed_bytes()).signature)


def verify_receipt(
    trusted_key: VerifyKey, receipt: Receipt, *, expected_decision_id: str,
    expected_audience: str, brief: dict[str, Any],
) -> bool:
    if receipt.decision_id != expected_decision_id or receipt.audience != expected_audience:
        return False
    if not hmac.compare_digest(receipt.brief_sha256, _brief_digest(brief)):
        return False
    try:
        trusted_key.verify(receipt.signed_bytes(), receipt.signature)
    except (BadSignatureError, ValueError):
        return False
    return True


def sample_brief() -> dict[str, Any]:
    return {
        "question": "Which synthetic quote should we accept for review?",
        "currency": "USD",
        "options": {
            "A": {"total_cents": 115000, "scope": "Includes teardown as an add-on"},
            "B": {"total_cents": 105000, "scope": "Teardown included"},
        },
    }


def main() -> int:
    print("OFFLINE DEMO — simulated reviewer choice; no transaction")
    signer = SigningKey.generate()
    brief = sample_brief()
    context = {"expected_decision_id": "demo-01", "expected_audience": "sample-caller"}
    receipt = issue_receipt(
        signer, decision_id="demo-01", audience="sample-caller", selected_option="B",
        brief=brief,
    )
    altered_brief = deepcopy(brief)
    altered_brief["options"]["B"]["total_cents"] = 125000
    checks = (
        ("B at $1,050 (original)", receipt, brief, True),
        ("B at $1,250 (changed brief)", receipt, altered_brief, False),
        ("A instead of B (changed choice)", replace(receipt, selected_option="A"), brief, False),
    )
    success = True
    for label, candidate, candidate_brief, expected in checks:
        valid = verify_receipt(signer.verify_key, candidate, brief=candidate_brief, **context)
        success &= valid == expected
        print(f"{label}: {'VERIFIED' if valid else 'REJECTED'}")
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
