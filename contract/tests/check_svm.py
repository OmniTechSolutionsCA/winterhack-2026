"""Run the compiled program in LiteSVM with a real broker signature, offline."""

import sys
from pathlib import Path
from uuid import uuid4
from tempfile import TemporaryDirectory

from nacl.signing import SigningKey
from solders.keypair import Keypair
from solders.litesvm import LiteSVM
from solders.transaction import Transaction
from solders.transaction_metadata import FailedTransactionMetadata
from solders.instruction import AccountMeta, Instruction
from src.decision_card import deals, registry
from src.decision_card.core import DecisionStore

vm = LiteSVM()
vm.add_program_from_file(registry.PROGRAM, Path(sys.argv[1]))
key = Keypair.from_json(Path(sys.argv[2]).read_text())
assert key.pubkey() == registry.BROKER
other = Keypair()
for signer in [key, other]:
    vm.airdrop(signer.pubkey(), 1000000000)


def execute(ix, signer, ok):
    vm.expire_blockhash()
    tx = Transaction.new_signed_with_payer(
        [ix], signer.pubkey(), [signer], vm.latest_blockhash()
    )
    result = vm.send_transaction(tx)
    assert isinstance(result, FailedTransactionMetadata) != ok, result


with TemporaryDirectory() as tmp:
    store = DecisionStore(Path(tmp) / "demo.db", signer=SigningKey.generate())
    invite = deals.handle(
        store, "seller", deals.parse(f"sell {uuid4()} 15 8 aggressive")
    )
    result = deals.handle(store, "buyer", deals.parse(f"offer {invite['id']} 9"))
    ix = registry.lock_instruction(result["receipt"], store.signer.verify_key)
    record = ix.accounts[1].pubkey
    execute(
        Instruction(
            ix.program_id,
            ix.data,
            [AccountMeta(other.pubkey(), True, True), *ix.accounts[1:]],
        ),
        other,
        False,
    )
    assert vm.get_account(record) is None
    execute(ix, key, True)
    execute(ix, key, True)
    execute(
        Instruction(ix.program_id, ix.data[:32] + bytes(32), ix.accounts), key, False
    )
    assert vm.get_account(record).data == ix.data[32:]
    assert vm.get_account(record).owner == registry.PROGRAM
    print(
        "PASS: signed agreement, unauthorized writer rejected, retry, conflict rejected, readback"
    )
