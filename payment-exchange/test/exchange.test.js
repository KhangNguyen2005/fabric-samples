'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const { createHash, generateKeyPairSync, sign } = require('node:crypto');
const [PaymentExchange] = require('..').contracts;

// Buffer writes per proposal. Failed proposals leave the committed map untouched.
function ledger(options = {}) {
    const contract = new PaymentExchange();
    const state = new Map();
    let sequence = 0;
    let nowSeconds = options.startTime ?? 1700000000;
    const certs = options.certs ?? new Map();
    const call = async (name, method, ...args) => {
        const writes = new Map();
        const rawId = String(++sequence);
        const id = options.hexIds ? createHash('sha256').update('tx-' + rawId).digest('hex') : rawId;
        const ctx = {
            clientIdentity: {
                getMSPID: () => name === 'issuer' ? 'Org1MSP' : 'Org2MSP',
                getID: () => name,
                assertAttributeValue: () => name === 'issuer',
                ...(certs.has(name) ? { getIDBytes: () => certs.get(name) } : {})
            },
            stub: {
                getTxID: () => id,
                getTxTimestamp: () => ({
                    nanos: 0,
                    seconds: {
                        low: nowSeconds >>> 0,
                        high: Math.floor(nowSeconds / 0x100000000),
                        unsigned: true,
                        toNumber: () => nowSeconds
                    }
                }),
                getState: async key => state.get(key) || Buffer.alloc(0),
                putState: async (key, value) => writes.set(key, value)
            }
        };
        const result = await contract[method](ctx, ...args);
        for (const [key, value] of writes) state.set(key, value);
        return result;
    };
    call.advanceTime = seconds => { nowSeconds += seconds; };
    call.now = () => nowSeconds;
    return call;
}

async function setup(options = {}) {
    const call = ledger(options);
    const issuer = await call('issuer', 'Register');
    const buyer = await call('buyer', 'Register');
    const seller = await call('seller', 'Register');
    await call('issuer', 'InitializeSupply', '999999999999999999');
    return { call, issuer, buyer, seller };
}

function sha256(value) {
    return createHash('sha256').update(value, 'utf8').digest('hex');
}

function makeHashChain(seed, length) {
    const chain = [seed];
    for (let i = 0; i < length; i++) {
        chain.push(sha256(chain[chain.length - 1]));
    }
    // chain[0] = w_N (final preimage), chain[N] = w_0 (anchor), chain[N - k] = w_k
    return {
        anchor: chain[length],
        at: k => chain[length - k]
    };
}

test('one-unit payment conserves exact supply and has a payer-scoped receipt', async () => {
    const { call, issuer, buyer } = await setup();
    await assert.rejects(call('buyer', 'InitializeSupply', '1'), /admin/);
    await assert.rejects(call('issuer', 'InitializeSupply', '1'), /already initialized/);
    const receipt = await call('issuer', 'Pay', buyer, '1', 'invoice-1');
    assert.deepEqual(await call('buyer', 'Receipt', issuer, 'invoice-1'), receipt);
    await assert.rejects(call('issuer', 'Pay', buyer, '2', 'invoice-1'), /already used/);
    await assert.rejects(call('buyer', 'Pay', issuer, '2', 'invoice-1'), /Insufficient/);
    for (const invalid of ['0', '-1', '0.5', '1e3', '01', '1000000000000000000']) {
        await assert.rejects(call('issuer', 'Pay', buyer, invalid, 'fresh'), /positive integer/);
    }
    await assert.rejects(call('issuer', 'Pay', issuer, '1', 'self'), /different recipient/);
    await call('buyer', 'Register');
    assert.equal(await call('buyer', 'Balance', buyer), '1');
    assert.equal(await call('issuer', 'Balance', issuer), '999999999999999998');
    await call('buyer', 'Pay', issuer, '1', 'invoice-1');
    assert.equal(await call('issuer', 'Balance', issuer), await call('issuer', 'TotalSupply'));
});

