'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {createHash} = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {createWorkloadModule} = require('./asset-transfer');
const {runAuction} = require('./auction-lifecycle');
const {createWorkloadModule: createPaymentExchangeModule} = require('./payment-exchange');

function status(id, result = '', success = true) {
    return {GetID: () => id, GetResult: () => Buffer.from(result), GetStatus: () => success ? 'success' : 'failed'};
}

function sha256Hex(value) {
    return createHash('sha256').update(value, 'utf8').digest('hex');
}

function makePaymentExchangeAdapter(initialUsers = 4, initialBalance = 1000n) {
    const accounts = new Map();
    const balances = new Map();
    const receipts = new Map();
    const assets = new Map();
    const offers = new Map();
    const channels = new Map();
    const swaps = new Map();
    const calls = [];
    let supply = BigInt(initialUsers) * initialBalance;
    let now = 1000;
    let seq = 0;

    function acctFor(user) {
        return sha256Hex(`Org1MSP:${user}`);
    }

    const adapter = {
        calls,
        advanceTime(deltaSeconds) { now += deltaSeconds; },
        corruptSupply(newSupply) { supply = BigInt(newSupply); },
        sendRequests: async r => {
            calls.push(r);
            const caller = acctFor(r.invokerIdentity);
            const args = r.contractArguments || [];
            const tx = `tx-${++seq}`;
            switch (r.contractFunction) {
                case 'Register': {
                    accounts.set(r.invokerIdentity, caller);
                    if (!balances.has(caller)) balances.set(caller, initialBalance);
                    return status(tx, caller);
                }
                case 'TotalSupply':
                    return status(tx, JSON.stringify(supply.toString()));
                case 'Balance':
                    return status(tx, JSON.stringify((balances.get(args[0]) ?? 0n).toString()));
                case 'Pay': {
                    const [payee, unitsStr, ref] = args;
                    const units = BigInt(unitsStr);
                    assert.ok(balances.get(caller) >= units);
                    balances.set(caller, balances.get(caller) - units);
                    balances.set(payee, balances.get(payee) + units);
                    const receipt = {payer: caller, payee, units: unitsStr, reference: ref, tx};
                    receipts.set(`${caller}:${ref}`, receipt);
                    return status(tx, JSON.stringify(receipt));
                }
                case 'Receipt':
                    return status(tx, JSON.stringify(receipts.get(`${args[0]}:${args[1]}`)));
                case 'CreateAsset': {
                    const id = `asset-${seq}`;
                    assets.set(id, {id, description: args[0], owner: caller, lock: ''});
                    return status(tx, id);
                }
                case 'Asset':
                    return status(tx, JSON.stringify(assets.get(args[0])));
                case 'OpenOffer': {
                    const [assetId, buyer, price] = args;
                    const asset = assets.get(assetId);
                    assert.equal(asset.owner, caller);
                    assert.equal(asset.lock, '');
                    const id = `offer-${seq}`;
                    asset.lock = id;
                    offers.set(id, {id, asset: assetId, seller: caller, buyer, price, status: 'open'});
                    return status(tx, id);
                }
                case 'AcceptOffer': {
                    const offer = offers.get(args[0]);
                    const asset = assets.get(offer.asset);
                    assert.equal(offer.status, 'open');
                    assert.equal(caller, offer.buyer);
                    const price = BigInt(offer.price);
                    balances.set(offer.buyer, balances.get(offer.buyer) - price);
                    balances.set(offer.seller, balances.get(offer.seller) + price);
                    asset.owner = offer.buyer;
                    asset.lock = '';
                    offer.status = 'settled';
                    return status(tx, '');
                }
                case 'CancelOffer': {
                    const offer = offers.get(args[0]);
                    const asset = assets.get(offer.asset);
                    assert.equal(offer.status, 'open');
                    assert.equal(caller, offer.seller);
                    asset.lock = '';
                    offer.status = 'cancelled';
                    return status(tx, '');
                }
                case 'Offer':
                    return status(tx, JSON.stringify(offers.get(args[0])));
                case 'OpenChannel': {
                    const [payee, depositStr, timeoutStr, hashAnchor] = args;
                    const deposit = BigInt(depositStr);
                    assert.ok(balances.get(caller) >= deposit);
                    balances.set(caller, balances.get(caller) - deposit);
                    const id = `chan-${seq}`;
                    channels.set(id, {
                        id, payer: caller, payee, deposit: depositStr, claimed: '0', nonce: '0',
                        status: 'open', hashAnchor, initialAnchor: hashAnchor,
                        expiresAt: now + Number(timeoutStr),
                    });
                    return status(tx, id);
                }
                case 'ClaimChannel': {
                    const [channelId, unitsStr, preimage] = args;
                    const ch = channels.get(channelId);
                    assert.equal(caller, ch.payee);
                    const delta = BigInt(unitsStr) - BigInt(ch.claimed);
                    assert.ok(delta > 0n);
                    let cur = preimage;
                    for (let i = 0n; i < delta; i++) cur = sha256Hex(cur);
                    assert.equal(cur, ch.hashAnchor);
                    ch.hashAnchor = preimage;
                    ch.claimed = unitsStr;
                    ch.nonce = (BigInt(ch.nonce) + 1n).toString();
                    balances.set(ch.payee, balances.get(ch.payee) + delta);
                    return status(tx, JSON.stringify(ch));
                }
                case 'CooperativeClose': {
                    const [channelId, finalStr, nonceStr, proof] = args;
                    const ch = channels.get(channelId);
                    assert.equal(caller, ch.payee);
                    const finalUnits = BigInt(finalStr);
                    const claimed = BigInt(ch.claimed);
                    const deposit = BigInt(ch.deposit);
                    assert.ok(BigInt(nonceStr) > BigInt(ch.nonce));
                    if (finalUnits > claimed) {
                        let cur = proof;
                        for (let i = 0n; i < finalUnits - claimed; i++) cur = sha256Hex(cur);
                        assert.equal(cur, ch.hashAnchor);
                    } else {
                        assert.equal(proof, '');
                    }
                    balances.set(ch.payee, balances.get(ch.payee) + (finalUnits - claimed));
                    balances.set(ch.payer, balances.get(ch.payer) + (deposit - finalUnits));
                    ch.claimed = finalStr;
                    ch.nonce = nonceStr;
                    ch.status = 'closed';
                    return status(tx, JSON.stringify(ch));
                }
                case 'Channel':
                    return status(tx, JSON.stringify(channels.get(args[0])));
                case 'LockSwap': {
                    const [target, counterparty, hashlock, timeoutStr] = args;
                    const units = BigInt(target.startsWith('units:') ? target.slice(6) : target);
                    assert.ok(balances.get(caller) >= units);
                    balances.set(caller, balances.get(caller) - units);
                    const id = `swap-${seq}`;
                    swaps.set(id, {
                        id, kind: 'token', amount: units.toString(), sender: caller, counterparty,
                        hashlock, preimage: '', status: 'locked', expiresAt: now + Number(timeoutStr),
                    });
                    return status(tx, id);
                }
                case 'ClaimSwap': {
                    const [swapId, preimage] = args;
                    const sw = swaps.get(swapId);
                    assert.equal(sw.status, 'locked');
                    assert.equal(caller, sw.counterparty);
                    assert.ok(now < sw.expiresAt);
                    assert.equal(sha256Hex(preimage), sw.hashlock);
                    balances.set(sw.counterparty, balances.get(sw.counterparty) + BigInt(sw.amount));
                    sw.status = 'claimed';
                    sw.preimage = preimage;
                    return status(tx, JSON.stringify(sw));
                }
                case 'RefundSwap': {
                    const [swapId] = args;
                    const sw = swaps.get(swapId);
                    assert.equal(sw.status, 'locked');
                    assert.equal(caller, sw.sender);
                    assert.ok(now >= sw.expiresAt);
                    balances.set(sw.sender, balances.get(sw.sender) + BigInt(sw.amount));
                    sw.status = 'refunded';
                    return status(tx, JSON.stringify(sw));
                }
                case 'Swap':
                    return status(tx, JSON.stringify(swaps.get(args[0])));
                default:
                    throw new Error(`Unexpected contract function: ${r.contractFunction}`);
            }
        },
    };
    return adapter;
}

