"""Joint radar/comms (ISAC): one phase symbol per FMCW chirp.

Pure math, no hardware and no simulator. See docs/isac-plan.md.

The burst carries a symbol s[j] on chirp j of the transmitted sequence: a
Barker-13 preamble, then DBPSK payload. The Pluto TX cyclic buffer is not
locked to the TDD chirp boundaries, so received chirp m carries

    s[(m + offset) % num_chirps]

for an unknown `offset`. Everything here works on that model:

- Radar knows every symbol, so `find_offset(slow, s)` on the full sequence is
  robust, and `strip()` removes the symbols before the Doppler FFT, giving
  back the plain FMCW range-Doppler map.
- Comms reads one range bin across chirps (`slow_time`). Detection is
  differential, so the unknown carrier phase cancels; a target's Doppler
  rotates every chirp by the same angle, which is estimated from the
  preamble and removed before deciding bits.

Lock: radar correlates against the whole known burst and always locks. The
preamble alone can false-lock on a payload stretch that resembles it (seen
at 256 chirps of PRBS-9); find_offset then reports a peak ratio near 1, so
a preamble-only receiver must treat a low ratio as no lock.

Received chirps are in time order, so slow[m] and slow[m+1] are one PRI
apart, but slow[N-1] -> slow[0] is not a real adjacent pair. Differentials
across that wrap are skipped, or, once Doppler is removed, safe to use.
"""

import numpy as np

BARKER13 = np.array([1, 1, 1, 1, 1, -1, -1, 1, 1, -1, 1, -1, 1], dtype=float)
PREAMBLE_LEN = len(BARKER13)
MODULATIONS = ("dbpsk",)


def prbs9(n, seed=0x1FF):
    """PRBS-9 (x^9 + x^5 + 1) bits, deterministic so both ends know them."""
    state = int(seed) & 0x1FF
    if state == 0:
        raise ValueError("PRBS-9 seed must be nonzero")
    out = np.empty(int(n), dtype=np.uint8)
    for i in range(int(n)):
        bit = ((state >> 8) ^ (state >> 4)) & 1
        out[i] = bit
        state = ((state << 1) | bit) & 0x1FF
    return out


def capacity(num_chirps, mod="dbpsk"):
    """Payload bits one burst can carry."""
    _check_mod(mod)
    n = int(num_chirps) - PREAMBLE_LEN
    if n < 1:
        raise ValueError(f"{num_chirps} chirps leave no room after the "
                         f"{PREAMBLE_LEN}-chirp preamble")
    return n


def burst_symbols(bits, num_chirps, mod="dbpsk"):
    """The transmitted s[j], j = 0..num_chirps-1: preamble then payload.

    DBPSK: bit 1 flips the phase by pi relative to the previous chirp, bit 0
    keeps it. The last preamble chip is the reference for the first bit.
    """
    _check_mod(mod)
    bits = np.asarray(bits, dtype=np.uint8)
    n = capacity(num_chirps, mod)
    if len(bits) != n:
        raise ValueError(f"{num_chirps} chirps carry {n} bits, got {len(bits)}")
    s = np.empty(int(num_chirps), dtype=complex)
    s[:PREAMBLE_LEN] = BARKER13
    s[PREAMBLE_LEN:] = BARKER13[-1] * np.cumprod(np.where(bits == 1, -1.0, 1.0))
    return s


def slow_time(matrix, range_bin):
    """One range bin across chirps, from a (fast, slow) chirp_matrix FFT."""
    return np.asarray(matrix)[int(range_bin), :]


def _diffs(slow):
    """d[m] = slow[m+1] * conj(slow[m]) for the N-1 real adjacent pairs."""
    slow = np.asarray(slow)
    return slow[1:] * np.conj(slow[:-1])


def find_offset(slow, ref):
    """Offset k maximising the differential correlation with `ref`.

    `ref` is the sequence's first len(ref) symbols: the whole burst (radar,
    which knows the payload) or just BARKER13 (a receiver that does not).
    Differential, so neither carrier phase nor a constant Doppler rotation
    matters. Returns (offset, peak_ratio), the ratio being the peak over the
    next-best offset: near 1 means no confident lock.
    """
    slow = np.asarray(slow)
    ref = np.asarray(ref)
    n = len(slow)
    if not 2 <= len(ref) <= n:
        raise ValueError(f"reference of {len(ref)} for {n} chirps")
    d = _diffs(slow)
    d_ref = np.conj(ref[1:] * np.conj(ref[:-1]))
    j = np.arange(len(ref) - 1)
    scores = np.empty(n)
    for k in range(n):
        m = (j - k) % n            # received chirp holding symbol j
        ok = m < n - 1             # pair (m, m+1) must not cross the wrap
        scores[k] = abs(np.sum(d[m[ok]] * d_ref[ok]))
    order = np.argsort(scores)[::-1]
    best, second = scores[order[0]], scores[order[1]] if n > 1 else 0.0
    ratio = best / second if second > 0 else np.inf
    return int(order[0]), float(ratio)


def rx_symbols(s, offset):
    """Symbol on each received chirp: s[(m + offset) % N]."""
    s = np.asarray(s)
    return s[(np.arange(len(s)) + int(offset)) % len(s)]


def strip(matrix, s, offset):
    """Remove the symbols from a (fast, slow) chirp matrix for radar."""
    matrix = np.asarray(matrix)
    if matrix.shape[1] != len(s):
        raise ValueError(f"matrix has {matrix.shape[1]} chirps, symbols {len(s)}")
    return matrix * np.conj(rx_symbols(s, offset))[None, :]


