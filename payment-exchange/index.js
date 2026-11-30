'use strict';

const { createHash, createPublicKey, verify, X509Certificate } = require('node:crypto');
const { Contract } = require('fabric-contract-api');

const MAX_HASH_CHAIN_STEPS = 100000n;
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

function nonNegativeAmount(value) {
    if (value === '0') return 0n;
    return amount(value);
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

function receiptKey(payer, reference) {
    if (!/^[a-zA-Z0-9_-]{1,64}$/.test(reference)) throw new Error('Invalid payment reference');
    return 'payment:' + payer + ':' + reference;
}

function parseChannelAnchor(ctx, anchor) {
    if (typeof anchor !== 'string') throw new Error('Invalid channel anchor');
    if (anchor === '') {
        let payerPubKey = '';
        if (typeof ctx.clientIdentity.getIDBytes === 'function') {
            try {
                payerPubKey = new X509Certificate(ctx.clientIdentity.getIDBytes())
                    .publicKey.export({ type: 'spki', format: 'pem' });
            } catch {
                payerPubKey = '';
            }
        }
        return { hashAnchor: '', payerPubKey };
    }
    if (/^[0-9a-fA-F]{64}$/.test(anchor)) {
        return { hashAnchor: anchor.toLowerCase(), payerPubKey: '' };
    }
    if (anchor.includes('BEGIN PUBLIC KEY')) {
        const key = createPublicKey(anchor);
        return {
            hashAnchor: '',
            payerPubKey: key.export({ type: 'spki', format: 'pem' })
        };
    }
    throw new Error('Invalid channel anchor: expected empty string, 64-hex SHA-256 hash, or SPKI PEM public key');
}

function verifyHashChain(currentAnchor, delta, preimage) {
    if (delta <= 0n) throw new Error('Claimed units must exceed current claimed amount');
    if (delta > MAX_HASH_CHAIN_STEPS) throw new Error('Hash-chain step delta exceeds limit');
    if (typeof preimage !== 'string' || !preimage || Buffer.byteLength(preimage, 'utf8') > 4096) {
        throw new Error('Invalid hash-chain preimage');
    }
    let cur = preimage;
    for (let i = 0n; i < delta; i++) {
        cur = sha256Hex(cur);
    }
    if (cur !== currentAnchor) throw new Error('Invalid hash-chain preimage');
}

function decodeSignature(sigString) {
    if (typeof sigString !== 'string' || !sigString) return null;
    if (sigString.startsWith('hex:')) return Buffer.from(sigString.slice(4), 'hex');
    if (sigString.startsWith('base64:')) return Buffer.from(sigString.slice(7), 'base64');
    if (/^[0-9a-fA-F]{128,}$/.test(sigString) && sigString.length % 2 === 0) {
        return Buffer.from(sigString, 'hex');
    }
    return Buffer.from(sigString, 'base64');
}

function verifySignature(pubKeyPem, message, sigString) {
    if (!pubKeyPem) return false;
    const sigBuf = decodeSignature(sigString);
    if (!sigBuf || !sigBuf.length) return false;
    try {
        const key = createPublicKey(pubKeyPem);
        const algo = (key.asymmetricKeyType === 'ed25519' || key.asymmetricKeyType === 'ed448') ? null : 'sha256';
        return verify(algo, Buffer.from(message, 'utf8'), key, sigBuf);
    } catch {
        return false;
    }
}

function verifySignedVoucher(channel, unitsStr, nonceStr, sigString, allowClosePrefix) {
    const voucherMsg = `PaymentExchange:ChannelVoucher:${channel.id}:${unitsStr}:${nonceStr}`;
    if (verifySignature(channel.payerPubKey, voucherMsg, sigString)) return true;
    if (allowClosePrefix) {
        const closeMsg = `PaymentExchange:ChannelClose:${channel.id}:${unitsStr}:${nonceStr}`;
        if (verifySignature(channel.payerPubKey, closeMsg, sigString)) return true;
    }
    return false;
}

class PaymentExchange extends Contract {
    async AccountID(ctx) {
        return account(ctx);
    }

    async Register(ctx) {
        const id = account(ctx);
        if (await read(ctx, 'wallet:' + id) === null) await write(ctx, 'wallet:' + id, '0');
        return id;
    }

    async InitializeSupply(ctx, initialUnits) {
        const identity = ctx.clientIdentity;
        if (identity.getMSPID() !== 'Org1MSP' ||
            !(identity.assertAttributeValue('hf.Type', 'admin') ||
              [new X509Certificate(identity.getIDBytes()).toLegacyObject().subject.OU].flat().includes('admin'))) {
            throw new Error('Supply initialization requires an Org1 admin');
        }
        const supply = amount(initialUnits).toString();
        if (await read(ctx, 'supply') !== null) throw new Error('Supply already initialized');
        const id = account(ctx);
        await required(ctx, 'wallet:' + id);
        await write(ctx, 'supply', supply);
        await write(ctx, 'wallet:' + id, supply);
    }

    async TotalSupply(ctx) { return required(ctx, 'supply'); }
    async Balance(ctx, id) { return required(ctx, 'wallet:' + id); }
    async Receipt(ctx, payer, reference) { return required(ctx, receiptKey(payer, reference)); }
    async Asset(ctx, id) { return required(ctx, 'asset:' + id); }
    async Offer(ctx, id) { return required(ctx, 'offer:' + id); }
    async Channel(ctx, id) { return required(ctx, 'channel:' + id); }
    async Swap(ctx, id) { return required(ctx, 'swap:' + id); }

    async Pay(ctx, payee, units, reference) {
        const payer = account(ctx);
        const key = receiptKey(payer, reference);
        if (await read(ctx, key) !== null) throw new Error('Payment reference already used');
        await move(ctx, payer, payee, amount(units));
        const receipt = { payer, payee, units, reference, tx: ctx.stub.getTxID() };
        await write(ctx, key, receipt);
        return receipt;
    }

    async CreateAsset(ctx, description) {
        if (!description.trim() || Buffer.byteLength(description) > 1024) throw new Error('Invalid description');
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

    async OpenChannel(ctx, payee, deposit, timeoutSeconds, hashAnchor) {
        const payer = account(ctx);
        if (payer === payee) throw new Error('Choose a different payee');
        await required(ctx, 'wallet:' + payee);
        const depositUnits = amount(deposit);
        const timeout = positiveSeconds(timeoutSeconds);
        const { hashAnchor: normalizedHash, payerPubKey } = parseChannelAnchor(ctx, hashAnchor);
        const now = txTimeSeconds(ctx);
        await debit(ctx, payer, depositUnits);
        const id = ctx.stub.getTxID();
        const channel = {
            id,
            payer,
            payee,
            deposit: depositUnits.toString(),
            claimed: '0',
            nonce: '0',
            status: 'open',
            hashAnchor: normalizedHash,
            initialAnchor: normalizedHash,
            payerPubKey,
            openedAt: now,
            expiresAt: now + timeout,
            timeoutSeconds: timeout,
            dispute: null,
            settledAt: null
        };
        await write(ctx, 'channel:' + id, channel);
        return id;
    }

    async TopUpChannel(ctx, channelID, extraUnits) {
        const channel = await required(ctx, 'channel:' + channelID);
        if (channel.status !== 'open') throw new Error('Only an open channel can be topped up');
        if (account(ctx) !== channel.payer) throw new Error('Only the payer can top up the channel');
        if (txTimeSeconds(ctx) >= channel.expiresAt) throw new Error('Channel expired');
        const extra = amount(extraUnits);
        await debit(ctx, channel.payer, extra);
        channel.deposit = (BigInt(channel.deposit) + extra).toString();
        await write(ctx, 'channel:' + channelID, channel);
        return channel;
    }

    async ClaimChannel(ctx, channelID, units, proof) {
        const channel = await required(ctx, 'channel:' + channelID);
        if (channel.status !== 'open' && channel.status !== 'disputed') {
            throw new Error('Channel already finalized');
        }
        if (account(ctx) !== channel.payee) throw new Error('Only the channel payee can claim');
        const now = txTimeSeconds(ctx);
        if (channel.status === 'open' && now >= channel.expiresAt) throw new Error('Channel expired');
        if (channel.status === 'disputed' && now >= channel.dispute.settleAfter) {
            throw new Error('Dispute challenge window elapsed');
        }
        const newUnits = amount(units);
        const prevClaimed = BigInt(channel.claimed);
        const deposit = BigInt(channel.deposit);
        if (newUnits <= prevClaimed) throw new Error('Claimed units must exceed current claimed amount');
        if (newUnits > deposit) throw new Error('Claim exceeds channel deposit');
        const delta = newUnits - prevClaimed;

        if (channel.hashAnchor !== '') {
            verifyHashChain(channel.hashAnchor, delta, proof);
            channel.hashAnchor = proof;
            channel.nonce = (BigInt(channel.nonce) + 1n).toString();
        } else if (channel.payerPubKey !== '') {
            if (typeof proof === 'string' && proof.trim().startsWith('{')) {
                let parsed;
                try {
                    parsed = JSON.parse(proof);
                } catch {
                    throw new Error('Invalid signed voucher JSON');
                }
                const voucherNonce = nonNegativeAmount(String(parsed.nonce));
                if (voucherNonce <= BigInt(channel.nonce)) throw new Error('Stale channel nonce');
                if (!verifySignedVoucher(channel, units, String(parsed.nonce), parsed.sig, false)) {
                    throw new Error('Invalid payer voucher signature');
                }
                channel.nonce = voucherNonce.toString();
            } else {
                const msg = `PaymentExchange:ChannelVoucher:${channel.id}:${units}`;
                if (!verifySignature(channel.payerPubKey, msg, proof)) {
                    throw new Error('Invalid payer voucher signature');
                }
                channel.nonce = (BigInt(channel.nonce) + 1n).toString();
            }
        } else {
            throw new Error('Channel has no hash anchor or payer public key for unilateral claim');
        }

        await credit(ctx, channel.payee, delta);
        channel.claimed = newUnits.toString();
        if (channel.dispute && BigInt(channel.dispute.units) < newUnits) {
            channel.dispute.units = newUnits.toString();
        }
        if (newUnits === deposit) {
            channel.status = 'closed';
            channel.settledAt = now;
        }
        await write(ctx, 'channel:' + channelID, channel);
        return channel;
    }

    async CooperativeClose(ctx, channelID, finalAmount, nonce, proof) {
        const channel = await required(ctx, 'channel:' + channelID);
        if (channel.status !== 'open' && channel.status !== 'disputed') {
            throw new Error('Channel already finalized');
        }
        const caller = account(ctx);
        const finalUnits = nonNegativeAmount(finalAmount);
        const nextNonce = nonNegativeAmount(nonce);
        const claimed = BigInt(channel.claimed);
        const deposit = BigInt(channel.deposit);

        if (nextNonce <= BigInt(channel.nonce)) throw new Error('Stale channel nonce');
        if (channel.dispute && nextNonce <= BigInt(channel.dispute.nonce)) throw new Error('Stale channel nonce');
        if (finalUnits < claimed) throw new Error('Final amount cannot be below already claimed amount');
        if (finalUnits > deposit) throw new Error('Final amount exceeds channel deposit');

        if (caller === channel.payee) {
            if (finalUnits === claimed && proof === '') {
                // Payee voluntarily releases remaining unclaimed escrow back to payer.
            } else if (channel.hashAnchor !== '') {
                verifyHashChain(channel.hashAnchor, finalUnits - claimed, proof);
                channel.hashAnchor = proof;
            } else if (channel.payerPubKey !== '') {
                if (!verifySignedVoucher(channel, finalAmount, nonce, proof, true)) {
                    throw new Error('Invalid payer voucher signature');
                }
            } else {
                throw new Error('CooperativeClose requires payer signature, hash-chain preimage, or zero unclaimed payout');
            }
        } else if (caller === channel.payer) {
            if (finalUnits !== deposit) {
                throw new Error('Payer cooperative close without payee consent must settle full deposit; use StartDispute otherwise');
            }
        } else {
            throw new Error('Only channel participants can close the channel');
        }

        const toPayee = finalUnits - claimed;
        const toPayer = deposit - finalUnits;
        await credit(ctx, channel.payee, toPayee);
        await credit(ctx, channel.payer, toPayer);
        channel.claimed = finalUnits.toString();
        channel.nonce = nextNonce.toString();
        channel.status = 'closed';
        channel.settledAt = txTimeSeconds(ctx);
        await write(ctx, 'channel:' + channelID, channel);
        return channel;
    }

    async StartDispute(ctx, channelID, units, nonce) {
        const channel = await required(ctx, 'channel:' + channelID);
        if (channel.status !== 'open' && channel.status !== 'disputed') {
            throw new Error('Channel already finalized');
        }
        const caller = account(ctx);
        if (caller !== channel.payer && caller !== channel.payee) {
            throw new Error('Only channel participants can start a dispute');
        }
        const proposedUnits = nonNegativeAmount(units);
        const proposedNonce = nonNegativeAmount(nonce);
        const claimed = BigInt(channel.claimed);
        const deposit = BigInt(channel.deposit);

        if (proposedUnits < claimed) throw new Error('Dispute units cannot be below already claimed amount');
        if (proposedUnits > deposit) throw new Error('Dispute units exceed channel deposit');
        if (proposedNonce <= BigInt(channel.nonce)) throw new Error('Stale channel nonce');
        if (channel.status === 'disputed') {
            if (proposedNonce <= BigInt(channel.dispute.nonce)) throw new Error('Stale dispute nonce');
            if (proposedUnits < BigInt(channel.dispute.units)) throw new Error('Dispute units cannot decrease');
        }
        if (caller === channel.payee && proposedUnits > claimed) {
            throw new Error('Payee cannot increase payout in StartDispute without proof; use ClaimChannel');
        }

        const now = txTimeSeconds(ctx);
        channel.status = 'disputed';
        channel.dispute = {
            initiator: caller,
            units: proposedUnits.toString(),
            nonce: proposedNonce.toString(),
            startedAt: now,
            settleAfter: now + channel.timeoutSeconds
        };
        await write(ctx, 'channel:' + channelID, channel);
        return channel;
    }

    async SettleDispute(ctx, channelID) {
        const channel = await required(ctx, 'channel:' + channelID);
        if (channel.status !== 'disputed' || !channel.dispute) {
            throw new Error('Channel is not in dispute');
        }
        const caller = account(ctx);
        if (caller !== channel.payer && caller !== channel.payee) {
            throw new Error('Only channel participants can settle a dispute');
        }
        const now = txTimeSeconds(ctx);
        if (now < channel.dispute.settleAfter) {
            throw new Error('Dispute challenge window has not elapsed');
        }
        const finalUnits = BigInt(channel.dispute.units);
        const claimed = BigInt(channel.claimed);
        const deposit = BigInt(channel.deposit);
        const toPayee = finalUnits - claimed;
        const toPayer = deposit - finalUnits;
        await credit(ctx, channel.payee, toPayee);
        await credit(ctx, channel.payer, toPayer);
        channel.claimed = finalUnits.toString();
        channel.nonce = channel.dispute.nonce;
        channel.status = 'closed';
        channel.settledAt = now;
        await write(ctx, 'channel:' + channelID, channel);
        return channel;
    }

    async RefundExpiredChannel(ctx, channelID) {
        const channel = await required(ctx, 'channel:' + channelID);
        if (channel.status !== 'open') throw new Error('Only an open channel can be refunded on expiry');
        if (account(ctx) !== channel.payer) throw new Error('Only the payer can refund an expired channel');
        const now = txTimeSeconds(ctx);
        if (now < channel.expiresAt) throw new Error('Channel has not expired yet');
        const refund = BigInt(channel.deposit) - BigInt(channel.claimed);
        await credit(ctx, channel.payer, refund);
        channel.status = 'refunded';
        channel.settledAt = now;
        await write(ctx, 'channel:' + channelID, channel);
        return channel;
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

module.exports.contracts = [PaymentExchange];
