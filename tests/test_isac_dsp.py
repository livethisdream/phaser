"""ISAC DSP (phaser_isac) against synthetic slow-time signals.

Signals are built here from the model in docs/isac-plan.md, independently of
phaser_isac's helpers, so a sign or indexing error cannot cancel: received
chirp m carries s[(m + offset) % N] * exp(j*(phi0 + m*theta)).
"""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import phaser_isac as isac
from phaser_radar_dsp import range_doppler_map

BARKER = [1, 1, 1, 1, 1, -1, -1, 1, 1, -1, 1, -1, 1]


def tx_sequence(bits):
    """DBPSK after Barker-13, written out longhand."""
    s = list(BARKER)
    for b in bits:
        s.append(-s[-1] if b else s[-1])
    return np.array(s, dtype=complex)


def received(s, offset, phi0=0.7, theta=0.0, snr_db=None, seed=1):
    n = len(s)
    m = np.arange(n)
    x = s[(m + offset) % n] * np.exp(1j * (phi0 + m * theta))
    if snr_db is not None:
        rng = np.random.default_rng(seed)
        sigma = 10 ** (-snr_db / 20) / np.sqrt(2)
        x = x + sigma * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
    return x


def test_prbs9_period_and_balance():
    bits = isac.prbs9(2 * 511)
    assert np.array_equal(bits[:511], bits[511:])
    assert bits[:511].sum() == 256          # m-sequence: 2^(n-1) ones


def test_burst_symbols_match_longhand():
    bits = isac.prbs9(isac.capacity(64))
    np.testing.assert_array_equal(isac.burst_symbols(bits, 64), tx_sequence(bits))


def test_capacity_rejects_short_bursts():
    with pytest.raises(ValueError):
        isac.capacity(13)
    assert isac.capacity(14) == 1


@pytest.mark.parametrize("n", [64, 128, 256])
def test_full_sequence_offset_found_for_every_offset(n):
    s = tx_sequence(isac.prbs9(n - 13))
    for off in range(n):
        got, ratio = isac.find_offset(received(s, off, theta=0.3), s)
        assert got == off
        assert ratio > 2


@pytest.mark.parametrize("n", [64, 128, pytest.param(256, marks=pytest.mark.xfail(
    strict=True, reason="known limit: 12 preamble pairs false-lock on PRBS-9 "
    "payload at 256 chirps with peak ratio ~1.02, indistinguishable from weak "
    "true locks; radar locks on the full burst instead (docs/isac-plan.md)"))])
def test_preamble_only_offset_found_for_every_offset(n):
    """What a receiver that does not know the payload relies on."""
    s = tx_sequence(isac.prbs9(n - 13))
    for off in range(n):
        got, _ = isac.find_offset(received(s, off, theta=-0.2, snr_db=20, seed=off), isac.BARKER13)
        assert got == off, f"offset {off} locked at {got}"


@pytest.mark.parametrize("off", [0, 5, 60, 63])
@pytest.mark.parametrize("theta", [0.0, 0.4, -1.2])
def test_decode_clean_is_error_free(off, theta):
    bits = isac.prbs9(64 - 13)
    s = tx_sequence(bits)
    out = isac.decode(received(s, off, theta=theta), off, tx_bits=bits)
    assert out["ber"] == 0
    assert out["evm_db"] < -100
    assert out["rotation"] == pytest.approx(theta, abs=1e-9)
    # The wrap splits sequence pair (offset-1, offset): a payload bit only
    # when offset >= PREAMBLE_LEN, and then it has no measured z.
    expect = off - 13 if off >= 13 else None
    assert out["wrap_bit"] == expect
    assert len(out["z"]) == len(bits) - (expect is not None)


def test_wrap_bit_decoded_under_noise():
    """The payload bit split by the burst wrap has no measured differential.

    Offset 100 at 256 chirps puts it at payload index 87; it must still come
    out right, which a decoder derotating across all 255 chirps gets wrong.
    """
    bits = isac.prbs9(256 - 13)
    s = tx_sequence(bits)
    out = isac.decode(received(s, 100, theta=0.5, snr_db=20), 100, tx_bits=bits)
    assert out["wrap_bit"] == 87
    assert out["ber"] == 0


def test_evm_tracks_noise():
    bits = isac.prbs9(256 - 13)
    s = tx_sequence(bits)
    evms = [isac.decode(received(s, 7, snr_db=snr), 7)["evm_db"] for snr in (10, 20, 30)]
    assert evms[0] > evms[1] > evms[2]
    # Differential detection: noise power roughly doubles, EVM ~ -SNR + 3 dB.
    assert evms[2] == pytest.approx(-30 + 3, abs=2)


def test_decode_at_20_db_has_no_errors():
    bits = isac.prbs9(256 - 13)
    s = tx_sequence(bits)
    out = isac.decode(received(s, 100, theta=0.5, snr_db=20), 100, tx_bits=bits)
    assert out["ber"] == 0


def _matrix(s, offset, n_fast=128, k_beat=20, theta=2 * np.pi * 3 / 64):
    """Beat tone in fast time, Doppler + symbols in slow time."""
    n = len(s)
    fast = np.exp(2j * np.pi * k_beat * np.arange(n_fast) / n_fast)
    slow_clean = np.exp(1j * theta * np.arange(n))
    slow_sym = slow_clean * s[(np.arange(n) + offset) % n]
    return fast[:, None] * slow_clean[None, :], fast[:, None] * slow_sym[None, :]


def test_strip_restores_plain_matrix():
    s = tx_sequence(isac.prbs9(64 - 13))
    clean, sym = _matrix(s, 17)
    np.testing.assert_allclose(isac.strip(sym, s, 17), clean, atol=1e-12)


def test_strip_restores_range_doppler_map():
    s = tx_sequence(isac.prbs9(64 - 13))
    clean, sym = _matrix(s, 17)
    kw = dict(sample_rate=4e6, chirp_bw=500e6, ramp_time=500e-6, pri=1e-3, output_freq=10e9)
    a = range_doppler_map(clean, **kw)["map_db"]
    b = range_doppler_map(isac.strip(sym, s, 17), **kw)["map_db"]
    np.testing.assert_allclose(np.asarray(b), np.asarray(a), atol=1e-6)


def test_wrong_offset_smears_doppler():
    """The failure I4 must be able to see: a misaligned strip spreads the target."""
    s = tx_sequence(isac.prbs9(64 - 13))
    _, sym = _matrix(s, 17)

    def peak_fraction(m):
        spec = np.abs(np.fft.fft(m[20, :])) ** 2
        return spec.max() / spec.sum()

    assert peak_fraction(isac.strip(sym, s, 17)) > 0.9
    assert peak_fraction(isac.strip(sym, s, 18)) < 0.3


def test_slow_time_picks_a_row():
    m = np.arange(12).reshape(3, 4)
    np.testing.assert_array_equal(isac.slow_time(m, 1), [4, 5, 6, 7])


def test_unknown_modulation_rejected():
    with pytest.raises(ValueError):
        isac.capacity(64, mod="qpsk")
