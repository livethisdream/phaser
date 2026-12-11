/**
 * isac.js — phaser_isac.py in the browser (docs/isac-plan.md).
 *
 * One phase symbol per FMCW chirp: a Barker-13 preamble, then a DBPSK
 * payload. Received chirp m carries s[(m + offset) % N]. Python is the source
 * of truth; tests/test_radar_sim_parity.py holds the two together.
 *
 * Complex sequences are { re, im } of Float64Arrays. Kept out of the GitHub
 * Pages build: only engine.js and ../isac-panel.js import it, both behind
 * ISAC_BUILD, so the sim build drops it.
 */

import { fft, fftfreq, window } from './fft.js';

export const BARKER13 = [1, 1, 1, 1, 1, -1, -1, 1, 1, -1, 1, -1, 1];
export const PREAMBLE_LEN = BARKER13.length;
export const MODULATIONS = ['dbpsk'];
const C = 299792458.0;
const CONSTELLATION_POINTS = 128;     // phaser_headless.ISAC_CONSTELLATION_POINTS

function checkMod(mod) {
    if (!MODULATIONS.includes(mod)) {
        throw new Error(`modulation '${mod}' not in ${MODULATIONS.join(', ')}`);
    }
}

/** PRBS-9 (x^9 + x^5 + 1) bits. */
export function prbs9(n, seed = 0x1ff) {
    let state = seed & 0x1ff;
    if (state === 0) throw new Error('PRBS-9 seed must be nonzero');
    const out = new Uint8Array(n);
    for (let i = 0; i < n; i++) {
        const bit = ((state >> 8) ^ (state >> 4)) & 1;
        out[i] = bit;
        state = ((state << 1) | bit) & 0x1ff;
    }
    return out;
}

export function capacity(numChirps, mod = 'dbpsk') {
    checkMod(mod);
    const n = Math.trunc(numChirps) - PREAMBLE_LEN;
    if (n < 1) {
        throw new Error(`${numChirps} chirps leave no room after the ${PREAMBLE_LEN}-chirp preamble`);
    }
    return n;
}

/** The transmitted symbols: preamble, then each bit 1 flips the phase. */
export function burstSymbols(bits, numChirps, mod = 'dbpsk') {
    checkMod(mod);
    const n = capacity(numChirps, mod);
    if (bits.length !== n) throw new Error(`${numChirps} chirps carry ${n} bits, got ${bits.length}`);
    const re = new Float64Array(numChirps), im = new Float64Array(numChirps);
    BARKER13.forEach((v, i) => { re[i] = v; });
    let cur = BARKER13[PREAMBLE_LEN - 1];
    for (let k = 0; k < n; k++) {
        if (bits[k] === 1) cur = -cur;
        re[PREAMBLE_LEN + k] = cur;
    }
    return { re, im };
}

/** Symbol on each received chirp: s[(m + offset) % N]. */
export function rxSymbols(s, offset) {
    const n = s.re.length;
    const re = new Float64Array(n), im = new Float64Array(n);
    for (let m = 0; m < n; m++) {
        const j = (((m + offset) % n) + n) % n;
        re[m] = s.re[j]; im[m] = s.im[j];
    }
    return { re, im };
}

// d[m] = slow[m+1] * conj(slow[m]), m = 0..N-2
function diffs(slow) {
    const n = slow.re.length;
    const re = new Float64Array(n - 1), im = new Float64Array(n - 1);
    for (let m = 0; m < n - 1; m++) {
        const ar = slow.re[m + 1], ai = slow.im[m + 1], br = slow.re[m], bi = slow.im[m];
        re[m] = ar * br + ai * bi;
        im[m] = ai * br - ar * bi;
    }
    return { re, im };
}

const mod = (a, n) => ((a % n) + n) % n;

