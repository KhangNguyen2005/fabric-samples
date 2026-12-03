'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const [FairExchange] = require('..').contracts;

// Buffer writes per proposal. Failed proposals leave the committed map untouched.
function ledger(options = {}) {
    const contract = new FairExchange();
    const state = new Map();
    let sequence = 0;
    let nowSeconds = options.startTime ?? 1700000000;
    const call = async (name, method, ...args) => {
        const writes = new Map();
        const rawId = String(++sequence);
        const id = options.hexIds ? createHash('sha256').update('tx-' + rawId).digest('hex') : rawId;
        const msp = name === 'issuer' || name === 'org1user' ? 'Org1MSP' : 'Org2MSP';
        const ctx = {
            clientIdentity: {
                getMSPID: () => msp,
                getID: () => name,
                assertAttributeValue: () => name === 'issuer'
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

test('admin InitializeSupply and Fund enforce Org1 admin auth and conserve exact supply', async () => {
    const { call, issuer, buyer, seller } = await setup();
    await call('org1user', 'Register');

    await assert.rejects(call('buyer', 'InitializeSupply', '1'), /admin/);
    await assert.rejects(call('org1user', 'InitializeSupply', '1'), /admin/);
    await assert.rejects(call('issuer', 'InitializeSupply', '1'), /already initialized/);

    // Non-admin callers (both Org2 and non-admin Org1) cannot call Fund.
    await assert.rejects(call('buyer', 'Fund', seller, '1'), /admin/);
    await assert.rejects(call('org1user', 'Fund', buyer, '1'), /admin/);

    // Invalid amounts, self-funding, and unregistered targets are rejected.
    for (const invalid of ['0', '-1', '0.5', '1e3', '01', '1000000000000000000']) {
        await assert.rejects(call('issuer', 'Fund', buyer, invalid), /positive integer/);
    }
    await assert.rejects(call('issuer', 'Fund', issuer, '1'), /different recipient/);
    await assert.rejects(call('issuer', 'Fund', 'unregistered-id', '1'), /Missing ledger record/);

    const funded = await call('issuer', 'Fund', buyer, '1');
    assert.deepEqual(funded, { admin: issuer, payee: buyer, units: '1' });
    await call('buyer', 'Register');
    assert.equal(await call('buyer', 'Balance', buyer), '1');
    assert.equal(await call('issuer', 'Balance', issuer), '999999999999999998');

    await call('issuer', 'Fund', seller, '2');
    const total = BigInt(await call('issuer', 'Balance', issuer))
        + BigInt(await call('buyer', 'Balance', buyer))
        + BigInt(await call('seller', 'Balance', seller));
    assert.equal(total.toString(), await call('issuer', 'TotalSupply'));
});

test('only the named buyer settles and ownership and balances change together', async () => {
    const { call, buyer, seller } = await setup();
    await assert.rejects(call('seller', 'CreateAsset', '   '), /Invalid description/);
    const asset = await call('seller', 'CreateAsset', 'dataset licence');
    await assert.rejects(call('issuer', 'OpenOffer', asset, buyer, '3'), /owned by the seller/);
    const offer = await call('seller', 'OpenOffer', asset, buyer, '3');
    await assert.rejects(call('seller', 'OpenOffer', asset, buyer, '1'), /unlocked/);
    await assert.rejects(call('issuer', 'AcceptOffer', offer), /designated buyer/);
    await assert.rejects(call('buyer', 'CancelOffer', offer), /seller/);
    await assert.rejects(call('buyer', 'AcceptOffer', offer), /Insufficient/);
    assert.equal((await call('buyer', 'Asset', asset)).lock, offer);

    await call('issuer', 'Fund', buyer, '4');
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

test('HTLC token swap enforces preimage verification, counterparty auth, and timeout refund', async () => {
    const { call, issuer, buyer, seller } = await setup({ hexIds: true });
    await call('issuer', 'Fund', buyer, '25');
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
    await call('issuer', 'Fund', buyer, '50');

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

test('fabric-shim ChaincodeFromContract compiles FairExchange metadata and excludes Pay/channel methods', () => {
    const ChaincodeFromContract = require('fabric-shim/lib/contract-spi/chaincodefromcontract');
    const JSONSerializer = require('fabric-contract-api/lib/jsontransactionserializer');
    const cc = new ChaincodeFromContract(
        [FairExchange],
        { transaction: 'json', serializers: { json: JSONSerializer } },
        {},
        'fairexchange',
        '1.0'
    );
    const txNames = cc.metadata.contracts.FairExchange.transactions.map(t => t.name);
    const expected = [
        'AccountID', 'Register', 'InitializeSupply', 'Fund', 'TotalSupply', 'Balance',
        'Asset', 'Offer', 'Swap',
        'CreateAsset', 'OpenOffer', 'AcceptOffer', 'CancelOffer',
        'LockSwap', 'ClaimSwap', 'RefundSwap'
    ];
    for (const name of expected) {
        assert.ok(txNames.includes(name), `Missing contract transaction ${name}`);
    }
    assert.equal(txNames.length, expected.length);

    const instance = new FairExchange();
    const removed = [
        'Pay', 'Receipt', 'Channel',
        'OpenChannel', 'TopUpChannel', 'ClaimChannel', 'CooperativeClose',
        'StartDispute', 'SettleDispute', 'RefundExpiredChannel',
        'parseChannelAnchor', 'verifyHashChain', 'verifySignature', 'verifySignedVoucher'
    ];
    for (const forbidden of removed) {
        assert.equal(txNames.includes(forbidden), false, `Removed method ${forbidden} leaked into metadata`);
        assert.equal(FairExchange.prototype[forbidden], undefined, `Removed method ${forbidden} exists on prototype`);
        assert.equal(instance[forbidden], undefined, `Removed method ${forbidden} exists on instance`);
    }
});
