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

    seller = Keypair().pubkey()
    vm.airdrop(seller, 10000000)
    for outcome in ("release", "refund"):
        route = dict(buyer_wallet=str(other.pubkey()), seller_wallet=str(seller), units_per_credit=200000)
        sale = deals.handle(store, "seller", dict(deals.parse(f"sell {uuid4()} 15 8"), escrow=route))
        receipt = deals.handle(store, "buyer", dict(deals.parse(f"offer {sale['id']} 10"), escrow=route))["receipt"]
        verify_key = store.signer.verify_key
        execute(registry.lock_instruction(receipt, verify_key), key, True)

        def escrow(action, recipient=seller, amount=2000000):
            return registry.escrow_instruction(receipt, verify_key, other.pubkey(),
                                               recipient, amount, action)

        fund = escrow("fund")
        vault = fund.accounts[3].pubkey
        before = vm.get_balance(seller)
        for ok in (True, False):
            vm.expire_blockhash()
            tx = Transaction.new_signed_with_payer([fund], other.pubkey(), [other, key],
                                                   vm.latest_blockhash())
            res = vm.send_transaction(tx)
            assert isinstance(res, FailedTransactionMetadata) != ok, res
        held = vm.get_balance(vault)
        execute(escrow("refund"), other, False)
        release = escrow("release")
        accounts = list(release.accounts)
        accounts[1] = AccountMeta(key.pubkey(), False, True)
        execute(Instruction(release.program_id, release.data, accounts), other, False)
        execute(Instruction(release.program_id, b"\x02\x01" + release.data[2:], release.accounts), other, False)
        if outcome == "refund":
            clock = vm.get_clock()
            clock.unix_timestamp = receipt["terms"]["expires"]
            vm.set_clock(clock)
            execute(escrow("release"), other, False)
        execute(escrow(outcome), other, True)
        execute(escrow(outcome), other, False)
        assert vm.get_balance(vault) == held - 2000000
        assert vm.get_balance(seller) == before + (2000000 if outcome == "release" else 0)
        print("PASS: escrow", outcome, "and replay protection")
