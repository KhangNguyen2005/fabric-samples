'use strict';

// Caliper 0.7.1 workload module and workflow verifier for paymentexchange
// (direct payment, PayWord micropayment channel, and DvP / HTLC fair exchange).
const {createHash} = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const {performance} = require('node:perf_hooks');

const MODES = new Set(['payment', 'payment-channel', 'fair-exchange']);
const FAIR_EXCHANGE_VARIANTS = ['offer-accept', 'offer-cancel', 'htlc-claim', 'htlc-refund'];

function sha256Hex(input) {
    return createHash('sha256').update(input, 'utf8').digest('hex');
}

function buildPaywordChain(seedText, steps) {
    if (!Number.isInteger(steps) || steps < 1) {
        throw new Error('PayWord chain steps must be a positive integer');
    }
    const chain = new Array(steps + 1);
    chain[steps] = sha256Hex(seedText).slice(0, 32);
    for (let i = steps - 1; i >= 0; i--) {
        chain[i] = sha256Hex(chain[i + 1]);
    }
    return chain;
}

class PaymentExchangeWorkload {
    async initializeWorkloadModule(workerIndex, totalWorkers, roundIndex, args, adapter) {
        if (!Number.isInteger(workerIndex) || workerIndex < 0 ||
            !Number.isInteger(totalWorkers) || totalWorkers < 1 ||
            !Number.isInteger(args.users) || args.users < 2 || args.users % 2 !== 0 ||
            !Number.isInteger(args.workflowsPerWorker) || args.workflowsPerWorker < 1 ||
            !/^[a-zA-Z0-9-]{1,80}$/.test(args.namespace) || !args.evidenceDir) {
            throw new Error('Invalid worker, user pair count, workflowsPerWorker, namespace, or evidenceDir');
        }
        const mode = args.mode || 'payment';
        if (!MODES.has(mode)) throw new Error(`Unsupported mode: ${mode}`);
        const variant = args.fairExchangeVariant || 'mixed';
        if (variant !== 'mixed' && !FAIR_EXCHANGE_VARIANTS.includes(variant)) {
            throw new Error(`Unsupported fairExchangeVariant: ${variant}`);
        }

        this.args = {
            contractId: 'paymentexchange',
            channel: 'mychannel',
            mspId: 'Org1MSP',
            paymentAmount: 10,
            channelDeposit: 50,
            channelClaimUnits: 20,
            channelFinalUnits: 30,
            channelTimeoutSeconds: 300,
            swapTimeoutSeconds: 300,
            refundSwapTimeoutSeconds: 1,
            ...args,
            mode,
            fairExchangeVariant: variant,
        };
        this.workerIndex = workerIndex;
        this.totalWorkers = totalWorkers;
        this.adapter = adapter;
        this.next = 0;
        this.pending = new Set();
        this.workflows = [];
        this.failed = false;
        this.accountIds = new Map();
        this.initialBalances = new Map();
        this.expectedDeltas = new Map();
        this.initialSupply = null;

        fs.mkdirSync(this.args.evidenceDir, {recursive: true});
        // Exclusive evidence reservation prevents namespace reuse and accidental overwrite.
        this.fd = fs.openSync(path.join(this.args.evidenceDir, `worker-${workerIndex}.jsonl`), 'wx');
        this.log({kind: 'manifest', workerIndex, totalWorkers, roundIndex, args: this.args});

        const totalPairs = this.args.users / 2;
        const ownedPairs = [];
        for (let p = 0; p < totalPairs; p++) {
            if (p % totalWorkers === workerIndex) {
                ownedPairs.push([`User${2 * p + 1}`, `User${2 * p + 2}`]);
            }
        }
        if (ownedPairs.length === 0) {
            // Fallback for totalWorkers > totalPairs: assign deterministic pair with disjoint workflow IDs.
            const p = workerIndex % totalPairs;
            ownedPairs.push([`User${2 * p + 1}`, `User${2 * p + 2}`]);
        }
        this.ownedUsers = [...new Set(ownedPairs.flat())];

        for (const user of this.ownedUsers) {
            const regStatus = await this.request(user, 'Register', []);
            if (regStatus.GetStatus() !== 'success') throw new Error(`Register failed for ${user}`);
            const accountId = Buffer.from(regStatus.GetResult()).toString('utf8');
            if (!accountId) throw new Error(`Missing AccountID for ${user}`);
            this.accountIds.set(user, accountId);

            const balStatus = await this.request(user, 'Balance', [accountId], true);
            if (balStatus.GetStatus() !== 'success') throw new Error(`Initial Balance query failed for ${user}`);
            this.initialBalances.set(user, BigInt(JSON.parse(Buffer.from(balStatus.GetResult()).toString('utf8'))));
            this.expectedDeltas.set(user, 0n);
        }

        const supplyStatus = await this.request(this.ownedUsers[0], 'TotalSupply', [], true);
        if (supplyStatus.GetStatus() !== 'success') throw new Error('Initial TotalSupply query failed');
        this.initialSupply = BigInt(JSON.parse(Buffer.from(supplyStatus.GetResult()).toString('utf8')));

        for (let i = 0; i < this.args.workflowsPerWorker; i++) {
            const [payer, payee] = ownedPairs[i % ownedPairs.length];
            const wfId = `${this.args.namespace}-w${workerIndex}-wf${String(i).padStart(6, '0')}`;
            const wf = {id: wfId, index: i, mode, payer, payee, success: false, steps: []};

            if (mode === 'payment') {
                wf.amount = BigInt(this.args.paymentAmount);
                wf.reference = `pay-${workerIndex}-${i}`.slice(0, 64);
            } else if (mode === 'payment-channel') {
                const deposit = Number(this.args.channelDeposit);
                const claimUnits = Number(this.args.channelClaimUnits);
                const finalUnits = Number(this.args.channelFinalUnits);
                if (!(claimUnits > 0 && finalUnits >= claimUnits && deposit >= finalUnits)) {
                    throw new Error('Channel parameters must satisfy 0 < claimUnits <= finalUnits <= deposit');
                }
                const chain = buildPaywordChain(`${this.args.namespace}-pw-${workerIndex}-${i}`, finalUnits);
                wf.deposit = deposit;
                wf.claimUnits = claimUnits;
                wf.finalUnits = finalUnits;
                wf.timeoutSeconds = Number(this.args.channelTimeoutSeconds);
                wf.hashAnchor = chain[0];
                wf.claimPreimage = chain[claimUnits];
                wf.closeProof = finalUnits === claimUnits ? '' : chain[finalUnits];
            } else {
                const protocol = variant === 'mixed'
                    ? FAIR_EXCHANGE_VARIANTS[i % FAIR_EXCHANGE_VARIANTS.length]
                    : variant;
                wf.protocol = protocol;
                wf.amount = BigInt(this.args.paymentAmount);
                if (protocol === 'offer-accept' || protocol === 'offer-cancel') {
                    const createStatus = await this.request(payer, 'CreateAsset', [`${wfId}-asset`]);
                    if (createStatus.GetStatus() !== 'success') throw new Error(`CreateAsset setup failed: ${wfId}`);
                    wf.assetId = Buffer.from(createStatus.GetResult()).toString('utf8');
                } else {
                    wf.preimage = `preimage-${wfId}`;
                    wf.hashlock = sha256Hex(wf.preimage);
                    wf.timeoutSeconds = protocol === 'htlc-claim'
                        ? Number(this.args.swapTimeoutSeconds)
                        : Number(this.args.refundSwapTimeoutSeconds);
                }
            }
            this.workflows.push(wf);
        }
    }

