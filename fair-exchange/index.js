'use strict';

const { createHash, X509Certificate } = require('node:crypto');
const { Contract } = require('fabric-contract-api');

const MAX_TIMEOUT_SECONDS = 315360000;

function account(ctx) {
    const identity = ctx.clientIdentity;
    return createHash('sha256').update(JSON.stringify([identity.getMSPID(), identity.getID()])).digest('hex');
}

function sha256Hex(value) {
    return createHash('sha256').update(value, 'utf8').digest('hex');
}

function amount(value) {
    if (typeof value !== 'string' || !/^[1-9][0-9]{0,17}$/.test(value)) {
        throw new Error('Amount must be a positive integer of at most 18 digits');
    }
    return BigInt(value);
}

function positiveSeconds(value) {
    if (typeof value !== 'string' || !/^[1-9][0-9]{0,9}$/.test(value)) {
        throw new Error('Timeout must be a positive integer number of seconds');
    }
    const seconds = Number(value);
    if (!Number.isSafeInteger(seconds) || seconds > MAX_TIMEOUT_SECONDS) {
        throw new Error('Timeout exceeds maximum allowed seconds');
    }
    return seconds;
}

function normalizeSha256Hex(value, label = 'hash') {
    if (typeof value !== 'string' || !/^[0-9a-fA-F]{64}$/.test(value)) {
        throw new Error(`Invalid ${label}: expected 64-character SHA-256 hex string`);
    }
    return value.toLowerCase();
}

function txTimeSeconds(ctx) {
    const ts = ctx.stub.getTxTimestamp();
    if (!ts || ts.seconds === undefined || ts.seconds === null) {
        throw new Error('Missing transaction timestamp');
    }
    const sec = ts.seconds;
    if (typeof sec === 'number') return sec;
    if (typeof sec === 'bigint') return Number(sec);
    if (typeof sec === 'string') return Number(sec);
    if (typeof sec.toNumber === 'function') return sec.toNumber();
    if (typeof sec.low === 'number' && typeof sec.high === 'number') {
        return Number((BigInt(sec.high >>> 0) << 32n) | BigInt(sec.low >>> 0));
    }
    throw new Error('Invalid transaction timestamp');
}

function assertOrg1Admin(ctx, errorMessage) {
    const identity = ctx.clientIdentity;
    let hasAdminOU = false;
    if (typeof identity.getIDBytes === 'function') {
        try {
            hasAdminOU = [new X509Certificate(identity.getIDBytes()).toLegacyObject().subject.OU]
                .flat()
                .includes('admin');
        } catch {
            hasAdminOU = false;
        }
    }
    if (identity.getMSPID() !== 'Org1MSP' ||
        !(identity.assertAttributeValue('hf.Type', 'admin') || hasAdminOU)) {
        throw new Error(errorMessage);
    }
}

async function read(ctx, key) {
    const bytes = await ctx.stub.getState(key);
    return bytes.length ? JSON.parse(bytes.toString('utf8')) : null;
}

async function required(ctx, key) {
    const value = await read(ctx, key);
    if (value === null) throw new Error('Missing ledger record ' + key);
    return value;
}

async function write(ctx, key, value) {
    await ctx.stub.putState(key, Buffer.from(JSON.stringify(value)));
}

async function debit(ctx, owner, units) {
    const balance = BigInt(await required(ctx, 'wallet:' + owner));
    if (balance < units) throw new Error('Insufficient balance');
    if (units > 0n) await write(ctx, 'wallet:' + owner, (balance - units).toString());
}

async function credit(ctx, owner, units) {
    const balance = BigInt(await required(ctx, 'wallet:' + owner));
    if (units > 0n) await write(ctx, 'wallet:' + owner, (balance + units).toString());
}

async function move(ctx, payer, payee, units) {
    if (payer === payee) throw new Error('Choose a different recipient');
    const fromBalance = BigInt(await required(ctx, 'wallet:' + payer));
    const toBalance = BigInt(await required(ctx, 'wallet:' + payee));
    if (fromBalance < units) throw new Error('Insufficient balance');
    await write(ctx, 'wallet:' + payer, (fromBalance - units).toString());
    await write(ctx, 'wallet:' + payee, (toBalance + units).toString());
}