test('only the named buyer settles and ownership and balances change together', async () => {
    const { call, buyer, seller } = await setup();
    const asset = await call('seller', 'CreateAsset', 'dataset licence');
    await assert.rejects(call('issuer', 'OpenOffer', asset, buyer, '3'), /owned by the seller/);
    const offer = await call('seller', 'OpenOffer', asset, buyer, '3');
    await assert.rejects(call('seller', 'OpenOffer', asset, buyer, '1'), /unlocked/);
    await assert.rejects(call('issuer', 'AcceptOffer', offer), /designated buyer/);
    await assert.rejects(call('buyer', 'CancelOffer', offer), /seller/);
    await assert.rejects(call('buyer', 'AcceptOffer', offer), /Insufficient/);
    assert.equal((await call('buyer', 'Asset', asset)).lock, offer);
    await call('issuer', 'Pay', buyer, '4', 'fund');
    await call('buyer', 'AcceptOffer', offer);
    assert.equal((await call('seller', 'Asset', asset)).owner, buyer);
    assert.equal((await call('seller', 'Offer', offer)).status, 'settled');
    assert.equal(await call('buyer', 'Balance', buyer), '1');
    assert.equal(await call('seller', 'Balance', seller), '3');
    await assert.rejects(call('buyer', 'AcceptOffer', offer), /closed/);
    await assert.rejects(call('seller', 'CancelOffer', offer), /closed/);
});

test('seller recovers the asset on buyer abandonment and old consent cannot settle a new offer', async () => {
    const { call, buyer, seller } = await setup();
    const asset = await call('seller', 'CreateAsset', 'serial 24');
    const old = await call('seller', 'OpenOffer', asset, buyer, '1');
    await call('seller', 'CancelOffer', old);
    assert.equal((await call('seller', 'Asset', asset)).owner, seller);
    assert.equal((await call('seller', 'Asset', asset)).lock, '');
    const fresh = await call('seller', 'OpenOffer', asset, buyer, '2');
    assert.notEqual(fresh, old);
    await assert.rejects(call('buyer', 'AcceptOffer', old), /closed/);
    assert.equal((await call('seller', 'Asset', asset)).lock, fresh);
    assert.equal(await call('seller', 'Balance', seller), '0');
});

test('micropayment channel settles PayWord hash-chain ticks in O(1) transactions and conserves supply', async () => {
    const { call, issuer, buyer, seller } = await setup({ hexIds: true });
    await call('issuer', 'Pay', buyer, '20', 'fund-ch');
    const chain = makeHashChain('payword-seed-secret', 6);

    await assert.rejects(call('buyer', 'OpenChannel', buyer, '5', '60', chain.anchor), /different payee/);
    await assert.rejects(call('buyer', 'OpenChannel', seller, '0', '60', chain.anchor), /positive integer/);
    await assert.rejects(call('buyer', 'OpenChannel', seller, '5', '0', chain.anchor), /positive integer/);
    await assert.rejects(call('buyer', 'OpenChannel', seller, '5', '60', 'not-a-hash'), /Invalid channel anchor/);

    const channelID = await call('buyer', 'OpenChannel', seller, '4', '120', chain.anchor);
    assert.equal(await call('buyer', 'Balance', buyer), '16');

    await assert.rejects(call('seller', 'TopUpChannel', channelID, '2'), /Only the payer/);
    await call('buyer', 'TopUpChannel', channelID, '2');
    assert.equal(await call('buyer', 'Balance', buyer), '14');
    assert.equal((await call('buyer', 'Channel', channelID)).deposit, '6');

    // Wrong preimage and unauthorized caller rejected.
    await assert.rejects(call('buyer', 'ClaimChannel', channelID, '2', chain.at(2)), /Only the channel payee/);
    await assert.rejects(call('seller', 'ClaimChannel', channelID, '2', chain.at(1)), /Invalid hash-chain preimage/);
    await assert.rejects(call('seller', 'ClaimChannel', channelID, '7', chain.at(6)), /exceeds channel deposit/);

    // Batch-claim 3 off-chain micropayments (w_1, w_2, w_3) in a single on-chain transaction.
    const claimed = await call('seller', 'ClaimChannel', channelID, '3', chain.at(3));
    assert.equal(claimed.claimed, '3');
    assert.equal(claimed.status, 'open');
    assert.equal(await call('seller', 'Balance', seller), '3');

    // Replay / under-claim protection.
    await assert.rejects(call('seller', 'ClaimChannel', channelID, '3', chain.at(3)), /must exceed current claimed/);
    await assert.rejects(call('seller', 'ClaimChannel', channelID, '2', chain.at(2)), /must exceed current claimed/);

    // CooperativeClose with finalAmount=5 using w_5 settles remaining 2 to seller and refunds 1 to buyer.
    await assert.rejects(call('seller', 'CooperativeClose', channelID, '5', '1', chain.at(5)), /Stale channel nonce/);
    await assert.rejects(call('seller', 'CooperativeClose', channelID, '2', '2', chain.at(2)), /below already claimed/);
    const closed = await call('seller', 'CooperativeClose', channelID, '5', '2', chain.at(5));
    assert.equal(closed.status, 'closed');
    assert.equal(closed.claimed, '5');
    assert.equal(await call('seller', 'Balance', seller), '5');
    assert.equal(await call('buyer', 'Balance', buyer), '15');

    // Closed channel rejects further transitions.
    await assert.rejects(call('buyer', 'TopUpChannel', channelID, '1'), /open channel/);
    await assert.rejects(call('seller', 'ClaimChannel', channelID, '6', chain.at(6)), /finalized/);

    const total = BigInt(await call('issuer', 'Balance', issuer))
        + BigInt(await call('buyer', 'Balance', buyer))
        + BigInt(await call('seller', 'Balance', seller));
    assert.equal(total.toString(), await call('issuer', 'TotalSupply'));
});

