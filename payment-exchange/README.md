# Fabric micropayments and fair exchange

This chaincode supports direct micropayments as small as one indivisible unit, O(1)-settlement off-chain micropayment channels (PayWord hash-chains and Ed25519/ECDSA signed vouchers), delivery-versus-payment for assets created in the same chaincode, and hash-time-locked atomic swaps (HTLCs) for both tokens and assets. Each direct payment consumes one Fabric transaction; micropayment channels batch arbitrary off-chain payments into a single on-chain claim or close. All timeouts and challenge windows use `ctx.stub.getTxTimestamp()` deterministically.

## Using the contract

### Core accounts, payments, and DvP offers

| Signer | Transaction | Result |
| --- | --- | --- |
| Each participant | `Register()` | Creates a zero balance once and returns a stable account ID derived from the MSP and Fabric client ID. `AccountID()` also returns it. |
| Org1 issuer | `InitializeSupply(initialUnits)` | Credits the registered issuer exactly once. The sample trusts Org1MSP certificates with the Fabric CA admin type or the test network's admin organizational unit. |
| Payer | `Pay(payee, units, reference)` | Debits the signer, credits the registered payee, and records a payer-scoped receipt. Amounts are decimal strings of 1–18 digits with no leading zeros. |
| Seller | `CreateAsset(description)` | Creates a distinct asset owned by the signer. Its ID is the creation transaction ID. |
| Seller | `OpenOffer(assetID, buyer, price)` | Locks the asset to a specific registered buyer and price. Returns the offer's transaction ID. |
| Designated buyer | `AcceptOffer(offerID)` | Debits the buyer, credits the seller, changes ownership, unlocks the asset, and marks the offer settled. |
| Seller | `CancelOffer(offerID)` | Cancels an open offer and releases the lock. The buyer never deposits funds before acceptance. |

### Micropayment channels

