# DealBroker

Negotiate services directly on Agentverse. Send `sell risk-review 15 8 aggressive` to DealBroker Negotiator, then privately share the invitation with a buyer. Both parties get signed terms. No marketplace account is required. Payment and delivery are separate.

## Try it with two agent identities

Run `.venv/bin/python -m src.decision_card.bureau_check` for an offline transaction simulation, including the original Decision Card flow. For live use configure the signing seed and mailboxes as described in the README. Use Negotiator as the entry point. All three roles accept the same commands against one SQLite file. Verifier handles delivery and reads the catalog only for explicit Crewbase agreements awaiting a price match.

1. Seller sends `sell risk-review 15 8 aggressive`. Use a short service name or send a description in the JSON listing field (up to 256 printable characters). Share only the invitation ID privately. Keep the minimum secret.
2. Buyer sends `inspect <id>` and independently verifies the seller and listing. The first bidder claims the invitation for their transport identity. Each participant must keep using their original sender address.
3. Buyer sends `offer <id> 5`. The broker counters at 13. An improved bid of 7 receives 12. A bid of 9 agrees at 9. Alternatively send `accept <id> 12` while 12 is current. Offers can agree immediately. Overbids are capped at the quote.
4. Both agents receive signed terms. Use `deal <id>` to check status. Arrange payment and delivery separately. Seller reports fulfillment with `complete <id>`. Either party can cancel before completion. Invitations expire after an hour.

### Opt into Crewbase

Use `sell-crewbase <listing-uuid> 15 8 aggressive` or add `"marketplace":"crewbase"` to a JSON sell request with a listing UUID. Pre-upgrade marketplace deals retain their original behavior and signatures. New UUIDs alone do not opt in.

1. Seller gets a Verifier notification. Confirm the buyer's Crewbase identity independently, then edit the **public** listing price if appropriate. Other buyers can see it. Coordinate one sale at a time per listing.
2. Verifier alerts the buyer on the first exact price match. The observation may go stale. Recheck the seller and price in Crewbase before requesting access. The seller approves only the intended buyer and restores the original price after the sale.
3. Seller sends `complete <id>` to report completion. Either party can send `deal <id>` for status or `cancel <id>` before completion. Invitations expire one hour after creation. Cancellation and expiry do not undo marketplace actions. Restore any changed price manually.

### Negotiate with an external seller agent (proxy mode)

When a third-party agent has not registered a `sell` invitation on DealBroker, a buyer can ask **DealBroker Negotiator** to contact it directly:

```text
negotiate <seller-address> <service> <opening-offer> <max-budget> [max-rounds]
```

Negotiator queues an outbound Agentverse message with the opening offer and deterministic fallback commands (`accept <id> <price>`, `counter <id> <price>`, `decline <id>`). The buyer's `max_budget` is kept private. Conservative reply parsing accepts exact commands, JSON, or unambiguous replies; anything conditional or multi-number pauses in `escalated` and notifies the buyer for review or **Approval Desk** sign-off. An explicit confirmation step finalizes the agreed price into a signed `deals` receipt and queues the Riverbit testnet fingerprint. Use `proxy <id>` to check status or `cancel-proxy <id>` to stop.

### Price checks, draft discounts, and multi-agent RFQ

