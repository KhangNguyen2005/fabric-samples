'use strict';

// Implements Caliper 0.7.1's workload interface without requiring its package at import time.
const fs = require('node:fs');
const path = require('node:path');
const {performance} = require('node:perf_hooks');

class AssetTransfer {
    async initializeWorkloadModule(workerIndex, totalWorkers, roundIndex, args, adapter) {
        if (!Number.isInteger(args.users) || args.users < 2 || args.users % totalWorkers ||
            !Number.isInteger(args.assetsPerWorker) || args.assetsPerWorker < args.users / totalWorkers ||
            !/^[a-zA-Z0-9-]{1,80}$/.test(args.namespace) || !args.evidenceDir) {
            throw new Error('Invalid identities, namespace, asset count or evidence directory');
        }
        this.args = args;
        this.adapter = adapter;
        this.next = 0;
        this.pending = new Set();
        this.assets = [];
        this.failed = false;
        fs.mkdirSync(args.evidenceDir, {recursive: true});
        // Exclusive evidence reservation prevents namespace reuse and accidental overwrite.
        this.fd = fs.openSync(path.join(args.evidenceDir, `worker-${workerIndex}.jsonl`), 'wx');
        this.log({kind: 'manifest', workerIndex, totalWorkers, roundIndex, args});
        for (let i = 0; i < args.assetsPerWorker; i++) {
            const user = workerIndex + 1 + (i % (args.users / totalWorkers)) * totalWorkers;
            const item = {id: `${args.namespace}-w${workerIndex}-a${String(i).padStart(8, '0')}`,
                signer: `User${user}`, owner: `User${user}`, recipient: `User${user % args.users + 1}`};
            this.assets.push(item);
            const status = await this.request(item, 'CreateAsset', [item.id, 'blue', '1', item.owner, '100']);
            if (status.GetStatus() !== 'success') throw new Error(`Setup failed: ${item.id}`);
        }
    }

    log(row) { fs.writeSync(this.fd, JSON.stringify(row) + '\n'); }

    async request(item, fn, contractArguments, readOnly = false) {
        const value = await this.adapter.sendRequests({contractId: this.args.contractId,
            channel: this.args.channel, invokerMspId: this.args.mspId,
            invokerIdentity: item.signer, contractFunction: fn, contractArguments, readOnly});
        const status = Array.isArray(value) ? value[0] : value;
        if (!status || typeof status.GetStatus !== 'function') throw new Error('Missing Caliper TxStatus');
        return status;
    }

    async submitTransaction() {
        if (this.failed) throw new Error('Earlier transfer failed; reconcile its outcome before resuming');
        const item = this.assets[this.next++];
        if (!item) throw new Error('Asset pool exhausted; round count does not match workload');
        const started = performance.now();
        const wall = new Date().toISOString();
        const task = (async () => {
            try {
                const status = await this.request(item, 'TransferAsset', [item.id, item.recipient]);
                item.success = status.GetStatus() === 'success';
                if (!item.success) this.failed = true;
                this.log({kind: 'transfer', asset: item.id, signer: item.signer, started: wall,
                    finished: new Date().toISOString(), latency_ms: performance.now() - started,
                    txid: status.GetID(), outcome: item.success ? 'valid-observed' : 'failed-or-unresolved'});
                return status;
            } catch (error) {
                this.failed = true;
                this.log({kind: 'transfer', asset: item.id, signer: item.signer, started: wall,
                    latency_ms: performance.now() - started, outcome: 'unresolved', error: error.message});
                throw error;
            }
        })();
        this.pending.add(task);
        try { return await task; } finally { this.pending.delete(task); }
    }

    async cleanupWorkloadModule() {
        await Promise.allSettled([...this.pending]);
        let mismatches = 0;
        let queryFailures = 0;
        try {
            for (const item of this.assets) {
                try {
                    const status = await this.request(item, 'ReadAsset', [item.id], true);
                    if (status.GetStatus() !== 'success') throw new Error('ReadAsset failed');
                    const state = JSON.parse(Buffer.from(status.GetResult()).toString());
                    const expected = item.success ? item.recipient : item.owner;
                    const matches = state.ID === item.id && state.Owner === expected &&
                        state.Color === 'blue' && state.Size === 1 && state.AppraisedValue === 100;
                    if (!matches) mismatches++;
                    this.log({kind: 'state', asset: item.id, expected_owner: expected, matches, state});
                } catch (error) {
                    queryFailures++;
                    this.log({kind: 'state-query-error', asset: item.id, error: error.message});
                }
            }
            this.log({kind: 'summary', scheduled: this.args.assetsPerWorker, attempted: this.next,
                valid: this.assets.filter(a => a.success).length, mismatches, queryFailures,
                complete: !this.failed && !mismatches && !queryFailures && this.next === this.assets.length});
        } finally { fs.closeSync(this.fd); }
        if (this.failed || mismatches || queryFailures || this.next !== this.assets.length) {
            throw new Error('Incomplete round: inspect evidence; failed submissions may have committed');
        }
    }
}

module.exports.createWorkloadModule = () => new AssetTransfer();