test('micropayment channel verifies Ed25519 and ECDSA P-256 off-chain vouchers deterministically', async () => {
    const { call, issuer, buyer, seller } = await setup({ hexIds: true });
    await call('issuer', 'Pay', buyer, '30', 'fund-sig');

    // Ed25519 explicit SPKI PEM public key.
    const ed = generateKeyPairSync('ed25519');
    const edPem = ed.publicKey.export({ type: 'spki', format: 'pem' });
    const edCh = await call('buyer', 'OpenChannel', seller, '10', '300', edPem);

    const voucher1 = sign(null, Buffer.from(`PaymentExchange:ChannelVoucher:${edCh}:4:1`), ed.privateKey).toString('base64');
    await assert.rejects(
        call('seller', 'ClaimChannel', edCh, '5', JSON.stringify({ nonce: '1', sig: voucher1 })),
        /Invalid payer voucher signature/
    );
    await call('seller', 'ClaimChannel', edCh, '4', JSON.stringify({ nonce: '1', sig: voucher1 }));
    assert.equal(await call('seller', 'Balance', seller), '4');

    // Stale nonce in voucher rejected.
    await assert.rejects(
        call('seller', 'ClaimChannel', edCh, '6', JSON.stringify({ nonce: '1', sig: voucher1 })),
        /Stale channel nonce/
    );

    const closeSig = sign(null, Buffer.from(`PaymentExchange:ChannelVoucher:${edCh}:7:2`), ed.privateKey).toString('base64');
    await call('seller', 'CooperativeClose', edCh, '7', '2', closeSig);
    assert.equal(await call('seller', 'Balance', seller), '7');
    assert.equal(await call('buyer', 'Balance', buyer), '23');

    // ECDSA P-256 explicit SPKI PEM public key + raw signature ClaimChannel.
    const ec = generateKeyPairSync('ec', { namedCurve: 'P-256' });
    const ecPem = ec.publicKey.export({ type: 'spki', format: 'pem' });
    const ecCh = await call('buyer', 'OpenChannel', seller, '8', '300', ecPem);
    const ecSig = sign('sha256', Buffer.from(`PaymentExchange:ChannelVoucher:${ecCh}:8`), ec.privateKey).toString('hex');
    const settled = await call('seller', 'ClaimChannel', ecCh, '8', ecSig);
    assert.equal(settled.status, 'closed');
    assert.equal(await call('seller', 'Balance', seller), '15');
    assert.equal(await call('buyer', 'Balance', buyer), '15');
});

