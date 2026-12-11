"""ISAC through the simulator: SimSDR with symbols -> phaser_isac -> radar DSP.

tests/test_isac_dsp.py checks phaser_isac against its own synthesis. This
file checks that SimSDR puts the symbols where phaser_isac expects them
(chirp m carries s[(m + offset) % N]), in both FMCW paths, so that:

- radar with ISAC on, after strip(), sees exactly what it sees with ISAC off;
- the comms decoder recovers the payload from a range bin, Doppler or not.
"""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import phaser_isac as isac
from phaser_radar_dsp import chirp_matrix, range_doppler_map
from phaser_sim import SimSDR, make_stub_array

FS = 600_000.0
CHIRP_BW = 500e6
RAMP_TIME = 1e-3
PRI = 1e-3
OUTPUT_FREQ = 12.2e9
SIGNAL_FREQ = 100_000.0
SPC = 600
N = 64

# A strong direct path (the Tx horn seen by the array) and a moving target.
DIRECT = (1.0, 0.0, 0.0, 1.0)
MOVER = (7.5, 2.0, 0.0, 0.5)

BITS = isac.prbs9(isac.capacity(N))
SYMBOLS = isac.burst_symbols(BITS, N)


def make_sdr(isac_cfg=None, targets=(DIRECT, MOVER), scene=None, noise=True, num_chirps=N):
    sdr = SimSDR(make_stub_array(), signal_freq=10.5e9, element_spacing=0.014,
                 sample_rate=FS, buffer_size=SPC * num_chirps)
    if not noise:
        sdr.NOISE_SIGMA = 0.0
    sdr.scene_clock = lambda: 1.25
    params = dict(chirp_bw=CHIRP_BW, ramp_time=RAMP_TIME, pri=PRI,
                  num_chirps=num_chirps, signal_freq=SIGNAL_FREQ,
                  output_freq=OUTPUT_FREQ, targets=list(targets), isac=isac_cfg)
    if scene:
        params["scene"] = scene
    sdr.set_fmcw_mode(True, **params)
    return sdr


def matrix(sdr):
    c0, c1 = sdr.rx()
    return chirp_matrix(c0 + c1, N, SPC)


def range_fft(m):
    return np.fft.fft(m, axis=0)


def bin_of(target_range):
    f = SIGNAL_FREQ + 2 * CHIRP_BW / RAMP_TIME * target_range / 299_792_458.0
    return int(round(f / FS * SPC))


RD_KW = dict(sample_rate=FS, chirp_bw=CHIRP_BW, ramp_time=RAMP_TIME, pri=PRI,
             output_freq=OUTPUT_FREQ, zero_range_freq=SIGNAL_FREQ, range_max=20.0)


@pytest.mark.parametrize("scene", [None, "corners", "walker"])
@pytest.mark.parametrize("offset", [0, 9, 41])
def test_strip_gives_back_the_plain_radar(scene, offset):
    plain = matrix(make_sdr(None, scene=scene, noise=False))
    coded = matrix(make_sdr({"symbols": SYMBOLS, "offset": offset}, scene=scene, noise=False))
    assert not np.allclose(coded, plain)          # the symbols are really there
    np.testing.assert_allclose(isac.strip(coded, SYMBOLS, offset), plain, atol=1e-3)
    a = np.asarray(range_doppler_map(plain, **RD_KW)["map_db"])
    b = np.asarray(range_doppler_map(isac.strip(coded, SYMBOLS, offset), **RD_KW)["map_db"])
    np.testing.assert_allclose(b, a, atol=1e-3)


@pytest.mark.parametrize("offset", [0, 9, 41, 63])
def test_radar_finds_the_offset_on_the_direct_path(offset):
    m = range_fft(matrix(make_sdr({"symbols": SYMBOLS, "offset": offset})))
    got, ratio = isac.find_offset(isac.slow_time(m, bin_of(DIRECT[0])), SYMBOLS)
    assert got == offset
    assert ratio > 2


@pytest.mark.parametrize("target", [DIRECT, MOVER], ids=["direct", "moving"])
@pytest.mark.parametrize("offset", [0, 9, 41])
def test_payload_decodes_from_a_range_bin(target, offset):
    m = range_fft(matrix(make_sdr({"symbols": SYMBOLS, "offset": offset})))
    slow = isac.slow_time(m, bin_of(target[0]))
    found, _ = isac.find_offset(slow, SYMBOLS)
    out = isac.decode(slow, found, tx_bits=BITS)
    assert found == offset
    assert out["ber"] == 0
    assert out["evm_db"] < -15


def test_moving_target_rotation_matches_its_doppler():
    m = range_fft(matrix(make_sdr({"symbols": SYMBOLS, "offset": 9}, targets=(MOVER,))))
    out = isac.decode(isac.slow_time(m, bin_of(MOVER[0])), 9)
    f_d = 2 * MOVER[1] * OUTPUT_FREQ / 299_792_458.0
    expect = np.angle(np.exp(2j * np.pi * f_d * PRI))
    assert out["rotation"] == pytest.approx(expect, abs=0.05)


def test_scene_leakage_carries_the_payload():
    """In a live scene the 0 m Tx->Rx leakage is the comms path."""
    m = range_fft(matrix(make_sdr({"symbols": SYMBOLS, "offset": 23}, scene="corners")))
    slow = isac.slow_time(m, bin_of(0.0))
    found, _ = isac.find_offset(slow, SYMBOLS)
    assert found == 23
    assert isac.decode(slow, found, tx_bits=BITS)["ber"] == 0


def test_isac_off_by_none_and_by_omission_are_the_same():
    a = matrix(make_sdr(None, noise=False))
    sdr = make_sdr({"symbols": SYMBOLS, "offset": 5}, noise=False)
    sdr.set_fmcw_mode(True, isac=None)
    np.testing.assert_allclose(matrix(sdr), a)


def test_wrong_symbol_count_is_refused_at_synthesis():
    sdr = make_sdr({"symbols": SYMBOLS[:-1], "offset": 0})
    with pytest.raises(ValueError, match="rebuild"):
        sdr.rx()