/** phaser_isac.find_offset: [offset, peak ratio]. */
export function findOffset(slow, ref) {
    const n = slow.re.length, L = ref.re.length;
    if (!(L >= 2 && L <= n)) throw new Error(`reference of ${L} for ${n} chirps`);
    const d = diffs(slow);
    // conj(ref[i+1] * conj(ref[i]))
    const dr = new Float64Array(L - 1), di = new Float64Array(L - 1);
    for (let i = 0; i < L - 1; i++) {
        const ar = ref.re[i + 1], ai = ref.im[i + 1], br = ref.re[i], bi = ref.im[i];
        dr[i] = ar * br + ai * bi;
        di[i] = -(ai * br - ar * bi);
    }
    const scores = new Float64Array(n);
    for (let k = 0; k < n; k++) {
        let sr = 0, si = 0;
        for (let j = 0; j < L - 1; j++) {
            const m = mod(j - k, n);
            if (m >= n - 1) continue;
            sr += d.re[m] * dr[j] - d.im[m] * di[j];
            si += d.re[m] * di[j] + d.im[m] * dr[j];
        }
        scores[k] = Math.hypot(sr, si);
    }
    let best = 0;
    for (let k = 1; k < n; k++) if (scores[k] >= scores[best]) best = k;
    let second = -Infinity;
    for (let k = 0; k < n; k++) if (k !== best && scores[k] > second) second = scores[k];
    const ratio = second > 0 ? scores[best] / second : Infinity;
    return [best, ratio];
}

/** Remove the symbols from chirp columns (radar side). */
export function strip(cols, s, offset) {
    if (cols.length !== s.re.length) {
        throw new Error(`matrix has ${cols.length} chirps, symbols ${s.re.length}`);
    }
    const sym = rxSymbols(s, offset);
    return cols.map((col, m) => {
        const cr = sym.re[m], ci = -sym.im[m];
        const re = new Float64Array(col.re.length), im = new Float64Array(col.re.length);
        for (let i = 0; i < re.length; i++) {
            re[i] = col.re[i] * cr - col.im[i] * ci;
            im[i] = col.re[i] * ci + col.im[i] * cr;
        }
        return { re, im };
    });
}

export function dopplerRotation(slow, offset) {
    const n = slow.re.length;
    const d = diffs(slow);
    let sr = 0, si = 0;
    for (let i = 0; i < PREAMBLE_LEN - 1; i++) {
        const m = mod(i - offset, n);
        if (m >= n - 1) continue;
        const ref = BARKER13[i + 1] * BARKER13[i];
        sr += d.re[m] * ref; si += d.im[m] * ref;
    }
    return Math.atan2(si, sr);
}

/** phaser_isac.decode. */
export function decode(slow, offset, modName = 'dbpsk', txBits = null) {
    checkMod(modName);
    const n = slow.re.length;
    offset = mod(offset, n);
    let power = 0;
    for (let m = 0; m < n; m++) power += slow.re[m] ** 2 + slow.im[m] ** 2;
    power /= n;
    if (power === 0) throw new Error('no signal in the selected range bin');
    const d = diffs(slow);
    for (let m = 0; m < n - 1; m++) { d.re[m] /= power; d.im[m] /= power; }

    const sign = (rot, m) => (d.re[m] * Math.cos(rot) + d.im[m] * Math.sin(rot) < 0 ? -1 : 1);
    let rot = dopplerRotation(slow, offset);
    for (let pass = 0; pass < 2; pass++) {
        let sr = 0, si = 0;
        for (let m = 0; m < n - 1; m++) {
            const r = sign(rot, m);
            sr += d.re[m] * r; si += d.im[m] * r;
        }
        rot = Math.atan2(si, sr);
    }
    const cr = Math.cos(rot), ci = -Math.sin(rot);
    for (let m = 0; m < n - 1; m++) {
        const a = d.re[m], b = d.im[m];
        d.re[m] = a * cr - b * ci;
        d.im[m] = a * ci + b * cr;
    }

    const sRx = new Float64Array(n);
    sRx[0] = 1;
    for (let m = 0; m < n - 1; m++) sRx[m + 1] = sRx[m] * (d.re[m] < 0 ? -1 : 1);
    let anchor = 0;
    for (let i = 0; i < PREAMBLE_LEN; i++) anchor += sRx[mod(i - offset, n)] * BARKER13[i];
    if (anchor < 0) for (let m = 0; m < n; m++) sRx[m] = -sRx[m];
    const seq = (j) => sRx[mod(j - offset, n)];

    const nBits = n - PREAMBLE_LEN;
    const bits = new Uint8Array(nBits);
    const zRe = [], zIm = [];
    let wrapBit = null, errSq = 0;
    for (let k = 0; k < nBits; k++) {
        const j = PREAMBLE_LEN + k;
        bits[k] = seq(j) * seq(j - 1) < 0 ? 1 : 0;
        const mPrev = mod(j - 1 - offset, n);
        if (mPrev >= n - 1) { if (wrapBit === null) wrapBit = k; continue; }
        const ideal = bits[k] ? -1 : 1;
        zRe.push(d.re[mPrev]); zIm.push(d.im[mPrev]);
        errSq += (d.re[mPrev] - ideal) ** 2 + d.im[mPrev] ** 2;
    }
    const evm = zRe.length ? Math.sqrt(errSq / zRe.length) : 0;
    const out = {
        bits,
        z: { re: Float64Array.from(zRe), im: Float64Array.from(zIm) },
        evm_db: 20 * Math.log10(Math.max(evm, 1e-12)),
        rotation: rot,
        wrap_bit: wrapBit,
    };
    if (txBits) out.ber = ber(bits, txBits);
    return out;
}