test('asset workload partitions identities, uses disjoint keys and verifies final state', async () => {
    const evidence = fs.mkdtempSync(path.join(os.tmpdir(), 'fabric-workload-'));
    const ledger = new Map();
    const calls = [];
    const adapter = {sendRequests: async r => {
        calls.push(r);
        const [id, ...args] = r.contractArguments;
        if (r.contractFunction === 'CreateAsset') {
            assert.equal(ledger.has(id), false);
            ledger.set(id, {ID: id, Color: args[0], Size: Number(args[1]), Owner: args[2], AppraisedValue: Number(args[3])});
        } else if (r.contractFunction === 'TransferAsset') ledger.get(id).Owner = args[0];
        return status(`tx-${calls.length}`, JSON.stringify(ledger.get(id)));
    }};
    const modules = [];
    for (let worker = 0; worker < 5; worker++) {
        const module = createWorkloadModule();
        await module.initializeWorkloadModule(worker, 5, 0, {users: 20, assetsPerWorker: 4,
            namespace: 'fixture', evidenceDir: evidence, contractId: 'basic', channel: 'mychannel', mspId: 'Org1MSP'}, adapter);
        modules.push(module);
    }
    await Promise.all(modules.flatMap(m => Array.from({length: 4}, () => m.submitTransaction())));
    for (const module of modules) await module.cleanupWorkloadModule();
    const transfers = calls.filter(r => r.contractFunction === 'TransferAsset');
    assert.equal(new Set(transfers.map(r => r.invokerIdentity)).size, 20);
    assert.equal(new Set(transfers.map(r => r.contractArguments[0])).size, 20);
    const row = JSON.parse(fs.readFileSync(path.join(evidence, 'worker-0.jsonl'), 'utf8').trim().split('\n').at(-1));
    assert.equal(row.complete, true);
});

