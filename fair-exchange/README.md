# Fabric fair exchange (DvP and HTLC atomic swaps)

This standalone chaincode implements delivery-versus-payment (DvP) fair exchange for ledger assets and hash-time-locked atomic swaps (HTLCs) for both tokens and assets. Direct `Pay`/`Receipt` transfers and off-chain micropayment channels are intentionally omitted (see `../micropayment/` and `../payment-exchange/`). All HTLC timeouts use `ctx.stub.getTxTimestamp()` deterministically.

## Using the contract

### Accounts, supply, and admin funding

| Signer | Transaction | Result |
| --- | --- | --- |
| Each participant | `Register()` | Creates a zero balance once and returns a stable account ID derived from the MSP and Fabric client ID. `AccountID()` also returns it. |
| Org1 admin | `InitializeSupply(initialUnits)` | Credits the registered Org1 admin exactly once. Trusts `Org1MSP` certificates with `hf.Type=admin` or `OU=admin`. |
| Org1 admin | `Fund(payee, units)` | Transfers `units` from the Org1 admin's wallet to a registered `payee` wallet while conserving `TotalSupply`. |

### Delivery-versus-payment (DvP) fair exchange

| Signer | Transaction | Result |
| --- | --- | --- |
| Seller | `CreateAsset(description)` | Creates a distinct asset owned by the signer. Its ID is the creation transaction ID. |
| Seller | `OpenOffer(assetID, buyer, price)` | Locks the asset to a specific registered buyer and price. Returns the offer's transaction ID. |
| Designated buyer | `AcceptOffer(offerID)` | Debits the buyer, credits the seller, transfers ownership, unlocks the asset, and marks the offer settled. |
| Seller | `CancelOffer(offerID)` | Cancels an open offer and releases the lock. |

### HTLC atomic swaps

| Signer | Transaction | Result |
| --- | --- | --- |
| Sender | `LockSwap(target, counterparty, hashlockSHA256, timeoutSeconds)` | Locks tokens (decimal string `1..18` digits or `units:<amount>`) or an unlocked sender-owned asset (`<assetID>` or `asset:<assetID>`) for `counterparty` under a 64-hex SHA-256 `hashlockSHA256` until `txTime + timeoutSeconds`. Returns `swapID`. |
| Counterparty | `ClaimSwap(swapID, preimage)` | Before expiry, verifies `SHA256(preimage) == hashlockSHA256` (UTF-8 input), transfers the locked tokens or asset to `counterparty`, and records `preimage` on-chain so a paired counterparty can claim the second leg. |
| Sender | `RefundSwap(swapID)` | After `txTime >= expiresAt`, returns locked tokens or unlocks the asset for `sender`. |

Use `Balance(id)`, `TotalSupply()`, `Asset(id)`, `Offer(id)`, and `Swap(id)` to query committed state.

## Running it

Run unit tests from this directory with `npm ci` and `npm test` (or `node --test`). For a live run against a running two-organization Fabric samples test network, run from `test-network`:

```bash
bash ../fair-exchange/deploy.sh
bash ../fair-exchange/smoke.sh --initialize
```

Use `--initialize` only on a fresh deployment. Each smoke run creates an asset, cancels its first offer, settles the second offer for three units, executes a two-unit HTLC atomic swap, and verifies final asset ownership, offer/swap states, balances (net -5/+5), and `TotalSupply` conservation across both Org1 and Org2 peers.