test('micropayment channel dispute challenge window and expiry refund protect both parties', async () => {
    const { call, issuer, buyer, seller } = await setup({ hexIds: true });
    await call('issuer', 'Pay', buyer, '20', 'fund-dispute');
    const chain = makeHashChain('dispute-seed', 5);

    const ch1 = await call('buyer', 'OpenChannel', seller, '10', '100', chain.anchor);

    // Stale/invalid dispute attempts rejected.
    await assert.rejects(call('buyer', 'StartDispute', ch1, '2', '0'), /Stale channel nonce/);
    await assert.rejects(call('buyer', 'StartDispute', ch1, '11', '1'), /exceed channel deposit/);
    await assert.rejects(call('seller', 'StartDispute', ch1, '5', '1'), /without proof/);

    // Buyer starts dispute proposing 2 units; payee counters with hash-chain proof for 4 units.
    await call('buyer', 'StartDispute', ch1, '2', '1');
    await assert.rejects(call('buyer', 'StartDispute', ch1, '2', '1'), /Stale dispute nonce/);
    await assert.rejects(call('buyer', 'StartDispute', ch1, '1', '2'), /cannot decrease/);
    await assert.rejects(call('buyer', 'SettleDispute', ch1), /challenge window has not elapsed/);

    await call('seller', 'ClaimChannel', ch1, '4', chain.at(4));
    assert.equal(await call('seller', 'Balance', seller), '4');
    assert.equal((await call('buyer', 'Channel', ch1)).dispute.units, '4');

    call.advanceTime(100);
    const finalized = await call('buyer', 'SettleDispute', ch1);
    assert.equal(finalized.status, 'closed');
    assert.equal(await call('seller', 'Balance', seller), '4');
    assert.equal(await call('buyer', 'Balance', buyer), '16');

    // Expiry refund path.
    const ch2 = await call('buyer', 'OpenChannel', seller, '5', '60', '');
    await assert.rejects(call('buyer', 'RefundExpiredChannel', ch2), /has not expired/);
    await assert.rejects(call('seller', 'RefundExpiredChannel', ch2), /Only the payer/);
    call.advanceTime(60);
    await assert.rejects(call('buyer', 'TopUpChannel', ch2, '1'), /Channel expired/);
    const refunded = await call('buyer', 'RefundExpiredChannel', ch2);
    assert.equal(refunded.status, 'refunded');
    assert.equal(await call('buyer', 'Balance', buyer), '16');

    const total = BigInt(await call('issuer', 'Balance', issuer))
        + BigInt(await call('buyer', 'Balance', buyer))
        + BigInt(await call('seller', 'Balance', seller));
    assert.equal(total.toString(), await call('issuer', 'TotalSupply'));
});

test('HTLC token swap enforces preimage verification, counterparty auth, and timeout refund', async () => {
    const { call, issuer, buyer, seller } = await setup({ hexIds: true });
    await call('issuer', 'Pay', buyer, '25', 'fund-htlc');
    const preimage = 'htlc-secret-preimage-1';
    const hashlock = sha256(preimage);

    await assert.rejects(call('buyer', 'LockSwap', '10', buyer, hashlock, '60'), /different counterparty/);
    await assert.rejects(call('buyer', 'LockSwap', '10', seller, 'bad-hash', '60'), /Invalid hashlock/);
    await assert.rejects(call('buyer', 'LockSwap', '30', seller, hashlock, '60'), /Insufficient balance/);

    // Swap 1: valid preimage claim before expiry.
    const swap1 = await call('buyer', 'LockSwap', '10', seller, hashlock, '120');
    assert.equal(await call('buyer', 'Balance', buyer), '15');
    assert.equal((await call('seller', 'Swap', swap1)).status, 'locked');

    await assert.rejects(call('buyer', 'ClaimSwap', swap1, preimage), /designated counterparty/);
    await assert.rejects(call('seller', 'ClaimSwap', swap1, 'wrong-preimage'), /Invalid preimage/);
    await assert.rejects(call('buyer', 'RefundSwap', swap1), /has not expired/);

    const claimed = await call('seller', 'ClaimSwap', swap1, preimage);
    assert.equal(claimed.status, 'claimed');
    assert.equal(claimed.preimage, preimage);
    assert.equal(await call('seller', 'Balance', seller), '10');
    await assert.rejects(call('seller', 'ClaimSwap', swap1, preimage), /already closed/);
    await assert.rejects(call('buyer', 'RefundSwap', swap1), /already closed/);

    // Swap 2: early refund rejected, expired claim rejected, expired refund succeeds.
    const swap2 = await call('buyer', 'LockSwap', '5', seller, sha256('secret-2'), '60');
    assert.equal(await call('buyer', 'Balance', buyer), '10');
    await assert.rejects(call('buyer', 'RefundSwap', swap2), /has not expired/);

    call.advanceTime(60);
    await assert.rejects(call('seller', 'ClaimSwap', swap2, 'secret-2'), /Swap expired/);
    await assert.rejects(call('seller', 'RefundSwap', swap2), /Only the swap sender/);
    const refunded = await call('buyer', 'RefundSwap', swap2);
    assert.equal(refunded.status, 'refunded');
    assert.equal(await call('buyer', 'Balance', buyer), '15');

    const total = BigInt(await call('issuer', 'Balance', issuer))
        + BigInt(await call('buyer', 'Balance', buyer))
        + BigInt(await call('seller', 'Balance', seller));
    assert.equal(total.toString(), await call('issuer', 'TotalSupply'));
});