| Signer | Transaction | Result |
| --- | --- | --- |
| Payer | `OpenChannel(payee, deposit, timeoutSeconds, hashAnchor)` | Escrows `deposit` units from the payer for `payee` until `txTime + timeoutSeconds` and returns `channelID`. Pass `""` for `hashAnchor` (uses caller's Fabric X.509 public key if available), a 64-hex SHA-256 PayWord anchor `w_0 = SHA256^N(w_N)`, or an SPKI PEM Ed25519/ECDSA public key. |
| Payer | `TopUpChannel(channelID, extraUnits)` | Adds `extraUnits` from the payer's wallet to an open, unexpired channel's deposit. |
| Payee | `ClaimChannel(channelID, units, proof)` | Settles cumulative `units` (`> claimed`, `<= deposit`) in O(1) transactions. In hash-chain mode, `proof` is `w_units` (`SHA256^(units - claimed)(proof) == hashAnchor`, max 100,000 steps per call). In signature mode, `proof` is `{"nonce":"<n>","sig":"<base64|hex>"}` over `PaymentExchange:ChannelVoucher:<channelID>:<units>:<n>` or a raw signature over `PaymentExchange:ChannelVoucher:<channelID>:<units>`. |
| Payee or Payer | `CooperativeClose(channelID, finalAmount, nonce, proof)` | Immediately settles `finalAmount` to payee and refunds `deposit - finalAmount` to payer (`nonce > channel.nonce`). Payee provides the hash-chain preimage, a payer signature over `PaymentExchange:ChannelVoucher:<channelID>:<finalAmount>:<nonce>` (or `ChannelClose`), or `""` when `finalAmount == claimed`. Payer may close without payee proof only when settling the full `deposit`. |
| Payer or Payee | `StartDispute(channelID, units, nonce)` | Moves an open channel to `disputed` (or updates an active dispute with strictly higher `nonce` and non-decreasing `units`) and opens a challenge window of `timeoutSeconds`. Payee may still call `ClaimChannel` with cryptographic proof during the window. |
| Payer or Payee | `SettleDispute(channelID)` | Finalizes a disputed channel once `txTime >= dispute.settleAfter`, paying `dispute.units - claimed` to payee and refunding `deposit - dispute.units` to payer. |
| Payer | `RefundExpiredChannel(channelID)` | Refunds `deposit - claimed` to payer once `txTime >= expiresAt` on an `open` channel. |

### Fair exchange / HTLC atomic swaps

| Signer | Transaction | Result |
| --- | --- | --- |
| Sender | `LockSwap(target, counterparty, hashlockSHA256, timeoutSeconds)` | Locks tokens (decimal string `1..18` digits or `units:<amount>`) or an unlocked sender-owned asset (`<assetID>` or `asset:<assetID>`) for `counterparty` under a 64-hex SHA-256 `hashlockSHA256` until `txTime + timeoutSeconds`. Returns `swapID`. |
| Counterparty | `ClaimSwap(swapID, preimage)` | Before expiry, verifies `SHA256(preimage) == hashlockSHA256` (UTF-8 input), transfers the locked tokens or asset to `counterparty`, and records `preimage` on-chain so a paired counterparty can claim the second leg. |
| Sender | `RefundSwap(swapID)` | After `txTime >= expiresAt`, returns locked tokens or unlocks the asset for `sender`. |

Use `Balance(id)`, `TotalSupply()`, `Asset(id)`, `Offer(id)`, `Receipt(payer, reference)`, `Channel(id)`, and `Swap(id)` to query committed state. Inspect the asset, offer, channel, and swap terms before signing acceptance. Channel members can read these records.

Use the same reference when retrying a payment. If the original response was lost, query the receipt and compare the payee and units. Every successful payment permanently consumes that payer's reference. A cancelled offer likewise retains its ID, so an old acceptance cannot buy a relisted asset at a new price.

Concurrent acceptance and cancellation both read the same open offer and asset. Fabric validates the versions of those keys at commit. After one transition commits, a competing proposal endorsed against the old versions cannot commit its writes. Clients must wait for a valid commit and inspect current state before retrying. Recovery requires the seller to submit a cancellation while the channel is available. [Fabric read-write set semantics](https://hyperledger-fabric.readthedocs.io/en/latest/readwrite.html)

## Running it

Run unit tests from this directory with `npm ci` and `npm test`. For a live run, use Bash, `sha256sum`, `jq`, and a running two-organization Fabric samples test network. From its `test-network` directory run:

```bash
bash ../payment-exchange/deploy.sh
bash ../payment-exchange/smoke.sh --initialize
```

Use `--initialize` only on a fresh contract. It issues 1,000 demo units to the registered Org1 admin. On an initialized deployment, run `bash ../payment-exchange/smoke.sh` with at least 12 units in that account. Each run creates an asset, cancels its first offer, pays one unit directly, settles the second offer for three units, opens and tops up a PayWord micropayment channel to six units, batch-claims two units and cooperatively closes at three units, and executes a two-unit HTLC atomic swap. The script checks the receipt, final ownership, channel/swap states, balances (net -9/+9), and supply. For a different channel, pass its name to `deploy.sh` and set `CHANNEL_NAME` for `smoke.sh`.

## Verified local run

On November 23, 2026, Org1 and Org2 peers on `mychannel` committed the one-unit payment and three-unit sale on Fabric 2.5.16, chaincode definition 1.1, sequence 2. The seller cancelled the first offer before relisting. Both peers returned the buyer as owner, buyer balance 996, seller balance 4 and supply 1,000. All three unit tests also passed.

| Operation | Valid transaction ID |
| --- | --- |
| Cancel first offer | `f5c481d666b0ca220fa87d456867485470a25c8d9743694fd8014b88caa81260` |
| Pay one unit | `7fb47b8e67621776c3362e311f837bb4af9d6dd6e4fecfa43507b8e244397133` |
| Settle second offer | `1dfe7fc5b14c750ead6fb98aa2bb3e7608c01e903d49231beba274ba724aa78d` |

## Repositories and sources used

| Source | Use |
| --- | --- |
| [Project fork at the starting revision](https://github.com/KhangNguyen2005/fabric-samples/tree/764041827eb74aad24c07b2440546761b5f22949), [local benchmark specification](../benchmarks/exchange/DEMO_DAY.md) | Implementation workspace, payment invariants, signer roles, cancellation and recovery requirements. The exchange state machine and tests were written for this project. |
| [Upstream Fabric samples](https://github.com/hyperledger/fabric-samples), [JavaScript sample in the pinned fork](https://github.com/KhangNguyen2005/fabric-samples/tree/764041827eb74aad24c07b2440546761b5f22949/asset-transfer-basic/chaincode-javascript) | Contract registration, Node startup command and compatible Fabric package versions. |
| [Fabric chaincode Node](https://github.com/hyperledger/fabric-chaincode-node), [Fabric protobuf bindings](https://github.com/hyperledger/fabric-protos) | Fabric Contract API and shim 2.5.6 supply transaction dispatch, authenticated identities, and ledger access. The protobuf binding is pinned to 0.2.1 so the shim and generated client share gRPC credentials. |
| [Hyperledger Fabric v2.5.16](https://github.com/hyperledger/fabric/tree/v2.5.16), [read-write validation](https://hyperledger-fabric.readthedocs.io/en/latest/readwrite.html), [test network guide](https://hyperledger-fabric.readthedocs.io/en/latest/test_network.html) | Peer, orderer, CLI, commit validation and deployment lifecycle. |
| [Test-network scripts in the fork](https://github.com/KhangNguyen2005/fabric-samples/tree/764041827eb74aad24c07b2440546761b5f22949/test-network), [workspace resume script](../../../scripts/resume-milestone-a.sh) | Test identities, TLS endpoints, deployment scripts, existing local channel startup. |
| [Node.js](https://github.com/nodejs/node), [jq](https://github.com/jqlang/jq) | SHA-256 identity derivation, certificate inspection, exact integer arithmetic, unit tests, and CLI JSON construction and checks. |

The [full package and repository inventory](DEPENDENCIES.md) lists direct and transitive chaincode packages. The [lockfile](package-lock.json) pins each distribution URL and integrity hash.