    log(row) {
        fs.writeSync(this.fd, JSON.stringify(row) + '\n');
    }

    async request(signer, fn, contractArguments, readOnly = false) {
        const value = await this.adapter.sendRequests({
            contractId: this.args.contractId,
            channel: this.args.channel,
            invokerMspId: this.args.mspId,
            invokerIdentity: signer,
            contractFunction: fn,
            contractArguments,
            readOnly,
        });
        const status = Array.isArray(value) ? value[0] : value;
        if (!status || typeof status.GetStatus !== 'function') {
            throw new Error('Missing Caliper TxStatus');
        }
        return status;
    }

    async _invokeStep(wf, signer, fn, args) {
        const started = performance.now();
        const status = await this.request(signer, fn, args, false);
        const latencyMs = performance.now() - started;
        const ok = status.GetStatus() === 'success';
        const step = {fn, signer, txid: status.GetID(), ok, latency_ms: latencyMs};
        wf.steps.push(step);
        if (!ok) {
            throw new Error(`${fn} failed or unresolved for workflow ${wf.id}`);
        }
        return Buffer.from(status.GetResult() || '').toString('utf8');
    }

    _addDelta(user, delta) {
        this.expectedDeltas.set(user, (this.expectedDeltas.get(user) || 0n) + delta);
    }