async function openOffer(ctx, id) {
    const offer = await required(ctx, 'offer:' + id);
    if (offer.status !== 'open') throw new Error('Offer already closed');
    const asset = await required(ctx, 'asset:' + offer.asset);
    if (asset.lock !== id || asset.owner !== offer.seller) throw new Error('Asset lock mismatch');
    return { offer, asset };
}

class FairExchange extends Contract {
    async AccountID(ctx) {
        return account(ctx);
    }

    async Register(ctx) {
        const id = account(ctx);
        if (await read(ctx, 'wallet:' + id) === null) await write(ctx, 'wallet:' + id, '0');
        return id;
    }

    async InitializeSupply(ctx, initialUnits) {
        assertOrg1Admin(ctx, 'Supply initialization requires an Org1 admin');
        const supply = amount(initialUnits).toString();
        if (await read(ctx, 'supply') !== null) throw new Error('Supply already initialized');
        const id = account(ctx);
        await required(ctx, 'wallet:' + id);
        await write(ctx, 'supply', supply);
        await write(ctx, 'wallet:' + id, supply);
    }

    async Fund(ctx, payee, units) {
        assertOrg1Admin(ctx, 'Funding requires an Org1 admin');
        const admin = account(ctx);
        const fundedUnits = amount(units);
        await move(ctx, admin, payee, fundedUnits);
        return { admin, payee, units: fundedUnits.toString() };
    }

    async TotalSupply(ctx) { return required(ctx, 'supply'); }
    async Balance(ctx, id) { return required(ctx, 'wallet:' + id); }
    async Asset(ctx, id) { return required(ctx, 'asset:' + id); }
    async Offer(ctx, id) { return required(ctx, 'offer:' + id); }
    async Swap(ctx, id) { return required(ctx, 'swap:' + id); }

    async CreateAsset(ctx, description) {
        if (typeof description !== 'string' || !description.trim() || Buffer.byteLength(description) > 1024) {
            throw new Error('Invalid description');
        }
        const owner = account(ctx);
        await required(ctx, 'wallet:' + owner);
        const id = ctx.stub.getTxID();
        await write(ctx, 'asset:' + id, { id, description, owner, lock: '' });
        return id;
    }

    async OpenOffer(ctx, assetID, buyer, price) {
        amount(price);
        const seller = account(ctx);
        if (buyer === seller) throw new Error('Choose a different buyer');
        await required(ctx, 'wallet:' + buyer);
        const asset = await this.Asset(ctx, assetID);
        if (asset.owner !== seller || asset.lock) throw new Error('An unlocked asset owned by the seller is required');
        const id = ctx.stub.getTxID();
        asset.lock = id;
        await write(ctx, 'asset:' + assetID, asset);
        await write(ctx, 'offer:' + id, { id, asset: assetID, seller, buyer, price, status: 'open' });
        return id;
    }

    async AcceptOffer(ctx, id) {
        const { offer, asset } = await openOffer(ctx, id);
        if (account(ctx) !== offer.buyer) throw new Error('Only the designated buyer can accept');
        await move(ctx, offer.buyer, offer.seller, amount(offer.price));
        asset.owner = offer.buyer;
        asset.lock = '';
        offer.status = 'settled';
        await write(ctx, 'asset:' + asset.id, asset);
        await write(ctx, 'offer:' + id, offer);
    }

    async CancelOffer(ctx, id) {
        const { offer, asset } = await openOffer(ctx, id);
        if (account(ctx) !== offer.seller) throw new Error('Only the seller can cancel');
        asset.lock = '';
        offer.status = 'cancelled';
        await write(ctx, 'asset:' + asset.id, asset);
        await write(ctx, 'offer:' + id, offer);
    }

