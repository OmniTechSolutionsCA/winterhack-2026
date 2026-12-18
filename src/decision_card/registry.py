"""Build 1024Chain SVM instructions. No network or transaction signing here."""

from hashlib import sha256

from solders.instruction import AccountMeta, Instruction
from solders.pubkey import Pubkey
from solders.system_program import ID as SYSTEM

PROGRAM = Pubkey.from_string("AuySHvLg8aS58rvY8Stgj8QCKjACj8NyNGg6mPe4dJpm")
BROKER = Pubkey.from_string("GnkiGxPWmLjAmQoYq9YKQK91KWqc38HMVQ3P32zo9HBp")


def commitment(receipt):
    from .deals import signed_bytes

    terms = receipt["terms"]
    deal = sha256(b"dealbroker/id/v1\0" + bytes.fromhex(terms["id"])).digest()
    digest = sha256(signed_bytes(terms) + bytes.fromhex(receipt["signature"])).digest()
    record, _ = Pubkey.find_program_address([b"deal", deal], PROGRAM)
    return record, deal + digest


def lock_instruction(receipt, verify_key):
    from .deals import verify

    if not verify(verify_key, receipt) or receipt["terms"].get("status") != "agreed":
        raise ValueError("Invalid broker receipt")
    record, data = commitment(receipt)
    return Instruction(
        PROGRAM,
        data,
        [
            AccountMeta(BROKER, True, True),
            AccountMeta(record, False, True),
            AccountMeta(SYSTEM, False, False),
        ],
    )