test('failed transfer stops subsequent writes and cannot pass final verification', async () => {
    const evidence = fs.mkdtempSync(path.join(os.tmpdir(), 'fabric-workload-failure-'));
    const adapter = {sendRequests: async r => status('tx', '{}', r.contractFunction !== 'TransferAsset')};
    const module = createWorkloadModule();
    await module.initializeWorkloadModule(0, 1, 0, {users: 2, assetsPerWorker: 2,
        namespace: 'failure', evidenceDir: evidence, contractId: 'basic'}, adapter);
    await module.submitTransaction();
    await assert.rejects(module.submitTransaction(), /Earlier transfer failed/);
    await assert.rejects(module.cleanupWorkloadModule(), /Incomplete round/);
});

test('auction preserves transient bytes, commit dependencies and winner check', async () => {
    const identities = Object.fromEntries([1, 2, 3].map(n => [`User${n}`, {mspId: 'Org1MSP', clientId: `x509-user${n}`} ]));
    const records = [];
    const calls = [];
    const privateBids = new Map();
    const adapter = {sendRequests: async r => {
        calls.push(r);
        let result = '';
        if (r.contractFunction === 'CreateBid') {
            assert.deepEqual(r.targetOrganizations, ['Org1MSP']);
            result = `bid-${r.invokerIdentity}`;
            privateBids.set(result, r.transientMap.bid);
        }
        if (r.contractFunction === 'RevealBid') assert.equal(r.transientMap.bid, privateBids.get(r.contractArguments[1]));
        if (r.contractFunction === 'QueryAuction') result = JSON.stringify({status: 'ended', price: 20, winner: 'x509-user3'});
        return status(`tx-${calls.length}`, result);
    }};
    await runAuction(adapter, {id: 'auction', application: 'auction', seller: 'User1',
        bids: [{user: 'User2', price: 10}, {user: 'User3', price: 20}],
        expected: {price: 20, winner: 'User3'}}, identities, {contractId: 'auction', channel: 'mychannel'}, r => records.push(r));
    assert.deepEqual(calls.map(c => c.contractFunction), ['CreateAuction', 'CreateBid', 'SubmitBid',
        'CreateBid', 'SubmitBid', 'CloseAuction', 'RevealBid', 'RevealBid', 'EndAuction', 'QueryAuction']);
    assert.equal(records.at(-1).write_transactions, 9);
    const count = calls.length;
    await assert.rejects(runAuction({sendRequests: async () => status('failed', '', false)},
        {id: 'failed', application: 'auction', seller: 'User1'}, identities, {contractId: 'auction'}, () => {}), /stop and reconcile/);
    assert.equal(calls.length, count);
});

test('payment-exchange workload executes direct Pay and verifies balances, receipts, and supply', async () => {
    const evidence = fs.mkdtempSync(path.join(os.tmpdir(), 'fabric-pay-'));
    const adapter = makePaymentExchangeAdapter(4, 500n);
    const modules = [];
    for (let w = 0; w < 2; w++) {
        const mod = createPaymentExchangeModule();
        await mod.initializeWorkloadModule(w, 2, 0, {
            mode: 'payment', users: 4, workflowsPerWorker: 2, paymentAmount: 25,
            namespace: 'payfix', evidenceDir: evidence, contractId: 'paymentexchange', channel: 'mychannel', mspId: 'Org1MSP',
        }, adapter);
        modules.push(mod);
    }
    await Promise.all(modules.map(async m => { await m.submitTransaction(); await m.submitTransaction(); }));
    for (const m of modules) await m.cleanupWorkloadModule();

    const payCalls = adapter.calls.filter(c => c.contractFunction === 'Pay');
    assert.equal(payCalls.length, 4);
    assert.equal(new Set(payCalls.map(c => c.invokerIdentity)).size, 2);
    const summary = JSON.parse(fs.readFileSync(path.join(evidence, 'worker-0.jsonl'), 'utf8').trim().split('\n').at(-1));
    assert.equal(summary.complete, true);
    assert.equal(summary.supplyConserved, true);
    assert.equal(summary.valid, 2);
});

