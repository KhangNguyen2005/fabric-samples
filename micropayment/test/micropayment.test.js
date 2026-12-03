'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const { createHash, generateKeyPairSync, sign } = require('node:crypto');
const [MicropaymentChannel] = require('..').contracts;

// Buffer writes per proposal. Failed proposals leave the committed map untouched.
function ledger(options = {}) {
    const contract = new MicropaymentChannel();
    const state = new Map();
    let sequence = 0;
    let nowSeconds = options.startTime ?? 1700000000;
    const certs = options.certs ?? new Map();
    const adminNames = new Set(options.adminNames ?? ['issuer']);
    const org1Names = new Set(options.org1Names ?? ['issuer']);
    const call = async (name, method, ...args) => {
        const writes = new Map();
        const rawId = String(++sequence);
        const id = options.hexIds ? createHash('sha256').update('tx-' + rawId).digest('hex') : rawId;
        const ctx = {
            clientIdentity: {
                getMSPID: () => org1Names.has(name) ? 'Org1MSP' : 'Org2MSP',
                getID: () => name,
                assertAttributeValue: () => adminNames.has(name),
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

test('InitializeSupply and Fund enforce Org1 admin authorization and conserve exact TotalSupply', async () => {
    const fresh = ledger({ org1Names: ['issuer', 'org1User'], adminNames: ['issuer'] });
    const issuer = await fresh('issuer', 'Register');
    const org1User = await fresh('org1User', 'Register');
    const buyer = await fresh('buyer', 'Register');

    await assert.rejects(fresh('buyer', 'Fund', buyer, '1'), /Org1 admin/);
    await assert.rejects(fresh('org1User', 'Fund', buyer, '1'), /Org1 admin/);
    await assert.rejects(fresh('issuer', 'Fund', buyer, '1'), /Missing ledger record supply/);
    await assert.rejects(fresh('buyer', 'InitializeSupply', '1'), /Org1 admin/);
    await assert.rejects(fresh('org1User', 'InitializeSupply', '1'), /Org1 admin/);

    await fresh('issuer', 'InitializeSupply', '999999999999999999');
    await assert.rejects(fresh('issuer', 'InitializeSupply', '1'), /already initialized/);
    assert.equal(await fresh('issuer', 'TotalSupply'), '999999999999999999');

    for (const invalid of ['0', '-1', '0.5', '1e3', '01', '1000000000000000000']) {
        await assert.rejects(fresh('issuer', 'Fund', buyer, invalid), /positive integer/);
    }
    await assert.rejects(fresh('issuer', 'Fund', issuer, '1'), /different recipient/);
    await assert.rejects(fresh('issuer', 'Fund', 'unregistered-id', '1'), /Missing ledger record wallet:/);

    const funded = await fresh('issuer', 'Fund', buyer, '25');
    assert.deepEqual(funded, { funder: issuer, payee: buyer, units: '25' });
    assert.equal(await fresh('buyer', 'Balance', buyer), '25');
    assert.equal(await fresh('issuer', 'Balance', issuer), '999999999999999974');

    const total = BigInt(await fresh('issuer', 'Balance', issuer))
        + BigInt(await fresh('org1User', 'Balance', org1User))
        + BigInt(await fresh('buyer', 'Balance', buyer));
    assert.equal(total.toString(), await fresh('issuer', 'TotalSupply'));
    await assert.rejects(fresh('issuer', 'Fund', buyer, '999999999999999975'), /Insufficient balance/);
});

test('micropayment channel settles PayWord hash-chain ticks in O(1) transactions and conserves supply', async () => {
    const { call, issuer, buyer, seller } = await setup({ hexIds: true });
    await call('issuer', 'Fund', buyer, '20');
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
    const { call, buyer, seller } = await setup({ hexIds: true });
    await call('issuer', 'Fund', buyer, '30');

    // Ed25519 explicit SPKI PEM public key.
    const ed = generateKeyPairSync('ed25519');
    const edPem = ed.publicKey.export({ type: 'spki', format: 'pem' });
    const edCh = await call('buyer', 'OpenChannel', seller, '10', '300', edPem);

    const voucher1 = sign(null, Buffer.from(`MicropaymentChannel:ChannelVoucher:${edCh}:4:1`), ed.privateKey).toString('base64');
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

    const closeSig = sign(null, Buffer.from(`MicropaymentChannel:ChannelClose:${edCh}:7:2`), ed.privateKey).toString('base64');
    await call('seller', 'CooperativeClose', edCh, '7', '2', closeSig);
    assert.equal(await call('seller', 'Balance', seller), '7');
    assert.equal(await call('buyer', 'Balance', buyer), '23');

    // ECDSA P-256 explicit SPKI PEM public key + raw signature ClaimChannel.
    const ec = generateKeyPairSync('ec', { namedCurve: 'P-256' });
    const ecPem = ec.publicKey.export({ type: 'spki', format: 'pem' });
    const ecCh = await call('buyer', 'OpenChannel', seller, '8', '300', ecPem);
    const ecSig = sign('sha256', Buffer.from(`MicropaymentChannel:ChannelVoucher:${ecCh}:8`), ec.privateKey).toString('hex');
    const settled = await call('seller', 'ClaimChannel', ecCh, '8', ecSig);
    assert.equal(settled.status, 'closed');
    assert.equal(await call('seller', 'Balance', seller), '15');
    assert.equal(await call('buyer', 'Balance', buyer), '15');

    // Backward-compatible PaymentExchange voucher prefix + payee voluntary zero-unclaimed close.
    const legacyCh = await call('buyer', 'OpenChannel', seller, '5', '300', edPem);
    const legacyVoucher = sign(null, Buffer.from(`PaymentExchange:ChannelVoucher:${legacyCh}:2:1`), ed.privateKey).toString('base64');
    await call('seller', 'ClaimChannel', legacyCh, '2', JSON.stringify({ nonce: '1', sig: legacyVoucher }));
    const released = await call('seller', 'CooperativeClose', legacyCh, '2', '2', '');
    assert.equal(released.status, 'closed');
    assert.equal(await call('seller', 'Balance', seller), '17');
    assert.equal(await call('buyer', 'Balance', buyer), '13');
});

test('micropayment channel dispute challenge window and expiry refund protect both parties', async () => {
    const { call, issuer, buyer, seller } = await setup({ hexIds: true });
    await call('issuer', 'Fund', buyer, '20');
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

test('MicropaymentChannel excludes Pay/Receipt and all DvP/HTLC fair-exchange methods', () => {
    const excluded = [
        'Pay', 'Receipt',
        'Asset', 'Offer', 'CreateAsset', 'OpenOffer', 'AcceptOffer', 'CancelOffer',
        'Swap', 'LockSwap', 'ClaimSwap', 'RefundSwap'
    ];
    for (const method of excluded) {
        assert.equal(typeof MicropaymentChannel.prototype[method], 'undefined', `Unexpected method ${method}`);
    }

    const ChaincodeFromContract = require('fabric-shim/lib/contract-spi/chaincodefromcontract');
    const JSONSerializer = require('fabric-contract-api/lib/jsontransactionserializer');
    const cc = new ChaincodeFromContract(
        [MicropaymentChannel],
        { transaction: 'json', serializers: { json: JSONSerializer } },
        {},
        'micropayment',
        '1.0'
    );
    const txNames = cc.metadata.contracts.MicropaymentChannel.transactions.map(t => t.name);
    for (const method of excluded) {
        assert.ok(!txNames.includes(method), `Unexpected contract metadata transaction ${method}`);
    }
});

test('fabric-shim ChaincodeFromContract compiles MicropaymentChannel metadata without error', () => {
    const ChaincodeFromContract = require('fabric-shim/lib/contract-spi/chaincodefromcontract');
    const JSONSerializer = require('fabric-contract-api/lib/jsontransactionserializer');
    const cc = new ChaincodeFromContract(
        [MicropaymentChannel],
        { transaction: 'json', serializers: { json: JSONSerializer } },
        {},
        'micropayment',
        '1.0'
    );
    const txNames = cc.metadata.contracts.MicropaymentChannel.transactions.map(t => t.name);
    const expected = [
        'AccountID', 'Register', 'InitializeSupply', 'Fund', 'TotalSupply', 'Balance',
        'Channel', 'OpenChannel', 'TopUpChannel', 'ClaimChannel',
        'CooperativeClose', 'StartDispute', 'SettleDispute', 'RefundExpiredChannel'
    ];
    for (const name of expected) {
        assert.ok(txNames.includes(name), `Missing contract transaction ${name}`);
    }
    assert.equal(txNames.length, expected.length);
});
