'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {createWorkloadModule} = require('./asset-transfer');
const {runAuction} = require('./auction-lifecycle');

function status(id, result = '', success = true) {
    return {GetID: () => id, GetResult: () => Buffer.from(result), GetStatus: () => success ? 'success' : 'failed'};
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