test('payment-exchange workload executes PayWord channel open, claim, and cooperative close', async () => {
    const evidence = fs.mkdtempSync(path.join(os.tmpdir(), 'fabric-chan-'));
    const adapter = makePaymentExchangeAdapter(2, 500n);
    const mod = createPaymentExchangeModule();
    await mod.initializeWorkloadModule(0, 1, 0, {
        mode: 'payment-channel', users: 2, workflowsPerWorker: 2,
        channelDeposit: 50, channelClaimUnits: 20, channelFinalUnits: 35,
        namespace: 'chanfix', evidenceDir: evidence,
    }, adapter);
    await mod.submitTransaction();
    await mod.submitTransaction();
    await mod.cleanupWorkloadModule();

    const fns = adapter.calls.map(c => c.contractFunction);
    assert.equal(fns.filter(f => f === 'OpenChannel').length, 2);
    assert.equal(fns.filter(f => f === 'ClaimChannel').length, 2);
    assert.equal(fns.filter(f => f === 'CooperativeClose').length, 2);
    const lines = fs.readFileSync(path.join(evidence, 'worker-0.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
    const exchangeEvents = lines.filter(r => r.kind === 'exchange');
    assert.equal(exchangeEvents.length, 2);
    assert.ok(exchangeEvents.every(e => e.end_to_end_latency_ms >= 0 && e.write_transactions === 3));
    assert.equal(lines.at(-1).complete, true);
    assert.equal(lines.at(-1).supplyConserved, true);
});

test('payment-exchange workload executes fair-exchange offer-accept, offer-cancel, and HTLC claim/refund', async () => {
    const evidence = fs.mkdtempSync(path.join(os.tmpdir(), 'fabric-fe-'));
    const adapter = makePaymentExchangeAdapter(2, 500n);
    const mod = createPaymentExchangeModule();
    await mod.initializeWorkloadModule(0, 1, 0, {
        mode: 'fair-exchange', fairExchangeVariant: 'mixed', users: 2, workflowsPerWorker: 4, paymentAmount: 15,
        namespace: 'fefix', evidenceDir: evidence,
        onBeforeRefund: async (_swapId, timeoutSeconds) => adapter.advanceTime(timeoutSeconds + 1),
    }, adapter);
    for (let i = 0; i < 4; i++) await mod.submitTransaction();
    await mod.cleanupWorkloadModule();

    const lines = fs.readFileSync(path.join(evidence, 'worker-0.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
    const protocols = lines.filter(r => r.kind === 'exchange').map(r => r.protocol);
    assert.deepEqual(protocols, ['offer-accept', 'offer-cancel', 'htlc-claim', 'htlc-refund']);
    assert.equal(lines.at(-1).complete, true);
    assert.equal(lines.at(-1).supplyConserved, true);
});

test('payment-exchange workload stops on failure and rejects supply conservation violation', async () => {
    const evidence = fs.mkdtempSync(path.join(os.tmpdir(), 'fabric-pe-fail-'));
    const baseAdapter = makePaymentExchangeAdapter(2, 500n);
    const failingAdapter = {
        sendRequests: async r => {
            if (r.contractFunction === 'Pay') return status('tx-fail', '', false);
            return baseAdapter.sendRequests(r);
        },
    };
    const mod = createPaymentExchangeModule();
    await mod.initializeWorkloadModule(0, 1, 0, {
        mode: 'payment', users: 2, workflowsPerWorker: 2, namespace: 'pefail', evidenceDir: evidence,
    }, failingAdapter);
    await assert.rejects(mod.submitTransaction(), /Pay failed/);
    await assert.rejects(mod.submitTransaction(), /Earlier exchange workflow failed/);
    await assert.rejects(mod.cleanupWorkloadModule(), /Incomplete exchange round/);

    const evidence2 = fs.mkdtempSync(path.join(os.tmpdir(), 'fabric-pe-supply-'));
    const adapter2 = makePaymentExchangeAdapter(2, 500n);
    const mod2 = createPaymentExchangeModule();
    await mod2.initializeWorkloadModule(0, 1, 0, {
        mode: 'payment', users: 2, workflowsPerWorker: 1, namespace: 'pesupply', evidenceDir: evidence2,
    }, adapter2);
    await mod2.submitTransaction();
    adapter2.corruptSupply(999);
    await assert.rejects(mod2.cleanupWorkloadModule(), /Incomplete exchange round/);
});
