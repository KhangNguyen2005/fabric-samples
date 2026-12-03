# Fabric micropayment channels

This chaincode implements standalone O(1)-settlement off-chain micropayment channels on Hyperledger Fabric (`MicropaymentChannel` contract), supporting both PayWord SHA-256 hash-chains and Ed25519/ECDSA signed vouchers with deterministic dispute challenge windows and expiry refunds. All timeouts and challenge windows use `ctx.stub.getTxTimestamp()` deterministically.

## Using the contract

### Accounts, supply, and admin funding

| Signer | Transaction | Result |
| --- | --- | --- |
| Each participant | `Register()` | Creates a zero balance once and returns a stable account ID derived from the MSP and Fabric client ID. `AccountID()` also returns it. |
| Org1 admin | `InitializeSupply(initialUnits)` | Credits the registered Org1 admin exactly once. Trusts `Org1MSP` certificates with the Fabric CA `hf.Type=admin` attribute or `OU=admin`. |
| Org1 admin | `Fund(payee, units)` | Transfers `units` from the Org1 admin's initialized wallet to a registered `payee` account while conserving `TotalSupply`. |
| Any caller | `TotalSupply()`, `Balance(id)` | Reads committed total supply and account balances. |

### Micropayment channels

| Signer | Transaction | Result |
| --- | --- | --- |
| Payer | `OpenChannel(payee, deposit, timeoutSeconds, hashAnchor)` | Escrows `deposit` units from the payer for `payee` until `txTime + timeoutSeconds` and returns `channelID`. Pass `""` for `hashAnchor` (uses caller's Fabric X.509 public key if available), a 64-hex SHA-256 PayWord anchor `w_0 = SHA256^N(w_N)`, or an SPKI PEM Ed25519/ECDSA public key. |
| Payer | `TopUpChannel(channelID, extraUnits)` | Adds `extraUnits` from the payer's wallet to an open, unexpired channel's deposit. |
| Payee | `ClaimChannel(channelID, units, proof)` | Settles cumulative `units` (`> claimed`, `<= deposit`) in O(1) transactions. In hash-chain mode, `proof` is `w_units` (`SHA256^(units - claimed)(proof) == hashAnchor`, max 100,000 steps per call). In signature mode, `proof` is `{"nonce":"<n>","sig":"<base64\|hex>"}` over `MicropaymentChannel:ChannelVoucher:<channelID>:<units>:<n>` (or `PaymentExchange:ChannelVoucher:<channelID>:<units>:<n>`) or a raw signature over `MicropaymentChannel:ChannelVoucher:<channelID>:<units>`. |
| Payee or Payer | `CooperativeClose(channelID, finalAmount, nonce, proof)` | Immediately settles `finalAmount` to payee and refunds `deposit - finalAmount` to payer (`nonce > channel.nonce`). Payee provides the hash-chain preimage, a payer signature over `MicropaymentChannel:ChannelVoucher:<channelID>:<finalAmount>:<nonce>` (or `ChannelClose`), or `""` when `finalAmount == claimed`. Payer may close without payee proof only when settling the full `deposit`. |
| Payer or Payee | `StartDispute(channelID, units, nonce)` | Moves an open channel to `disputed` (or updates an active dispute with strictly higher `nonce` and non-decreasing `units`) and opens a challenge window of `timeoutSeconds`. Payee may still call `ClaimChannel` with cryptographic proof during the window. |
| Payer or Payee | `SettleDispute(channelID)` | Finalizes a disputed channel once `txTime >= dispute.settleAfter`, paying `dispute.units - claimed` to payee and refunding `deposit - dispute.units` to payer. |
| Payer | `RefundExpiredChannel(channelID)` | Refunds `deposit - claimed` to payer once `txTime >= expiresAt` on an `open` channel. |
| Any caller | `Channel(id)` | Reads committed channel state. |

## Running it

Run unit tests from this directory with `npm ci` and `npm test`.

For a live run against a running two-organization Fabric samples test network, run from `test-network`:

```bash
bash ../micropayment/deploy.sh
bash ../micropayment/smoke.sh --initialize
```

Use `--initialize` only on a fresh deployment (issues 1,000 units to Org1 admin). Subsequent runs without `--initialize` require at least 6 units in the Org1 admin account.