def doppler_rotation(slow, offset):
    """Per-chirp phase rotation (rad) estimated from the preamble."""
    slow = np.asarray(slow)
    n = len(slow)
    d = _diffs(slow)
    d_ref = BARKER13[1:] * BARKER13[:-1]
    m = (np.arange(PREAMBLE_LEN - 1) - int(offset)) % n
    ok = m < n - 1
    return float(np.angle(np.sum(d[m[ok]] * d_ref[ok])))


def decode(slow, offset, mod="dbpsk", tx_bits=None):
    """Recover the payload from one range bin across chirps.

    Decisions are made in received (time) order, where every chirp has a
    real neighbour: each adjacent pair gives a relative sign, the running
    product gives every chirp's symbol up to one global sign, and the
    preamble fixes that sign. Bits then come from sequence-adjacent symbols,
    including the one pair split by the burst wrap, which has no measured
    differential of its own. Rotation is estimated from the preamble, then
    refined from all decided pairs.

    Returns dict: bits, z (measured differential symbols for the payload,
    ideal +1 for bit 0 and -1 for bit 1, the wrap pair omitted), evm_db,
    rotation (rad/chirp), wrap_bit (payload index with no z, or None), and
    ber if tx_bits is given.
    """
    _check_mod(mod)
    slow = np.asarray(slow, dtype=complex)
    n = len(slow)
    offset = int(offset) % n
    power = np.mean(np.abs(slow) ** 2)
    if power == 0:
        raise ValueError("no signal in the selected range bin")
    d = _diffs(slow) / power

    rot = doppler_rotation(slow, offset)
    for _ in range(2):
        rel = np.where((d * np.exp(-1j * rot)).real < 0, -1.0, 1.0)
        rot = float(np.angle(np.sum(d * rel)))
    d = d * np.exp(-1j * rot)
    rel = np.where(d.real < 0, -1.0, 1.0)

    s_rx = np.concatenate([[1.0], np.cumprod(rel)])
    pre_m = (np.arange(PREAMBLE_LEN) - offset) % n
    if np.sum(s_rx[pre_m] * BARKER13) < 0:
        s_rx = -s_rx
    seq = s_rx[(np.arange(n) - offset) % n]          # s[j], sequence order
    bits = (seq[PREAMBLE_LEN:] * seq[PREAMBLE_LEN - 1:-1] < 0).astype(np.uint8)

    # Measured differential for payload bit k: rx pair (m_{j-1}, m_j) with
    # j = PREAMBLE_LEN + k, present unless m_{j-1} is the last chirp.
    j = np.arange(PREAMBLE_LEN, n)
    m_prev = (j - 1 - offset) % n
    ok = m_prev < n - 1
    z = d[m_prev[ok]]
    wrap = np.flatnonzero(~ok)
    ideal = np.where(bits[ok] == 1, -1.0, 1.0)
    evm = np.sqrt(np.mean(np.abs(z - ideal) ** 2)) if len(z) else 0.0
    out = {
        "bits": bits,
        "z": z,
        "evm_db": float(20 * np.log10(max(evm, 1e-12))),
        "rotation": rot,
        "wrap_bit": int(wrap[0]) if len(wrap) else None,
    }
    if tx_bits is not None:
        out["ber"] = ber(bits, tx_bits)
    return out


def ber(rx_bits, tx_bits):
    rx_bits = np.asarray(rx_bits, dtype=np.uint8)
    tx_bits = np.asarray(tx_bits, dtype=np.uint8)
    if rx_bits.shape != tx_bits.shape:
        raise ValueError(f"{rx_bits.shape} vs {tx_bits.shape} bits")
    return float(np.mean(rx_bits != tx_bits)) if len(tx_bits) else 0.0


def tx_burst_buffer(symbols, seg_len, tone_freq, fs, scale=1.0, change_at=0):
    """The Tx cyclic buffer that puts symbols[k] on chirp k (docs/isac-i4-plan.md, I4.1).

    L = len(symbols) * seg_len samples of a phase-continuous tone at
    tone_freq, segment k multiplied by symbols[k]. Segment boundaries sit at
    k*seg_len + change_at, so a bench that finds the burst start can put the
    symbol changes in the guard time instead of the chirp. The tone itself
    runs on across boundaries: the only phase step there is the symbol's.

    seg_len must be the PRI in whole samples, and the tone a whole number of
    cycles per segment, or the buffer adds steps of its own; chirp_plan's
    `isac` option arranges both.
    """
    s = np.asarray(symbols, dtype=complex)
    n_seg, p = len(s), int(seg_len)
    if n_seg < 1 or p < 1:
        raise ValueError("need at least one symbol and one sample per segment")
    if not np.allclose(np.abs(s), 1.0):
        raise ValueError("ISAC symbols must be unit magnitude")
    cycles = float(tone_freq) * p / float(fs)
    if abs(cycles - round(cycles)) > 1e-6:
        raise ValueError(f"{tone_freq:g} Hz is {cycles:.6g} cycles per {p}-sample PRI; "
                         "it must be whole")
    n = np.arange(n_seg * p)
    tone = np.exp(2j * np.pi * float(tone_freq) / float(fs) * n)
    seg = ((n - int(change_at)) // p) % n_seg
    return float(scale) * tone * s[seg]


def _check_mod(mod):
    if mod not in MODULATIONS:
        raise ValueError(f"modulation {mod!r} not in {MODULATIONS}")