test('HTLC asset-for-payment atomic swap settles atomically and supports asset timeout refund', async () => {
    const { call, issuer, buyer, seller } = await setup({ hexIds: true });
    await call('issuer', 'Pay', buyer, '50', 'fund-atomic');

    const assetA = await call('seller', 'CreateAsset', 'atomic-swap-licence-A');
    const preimage = 'atomic-swap-preimage-xyz';
    const hashlock = sha256(preimage);

    // Step 1: Buyer locks 50 tokens for 600s; Seller locks assetA for 300s under same hashlock.
    const tokenSwap = await call('buyer', 'LockSwap', '50', seller, hashlock, '600');
    const assetSwap = await call('seller', 'LockSwap', assetA, buyer, hashlock, '300');
    assert.equal((await call('buyer', 'Asset', assetA)).lock, assetSwap);
    await assert.rejects(call('seller', 'OpenOffer', assetA, buyer, '50'), /unlocked asset/);

    // Step 2: Buyer claims assetA by revealing preimage on-chain.
    await call('buyer', 'ClaimSwap', assetSwap, preimage);
    assert.equal((await call('buyer', 'Asset', assetA)).owner, buyer);
    assert.equal((await call('buyer', 'Asset', assetA)).lock, '');

    // Step 3: Seller reads revealed preimage from Swap(assetSwap) and claims 50 tokens.
    const revealed = (await call('seller', 'Swap', assetSwap)).preimage;
    assert.equal(revealed, preimage);
    await call('seller', 'ClaimSwap', tokenSwap, revealed);
    assert.equal(await call('seller', 'Balance', seller), '50');
    assert.equal(await call('buyer', 'Balance', buyer), '0');

    // Step 4: Asset timeout refund unlocks asset back to owner.
    const assetB = await call('buyer', 'CreateAsset', 'atomic-swap-licence-B');
    const timedOutAssetSwap = await call('buyer', 'LockSwap', 'asset:' + assetB, seller, sha256('never-revealed'), '90');
    await assert.rejects(call('buyer', 'RefundSwap', timedOutAssetSwap), /has not expired/);
    call.advanceTime(90);
    await call('buyer', 'RefundSwap', timedOutAssetSwap);
    assert.equal((await call('buyer', 'Asset', assetB)).owner, buyer);
    assert.equal((await call('buyer', 'Asset', assetB)).lock, '');
    assert.equal((await call('buyer', 'Swap', timedOutAssetSwap)).status, 'refunded');
});

test('fabric-shim ChaincodeFromContract compiles PaymentExchange metadata without error', () => {
    const ChaincodeFromContract = require('fabric-shim/lib/contract-spi/chaincodefromcontract');
    const JSONSerializer = require('fabric-contract-api/lib/jsontransactionserializer');
    const cc = new ChaincodeFromContract(
        [PaymentExchange],
        { transaction: 'json', serializers: { json: JSONSerializer } },
        {},
        'paymentexchange',
        '1.1'
    );
    const txNames = cc.metadata.contracts.PaymentExchange.transactions.map(t => t.name);
    for (const expected of [
        'AccountID', 'Register', 'InitializeSupply', 'TotalSupply', 'Balance', 'Receipt',
        'Asset', 'Offer', 'Channel', 'Swap', 'Pay', 'CreateAsset', 'OpenOffer',
        'AcceptOffer', 'CancelOffer', 'OpenChannel', 'TopUpChannel', 'ClaimChannel',
        'CooperativeClose', 'StartDispute', 'SettleDispute', 'RefundExpiredChannel',
        'LockSwap', 'ClaimSwap', 'RefundSwap'
    ]) {
        assert.ok(txNames.includes(expected), `Missing contract transaction ${expected}`);
    }
});