    async submitTransaction() {
        if (this.failed) throw new Error('Earlier exchange workflow failed; stop and reconcile before resuming');
        const wf = this.workflows[this.next++];
        if (!wf) throw new Error('Workflow pool exhausted; round count does not match workload');

        const started = performance.now();
        const wall = new Date().toISOString();
        const task = (async () => {
            try {
                const payerId = this.accountIds.get(wf.payer);
                const payeeId = this.accountIds.get(wf.payee);
                if (wf.mode === 'payment') {
                    await this._invokeStep(wf, wf.payer, 'Pay', [payeeId, wf.amount.toString(), wf.reference]);
                    this._addDelta(wf.payer, -wf.amount);
                    this._addDelta(wf.payee, wf.amount);
                } else if (wf.mode === 'payment-channel') {
                    wf.channelId = await this._invokeStep(wf, wf.payer, 'OpenChannel', [
                        payeeId, String(wf.deposit), String(wf.timeoutSeconds), wf.hashAnchor,
                    ]);
                    await this._invokeStep(wf, wf.payee, 'ClaimChannel', [
                        wf.channelId, String(wf.claimUnits), wf.claimPreimage,
                    ]);
                    await this._invokeStep(wf, wf.payee, 'CooperativeClose', [
                        wf.channelId, String(wf.finalUnits), '2', wf.closeProof,
                    ]);
                    this._addDelta(wf.payer, -BigInt(wf.finalUnits));
                    this._addDelta(wf.payee, BigInt(wf.finalUnits));
                } else if (wf.protocol === 'offer-accept') {
                    wf.offerId = await this._invokeStep(wf, wf.payer, 'OpenOffer', [
                        wf.assetId, payeeId, wf.amount.toString(),
                    ]);
                    await this._invokeStep(wf, wf.payee, 'AcceptOffer', [wf.offerId]);
                    this._addDelta(wf.payee, -wf.amount);
                    this._addDelta(wf.payer, wf.amount);
                } else if (wf.protocol === 'offer-cancel') {
                    wf.offerId = await this._invokeStep(wf, wf.payer, 'OpenOffer', [
                        wf.assetId, payeeId, wf.amount.toString(),
                    ]);
                    await this._invokeStep(wf, wf.payer, 'CancelOffer', [wf.offerId]);
                } else if (wf.protocol === 'htlc-claim') {
                    wf.swapId = await this._invokeStep(wf, wf.payer, 'LockSwap', [
                        `units:${wf.amount.toString()}`, payeeId, wf.hashlock, String(wf.timeoutSeconds),
                    ]);
                    await this._invokeStep(wf, wf.payee, 'ClaimSwap', [wf.swapId, wf.preimage]);
                    this._addDelta(wf.payer, -wf.amount);
                    this._addDelta(wf.payee, wf.amount);
                } else if (wf.protocol === 'htlc-refund') {
                    wf.swapId = await this._invokeStep(wf, wf.payer, 'LockSwap', [
                        `units:${wf.amount.toString()}`, payeeId, wf.hashlock, String(wf.timeoutSeconds),
                    ]);
                    if (typeof this.args.onBeforeRefund === 'function') {
                        await this.args.onBeforeRefund(wf.swapId, wf.timeoutSeconds);
                    }
                    await this._invokeStep(wf, wf.payer, 'RefundSwap', [wf.swapId]);
                }

                wf.success = true;
                wf.endToEndLatencyMs = performance.now() - started;
                this.log({
                    kind: 'exchange',
                    workflow: wf.id,
                    mode: wf.mode,
                    protocol: wf.protocol || wf.mode,
                    payer: wf.payer,
                    payee: wf.payee,
                    started: wall,
                    finished: new Date().toISOString(),
                    end_to_end_latency_ms: wf.endToEndLatencyMs,
                    write_transactions: wf.steps.length,
                    steps: wf.steps,
                    outcome: 'valid-observed',
                });
                return wf.steps.at(-1);
            } catch (error) {
                this.failed = true;
                this.log({
                    kind: 'exchange',
                    workflow: wf.id,
                    mode: wf.mode,
                    protocol: wf.protocol || wf.mode,
                    payer: wf.payer,
                    payee: wf.payee,
                    started: wall,
                    end_to_end_latency_ms: performance.now() - started,
                    steps: wf.steps,
                    outcome: 'failed-or-unresolved',
                    error: error.message,
                });
                throw error;
            }
        })();

        this.pending.add(task);
        try {
            return await task;
        } finally {
            this.pending.delete(task);
        }
    }