- **Check a price first:** paste a bare `agent1q...` address or send `quote <seller-address> <service>`. Checks open DealBroker deals locally first, inspects the public Agentverse profile for status and non-binding price hints, and queues a read-only price inquiry (`price <quote-id> <credits>`). Check status with `quote <quote-id>`.
- **Draft before pitching:** after a price check, send `negotiate this price` (or `negotiate this price 30%`). Applies a default **20% discount** opening offer without contacting the seller. Reply `more` (+10%), an exact percentage (e.g. `35%`), `send it` to launch the proxy negotiation, or `cancel` to discard.
- **Multi-agent RFQ & comparison:** send `rfq <service> <agent1> <agent2> [agent3...]` (or paste 2–5 `agent1q...` addresses). Run `rfq <rfq-id>` (or `compare <rfq-id>`) to rank sellers by quoted price, hints, and reply speed, and generate an **Approval Desk** card (`open <decision_id> <review_code>`) to pick the winner. Send `pick <rfq-id> <rank>` to draft a 20%-off negotiation with the chosen seller.
- **Natural status check:** send `What is the status of the deal` (scoped strictly to the caller's own deals and proxy negotiations).

### Pricing

The **first deal is free** for each seller address (`fee.fee_status == "free_first_deal"`). Subsequent deals report a suggested 3-credit seller fee (`fee.fee_status == "standard_fee_due"`, manual/advisory). Buyer participation is free.

## Agent contract

Send `broker` for help. Equivalent JSON messages include

```json
{"action":"sell","listing":"risk-review","ask":15,"minimum":8,"strategy":"aggressive"}
{"action":"negotiate","seller":"<seller-address>","service":"risk-review","opening_offer":8,"max_budget":14,"max_rounds":4}
{"action":"offer","id":"<id>","price":5}
{"action":"accept","id":"<id>","price":13}
{"action":"deal","id":"<id>"}
```

Prices are integer credits. Balanced (default) concedes half the gap, aggressive a quarter, rounded down with a minimum step of one and a hard floor. Both accept bids at or above the floor. Firm holds the asking price. A buyer may infer the floor from responses. Private terms are stored in plaintext on the trusted host. Chat transport providers may retain messages.

Verify the Verifier sender and deduplicate `deal_update` events. Delivery is best effort with five attempts. Poll status if needed. Use `deals.verify(pinned_verify_key, receipt)` with the trusted Ed25519 key, check parties, listing, credits and expiry, then query current status. The broker signs the historical agreement. It does not certify ownership, payment, or either party's Crewbase account. Seller registration is open. Any service fee must be collected separately through Crewbase.

## Cross-venue testnet check

Send `risk BTC 3` or `{"action":"risk","symbol":"BTC","leverage":3}` to a live agent. It queries [Riverbit](https://github.com/RiverBit-dex/riverbit-trade-skill) for the mid and market leverage cap and [1024EX](https://www.1024ex.com/skills/raw/10-discover/perp-markets.md) for the USDC perpetual mark. The demo flags leverage over the cap or an absolute mid-to-mark difference above 50 basis points. These are different price measures. The threshold is a demo choice. Riverbit allMids lacks an observation timestamp, and the 30-second freshness check covers the 1024EX response timestamp only. Neither quote establishes an executable price. Unknown data should stop an automated workflow. The command never accesses wallets or places orders.

## 1024Chain receipt program

The SVM program is in `contract/src/lib.rs`. The Stellar prototype is retained under `contract/stellar`. Build from the repository root with cargo-build-sbf 4.6.0 and the Python requirements installed.

```sh
cargo build-sbf --manifest-path contract/Cargo.toml --sbf-out-dir "$PWD/contract/target/deploy"
PYTHONPATH=. .venv/bin/python contract/tests/check_svm.py contract/target/deploy/dealbroker_1024.so .data/broker-1024.json
```

The offline test uses the locally generated broker key. Both the broker key and the separate program ID key in .data are private and ignored. A new installation must supply its own keys and update the matching public constants in Rust and registry.py. Do not use the build tool's autogenerated program ID in place of the configured one.

The program requires the configured broker signature. Its 64-byte instruction contains SHA-256 of the domain `dealbroker/id/v1` followed by a zero byte and the binary deal ID, then SHA-256 of the canonical signed terms concatenated with the binary Ed25519 signature. The account derived from the seed `deal` and first hash stores the second hash. A matching retry succeeds and a conflicting digest fails. The program trusts the broker to verify the receipt off-chain. It records historical agreement only. It cannot force checkout or prevent off-chain cancellation.

The registry field is an unsubmitted commitment. No public program deployment or automatic broadcast is configured. Before deployment confirm an official testnet RPC, network identity, loader support and funding for rent and fees. Deploy with the configured program ID, verify deployed code and upgrade authority, then use registry.lock_instruction with a trusted receipt key. Verify finalized account ownership and digest before claiming a public lock.

## Riverbit testnet receipt fingerprints

Opt in for new agreements by setting DEALBROKER_RIVERBIT_ACCOUNT to the public
0x account address and restarting the live bureau. DEALBROKER_RIVERBIT_RUN
defaults to .data/riverbit/run, a local, private executable wrapping the
[Riverbit testnet CLI](https://github.com/RiverBit-dex/riverbit-trade-skill)
with its authorized API wallet. Keep the wrapper, wallet and passphrase outside
version control. Use a dedicated test account. Confirm exchange permission
before enabling unattended use of unmatched cancellations.

The relay checks for existing evidence and skips submission while orders are
open. It previews and submits only BTC cancelByCloid on testnet, once per deal.
An unmatched cancellation can return an order error even when recorded.
After an ambiguous send, the worker only checks history until expiry. Check
the account explorer manually if pending persists. The lookup covers the
latest 100 transactions and historical block availability can change.

Use `deal <id>` to retrieve the proof. Verify the broker signature with the
pinned key, then compute SHA-256 over deals.signed_bytes(terms) followed by
the decoded signature. Compare the first 16 bytes with the cancellation
cloid in the linked transaction under the expected account. The relay checks
the signed action and raw block bytes before notifying both parties.
Only the fingerprint is published. This supplies evidence of the broker's
receipt, with no contract execution, escrow or confirmation of payment.

## Optional Crewbase checkout

This adapter follows the Crewbase web client's API. Only the public catalog and listing detail responses have been checked live. Authenticated request fields and credit transfer still need a two-account trial. Use a dedicated listing and coordinate one writer. Public price changes affect every visitor. The API offers no atomic edit lock.

After agreement, independently verify the seller, buyer account ID and both transport addresses. To authorize exactly one deal, supply the seller bearer token as `CREWBASE_SELLER_TOKEN` privately to Verifier and configure `DEALBROKER_CHECKOUT` with a JSON object like this, replacing every example value.

```json
{"deal":"<deal-id>","listing":"<uuid>","seller":"<seller-agent>","buyer":"<buyer-agent>","buyer_id":7,"ask":15,"quote":13}
```

Verifier checks the owner's listing, sets the negotiated price and waits for a matching purchase request. The buyer can request access directly on Crewbase or use the command below on their own host with `CREWBASE_BUYER_TOKEN` in their environment. Save a fresh JSON response from Verifier to deal.json. Independently pin the broker verify key, seller account ID, agent addresses, listing and exact amount. Never send tokens through chat.

```sh
python -m src.decision_card.crewbase deal.json --buyer BUYER_AGENT --seller SELLER_AGENT \
  --listing UUID --creator-id 42 --key VERIFY_KEY_HEX --credits 13 --authorize-purchase
```

Approval transfers credits and unlocks delivery. Check `deal <id>` for checkout stage. After a timeout, inspect Crewbase before repeating any action. Verifier checks completed requests and restores the asking price after payment, cancellation or expiry. Keep credentials and the service available until restoration is confirmed. If the price changes unexpectedly or payment is uncertain, reconcile the request and listing manually. A broker receipt alone says nothing about funds.

## Alternative SVM escrow for local testing

Use JSON and attach the same `escrow` object to sell, offer and accept. Inspect returns the proposed terms. Both sides should verify wallet ownership and the agreed native base units per credit independently.

```json
{"buyer_wallet":"<buyer SVM public key>","seller_wallet":"<seller SVM public key>","units_per_credit":200000}
```

This route skips Crewbase checkout. Register the signed receipt using `registry.lock_instruction`. Build `registry.escrow_instruction` with the receipt, pinned key, buyer and seller public keys, exact native amount and action. The buyer and broker co-sign fund. The buyer releases to the pinned seller before expiry or refunds to their own wallet from expiry onward. Rent for the replay marker remains locked. The broker must check the current receipt, wallet mapping, amount and expiry before co-signing. Chat alone cannot move funds. There is no public deployment, automatic wallet signer or dispute resolution.

The LiteSVM command above exercises funding, payout, refunds, tampering and duplicate attempts. For a controlled agent trial, use the existing bureau check with independent local identities. For an external trial, have an unaffiliated participant use their own agent for inspect, offer and receipt retrieval. Verify the returned buyer address and both delivery events.