export function ber(rx, tx) {
    if (rx.length !== tx.length) throw new Error(`${rx.length} vs ${tx.length} bits`);
    if (!tx.length) return 0;
    let e = 0;
    for (let i = 0; i < tx.length; i++) if (rx[i] !== tx[i]) e++;
    return e / tx.length;
}

/** phaser_headless._isac_for: the burst's payload, or null when off. */
export function isacFor(cfg, synced, n) {
    const m = cfg.isac || 'off';
    if (m === 'off') return null;
    if (!MODULATIONS.includes(m)) {
        throw new Error(`unknown ISAC modulation '${m}'; expected off or one of ${MODULATIONS.join(', ')}`);
    }
    if (!synced || n <= PREAMBLE_LEN) {
        throw new Error(`ISAC needs a chirp-synced burst of more than ${PREAMBLE_LEN} chirps; this preset has ${n}`);
    }
    const bits = prbs9(capacity(n, m));
    return { mod: m, bits, symbols: burstSymbols(bits, n, m) };
}

const round3 = (x) => Math.round(x * 1000) / 1000;

/**
 * phaser_headless._isac_frame: find the offset, decode, and return
 * [stripped columns, payload].
 */
export function isacFrame(cols, isac, cfg, plan, zero) {
    const fs = Number(plan.sample_rate);
    const nFast = cols[0].re.length, n = cols.length;
    const win = window('hann', nFast);
    const specs = cols.map((col) => {
        const re = new Float64Array(nFast), im = new Float64Array(nFast);
        for (let i = 0; i < nFast; i++) { re[i] = col.re[i] * win[i]; im[i] = col.im[i] * win[i]; }
        return fft(re, im);
    });
    const freqs = fftfreq(nFast, 1 / fs);
    const slope = Number(cfg.chirp_bw) / Number(plan.effective_ramp_time);
    let k = 0;
    if (cfg.isac_range == null) {
        let bestP = -Infinity;
        for (let b = 0; b < nFast; b++) {
            let p = 0;
            for (let m = 0; m < n; m++) p += specs[m].re[b] ** 2 + specs[m].im[b] ** 2;
            p /= n;
            if (p > bestP) { bestP = p; k = b; }
        }
    } else {
        const f = zero + (2 * slope * Number(cfg.isac_range)) / C;
        let bestD = Infinity;
        for (let b = 0; b < nFast; b++) {
            const dd = Math.abs(freqs[b] - f);
            if (dd < bestD) { bestD = dd; k = b; }
        }
    }
    const slow = {
        re: Float64Array.from(specs, (sp) => sp.re[k]),
        im: Float64Array.from(specs, (sp) => sp.im[k]),
    };
    const [offset, ratio] = findOffset(slow, isac.symbols);
    const nb = isac.bits.length;
    const payload = {
        mod: isac.mod,
        range: ((freqs[k] - zero) * C) / (2 * slope),
        offset,
        lock_ratio: Math.min(ratio, 1e6),
        bits_per_burst: nb,
        rate_bps: nb / (n * plan.pri_ms / 1e3),
    };
    try {
        const dec = decode(slow, offset, isac.mod, isac.bits);
        const step = Math.max(1, Math.ceil(dec.z.re.length / CONSTELLATION_POINTS));
        const constellation = [];
        for (let i = 0; i < dec.z.re.length; i += step) {
            constellation.push([round3(dec.z.re[i]), round3(dec.z.im[i])]);
        }
        Object.assign(payload, {
            ber: dec.ber,
            bit_errors: Math.round(dec.ber * nb),
            evm_db: dec.evm_db,
            rotation: dec.rotation,
            constellation,
        });
    } catch (e) {
        payload.error = String(e.message || e);
    }
    return [strip(cols, isac.symbols, offset), payload];
}