    async cleanupWorkloadModule() {
        await Promise.allSettled([...this.pending]);
        let mismatches = 0;
        let queryFailures = 0;
        let supplyConserved = false;

        try {
            // 1. Verify TotalSupply conservation.
            try {
                const supplyStatus = await this.request(this.ownedUsers[0], 'TotalSupply', [], true);
                if (supplyStatus.GetStatus() !== 'success') throw new Error('TotalSupply query failed');
                const finalSupply = BigInt(JSON.parse(Buffer.from(supplyStatus.GetResult()).toString('utf8')));
                supplyConserved = finalSupply === this.initialSupply;
                if (!supplyConserved) mismatches++;
                this.log({
                    kind: 'supply-check',
                    initial_supply: this.initialSupply.toString(),
                    final_supply: finalSupply.toString(),
                    matches: supplyConserved,
                });
            } catch (error) {
                queryFailures++;
                this.log({kind: 'supply-query-error', error: error.message});
            }

            // 2. Verify all participant balances match initial + expected deltas.
            for (const user of this.ownedUsers) {
                try {
                    const accountId = this.accountIds.get(user);
                    const balStatus = await this.request(user, 'Balance', [accountId], true);
                    if (balStatus.GetStatus() !== 'success') throw new Error('Balance query failed');
                    const actualBalance = BigInt(JSON.parse(Buffer.from(balStatus.GetResult()).toString('utf8')));
                    const expectedBalance = this.initialBalances.get(user) + (this.expectedDeltas.get(user) || 0n);
                    const matches = actualBalance === expectedBalance;
                    if (!matches) mismatches++;
                    this.log({
                        kind: 'balance-check',
                        user,
                        account_id: accountId,
                        expected_balance: expectedBalance.toString(),
                        actual_balance: actualBalance.toString(),
                        matches,
                    });
                } catch (error) {
                    queryFailures++;
                    this.log({kind: 'balance-query-error', user, error: error.message});
                }
            }

            // 3. Verify per-workflow final state (receipt / channel / offer+asset / swap).
            for (const wf of this.workflows) {
                if (!wf.success) continue;
                try {
                    const payerId = this.accountIds.get(wf.payer);
                    const payeeId = this.accountIds.get(wf.payee);
                    let matches = false;
                    let detail = null;

                    if (wf.mode === 'payment') {
                        const res = await this.request(wf.payer, 'Receipt', [payerId, wf.reference], true);
                        if (res.GetStatus() !== 'success') throw new Error('Receipt query failed');
                        detail = JSON.parse(Buffer.from(res.GetResult()).toString('utf8'));
                        matches = detail.payer === payerId && detail.payee === payeeId &&
                            detail.units === wf.amount.toString() && detail.reference === wf.reference;
                    } else if (wf.mode === 'payment-channel') {
                        const res = await this.request(wf.payer, 'Channel', [wf.channelId], true);
                        if (res.GetStatus() !== 'success') throw new Error('Channel query failed');
                        detail = JSON.parse(Buffer.from(res.GetResult()).toString('utf8'));
                        matches = detail.status === 'closed' && detail.claimed === String(wf.finalUnits) &&
                            detail.deposit === String(wf.deposit);
                    } else if (wf.protocol === 'offer-accept' || wf.protocol === 'offer-cancel') {
                        const offerRes = await this.request(wf.payer, 'Offer', [wf.offerId], true);
                        const assetRes = await this.request(wf.payer, 'Asset', [wf.assetId], true);
                        if (offerRes.GetStatus() !== 'success' || assetRes.GetStatus() !== 'success') {
                            throw new Error('Offer/Asset query failed');
                        }
                        const offer = JSON.parse(Buffer.from(offerRes.GetResult()).toString('utf8'));
                        const asset = JSON.parse(Buffer.from(assetRes.GetResult()).toString('utf8'));
                        const expectedStatus = wf.protocol === 'offer-accept' ? 'settled' : 'cancelled';
                        const expectedOwner = wf.protocol === 'offer-accept' ? payeeId : payerId;
                        matches = offer.status === expectedStatus && asset.owner === expectedOwner && asset.lock === '';
                        detail = {offer, asset};
                    } else {
                        const swapRes = await this.request(wf.payer, 'Swap', [wf.swapId], true);
                        if (swapRes.GetStatus() !== 'success') throw new Error('Swap query failed');
                        detail = JSON.parse(Buffer.from(swapRes.GetResult()).toString('utf8'));
                        const expectedStatus = wf.protocol === 'htlc-claim' ? 'claimed' : 'refunded';
                        matches = detail.status === expectedStatus && detail.hashlock === wf.hashlock &&
                            (wf.protocol !== 'htlc-claim' || detail.preimage === wf.preimage);
                    }

                    if (!matches) mismatches++;
                    this.log({kind: 'workflow-state', workflow: wf.id, mode: wf.mode, protocol: wf.protocol || wf.mode, matches, detail});
                } catch (error) {
                    queryFailures++;
                    this.log({kind: 'workflow-query-error', workflow: wf.id, error: error.message});
                }
            }

            const completed = this.workflows.filter(w => w.success);
            const avgLatencyMs = completed.length
                ? completed.reduce((acc, w) => acc + w.endToEndLatencyMs, 0) / completed.length
                : null;
            const complete = !this.failed && supplyConserved && mismatches === 0 &&
                queryFailures === 0 && this.next === this.workflows.length;

            this.log({
                kind: 'summary',
                mode: this.args.mode,
                scheduled: this.args.workflowsPerWorker,
                attempted: this.next,
                valid: completed.length,
                mismatches,
                queryFailures,
                supplyConserved,
                avgEndToEndLatencyMs: avgLatencyMs,
                complete,
            });
        } finally {
            fs.closeSync(this.fd);
        }

        if (this.failed || !supplyConserved || mismatches > 0 || queryFailures > 0 || this.next !== this.workflows.length) {
            throw new Error('Incomplete exchange round: inspect evidence; failed submissions may have committed');
        }
    }
}

module.exports = {
    PaymentExchangeWorkload,
    buildPaywordChain,
    createWorkloadModule: () => new PaymentExchangeWorkload(),
};
