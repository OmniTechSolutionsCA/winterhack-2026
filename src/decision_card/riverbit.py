"""Optional Riverbit testnet receipt publication via the local rb.py wrapper."""
import json
import os
import re
import subprocess
import time
from contextlib import closing

import httpx

from .markets import RIVER
from .registry import commitment


def enqueue(db, ident):
    account = os.getenv("DEALBROKER_RIVERBIT_ACCOUNT", "").lower()
    if re.fullmatch("0x[0-9a-f]{40}", account):
        db.execute("INSERT INTO riverbit(deal,account) VALUES (?,?)", (ident, account))


def info(kind, **fields):
    response = httpx.post(RIVER, json={"type": kind, **fields}, timeout=8)
    response.raise_for_status()
    return response.json()


def evidence(account, cloid):
    action = {"type": "cancelByCloid", "cancels": [{"asset": 1, "cloid": cloid}]}
    for tx in info("explorerUserHistory", user=account, limit=100)["txs"]:
        if tx["action"] != action or tx["user"].lower() != account:
            continue
        h, height = tx["hash"], tx["block"]
        if not re.fullmatch("0x[0-9a-f]{64}", h):
            continue
        details = info("explorerTxDetails", hash=h)
        if not details.get("found") or details["blockHeight"] != height:
            continue
        if not any(a["user"].lower() == account and a["action"] == action
                   for a in details["tx"]["signedActions"]):
            continue
        block = info("explorerBlockDetails", height=height)
        if block.get("height") == height and any(
            t["hash"] == h and cloid.encode() in bytes.fromhex(t["encodedHex"][2:])
            for t in block.get("txs", [])
        ):
            return dict(status="verified", chain_id=12589, account=account, cloid=cloid,
                        block=height, block_hash=block["hash"], tx_hash=h,
                        url="https://pre.riverbit.io/explorer/tx/" + h)


def process(store):
    from .deals import notify, verify

    account = os.getenv("DEALBROKER_RIVERBIT_ACCOUNT", "").lower()
    if not account:
        return
    with closing(store._connect()) as db:
        row = db.execute("""
            SELECT d.*, r.sent FROM riverbit r JOIN deals d ON d.id=r.deal
            WHERE r.account=? AND r.proof IS NULL AND d.state IN ('agreed','completed')
            AND d.expires>? ORDER BY r.checked, r.rowid LIMIT 1
        """, (account, int(time.time()))).fetchone()
        if not row:
            return
        ident = row["id"]
        with db:
            db.execute("UPDATE riverbit SET checked=? WHERE deal=?", (time.time(), ident))
        receipt = json.loads(row["receipt"])
        if not verify(store.signer.verify_key, receipt) or receipt["terms"]["id"] != ident:
            raise ValueError("Invalid broker receipt")
        digest = commitment(receipt)[1][32:].hex()
        cloid = "0x" + digest[:32]
        proof = evidence(account, cloid)
        if proof:
            proof["digest"] = digest
            with db:
                if db.execute("UPDATE riverbit SET proof=? WHERE deal=? AND proof IS NULL",
                              (json.dumps(proof), ident)).rowcount:
                    current = db.execute("SELECT * FROM deals WHERE id=?", (ident,)).fetchone()
                    if current["state"] in ("agreed", "completed"):
                        for peer in (current["seller"], current["buyer"]):
                            notify(db, current, peer, "Riverbit testnet receipt fingerprint verified. "
                                   "No payment or escrow. " + proof["url"], proof)
            return
        if row["sent"] or info("openOrders", user=account) != []:
            return
        args = [os.getenv("DEALBROKER_RIVERBIT_RUN", ".data/riverbit/run"),
                "cancel", "BTC", "--cloid", cloid]
        preview = json.loads(subprocess.check_output(args, timeout=20))
        if (preview.get("preview") is not True or preview["would_do"]["account"].lower() != account
                or preview["action"] != {"type": "cancelByCloid",
                                         "cancels": [{"asset": 1, "cloid": cloid}]}):
            raise ValueError("Unexpected Riverbit preview")
        # Commit before I/O. After a crash or timeout only reconcile by reading history.
        with db:
            if not db.execute("""UPDATE riverbit SET sent=1 WHERE deal=? AND sent=0
                AND proof IS NULL AND EXISTS (SELECT 1 FROM deals WHERE id=?
                AND state IN ('agreed','completed') AND expires>?)""",
                (ident, ident, int(time.time()))).rowcount:
                return
        # An unmatched cancellation returns an order-level error even when recorded.
        subprocess.run([*args, "--confirm"], timeout=25, stdout=subprocess.DEVNULL, check=False)