    async LockSwap(ctx, target, counterparty, hashlockSHA256, timeoutSeconds) {
        const sender = account(ctx);
        if (sender === counterparty) throw new Error('Choose a different counterparty');
        await required(ctx, 'wallet:' + sender);
        await required(ctx, 'wallet:' + counterparty);
        const hashlock = normalizeSha256Hex(hashlockSHA256, 'hashlock');
        const timeout = positiveSeconds(timeoutSeconds);
        const now = txTimeSeconds(ctx);
        const expiresAt = now + timeout;
        const id = ctx.stub.getTxID();

        if (typeof target !== 'string' || !target) throw new Error('Invalid swap target');
        const isExplicitAsset = target.startsWith('asset:');
        const isExplicitUnits = target.startsWith('units:');
        let swap;

        if (!isExplicitAsset && (isExplicitUnits || /^[1-9][0-9]{0,17}$/.test(target))) {
            const units = amount(isExplicitUnits ? target.slice(6) : target);
            await debit(ctx, sender, units);
            swap = {
                id,
                kind: 'token',
                asset: '',
                amount: units.toString(),
                sender,
                counterparty,
                hashlock,
                preimage: '',
                status: 'locked',
                createdAt: now,
                expiresAt,
                settledAt: null
            };
        } else {
            const assetID = isExplicitAsset ? target.slice(6) : target;
            const asset = await this.Asset(ctx, assetID);
            if (asset.owner !== sender || asset.lock) {
                throw new Error('An unlocked asset owned by the sender is required');
            }
            asset.lock = id;
            await write(ctx, 'asset:' + assetID, asset);
            swap = {
                id,
                kind: 'asset',
                asset: assetID,
                amount: '',
                sender,
                counterparty,
                hashlock,
                preimage: '',
                status: 'locked',
                createdAt: now,
                expiresAt,
                settledAt: null
            };
        }

        await write(ctx, 'swap:' + id, swap);
        return id;
    }

    async ClaimSwap(ctx, swapID, preimage) {
        const swap = await required(ctx, 'swap:' + swapID);
        if (swap.status !== 'locked') throw new Error('Swap already closed');
        if (account(ctx) !== swap.counterparty) throw new Error('Only the designated counterparty can claim');
        const now = txTimeSeconds(ctx);
        if (now >= swap.expiresAt) throw new Error('Swap expired');
        if (typeof preimage !== 'string' || !preimage || Buffer.byteLength(preimage, 'utf8') > 4096) {
            throw new Error('Invalid preimage');
        }
        if (sha256Hex(preimage) !== swap.hashlock) throw new Error('Invalid preimage');

        if (swap.kind === 'token') {
            await credit(ctx, swap.counterparty, BigInt(swap.amount));
        } else {
            const asset = await required(ctx, 'asset:' + swap.asset);
            if (asset.lock !== swapID || asset.owner !== swap.sender) throw new Error('Asset lock mismatch');
            asset.owner = swap.counterparty;
            asset.lock = '';
            await write(ctx, 'asset:' + asset.id, asset);
        }

        swap.status = 'claimed';
        swap.preimage = preimage;
        swap.settledAt = now;
        await write(ctx, 'swap:' + swapID, swap);
        return swap;
    }

    async RefundSwap(ctx, swapID) {
        const swap = await required(ctx, 'swap:' + swapID);
        if (swap.status !== 'locked') throw new Error('Swap already closed');
        if (account(ctx) !== swap.sender) throw new Error('Only the swap sender can refund');
        const now = txTimeSeconds(ctx);
        if (now < swap.expiresAt) throw new Error('Swap has not expired yet');

        if (swap.kind === 'token') {
            await credit(ctx, swap.sender, BigInt(swap.amount));
        } else {
            const asset = await required(ctx, 'asset:' + swap.asset);
            if (asset.lock !== swapID || asset.owner !== swap.sender) throw new Error('Asset lock mismatch');
            asset.lock = '';
            await write(ctx, 'asset:' + asset.id, asset);
        }

        swap.status = 'refunded';
        swap.settledAt = now;
        await write(ctx, 'swap:' + swapID, swap);
        return swap;
    }
}

module.exports.contracts = [FairExchange];
