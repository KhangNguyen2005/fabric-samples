'use strict';

// Sequential correctness executor for the pinned Raj auction, not a Caliper rate controller.
// adapter.sendRequests uses Caliper's Fabric request format and waits for valid commit.
// Caller must supply real on-chain identities and append records to an exclusive evidence file.
async function runAuction(adapter, recipe, identities, config, record) {
    if (recipe.application !== 'auction') throw new Error('Auction recipe required');
    const events = [];
    const invoke = async (user, fn, args, transientMap, readOnly = false) => {
        const identity = identities[user];
        if (!identity || !identity.mspId || !identity.clientId) throw new Error(`Missing identity ${user}`);
        const start = process.hrtime.bigint();
        const request = {contractId: config.contractId, channel: config.channel,
            invokerIdentity: user, invokerMspId: identity.mspId,
            contractFunction: fn, contractArguments: args, readOnly};
        if (transientMap) request.transientMap = transientMap;
        if (fn === 'CreateBid') request.targetOrganizations = [identity.mspId];
        const raw = await adapter.sendRequests(request);
        const status = Array.isArray(raw) ? raw[0] : raw;
        const event = {workflow: recipe.id, user, operation: fn, txid: status.GetID(),
            outcome: status.GetStatus(), readOnly,
            latency_ms: Number(process.hrtime.bigint() - start) / 1e6};
        record(event);
        events.push(event);
        if (status.GetStatus() !== 'success') throw new Error(`${fn} failed or unresolved; stop and reconcile without write retry`);
        return Buffer.from(status.GetResult() || '').toString();
    };
    const started = process.hrtime.bigint();
    await invoke(recipe.seller, 'CreateAuction', [recipe.id, 'benchmark-item']);
    const bids = [];
    for (const bid of recipe.bids) {
        const identity = identities[bid.user];
        if (!identity) throw new Error(`Missing identity ${bid.user}`);
        // Preserve these exact bytes for RevealBid: byte changes invalidate its hash.
        const transientMap = {bid: JSON.stringify({objectType: 'bid', price: bid.price,
            org: identity.mspId, bidder: identity.clientId})};
        const bidId = await invoke(bid.user, 'CreateBid', [recipe.id], transientMap);
        await invoke(bid.user, 'SubmitBid', [recipe.id, bidId]);
        bids.push({...bid, bidId, transientMap});
    }
    await invoke(recipe.seller, 'CloseAuction', [recipe.id]);
    for (const bid of bids) await invoke(bid.user, 'RevealBid', [recipe.id, bid.bidId], bid.transientMap);
    await invoke(recipe.seller, 'EndAuction', [recipe.id]);
    const completionMs = Number(process.hrtime.bigint() - started) / 1e6;
    const state = JSON.parse(await invoke(recipe.seller, 'QueryAuction', [recipe.id], undefined, true));
    if (state.status !== 'ended' || state.price !== recipe.expected.price ||
        state.winner !== identities[recipe.expected.winner].clientId) throw new Error('Auction final state mismatch');
    record({workflow: recipe.id, kind: 'verified-auction', completion_ms: completionMs,
        write_transactions: events.filter(e => !e.readOnly).length});
    return state;
}

module.exports = {runAuction};
