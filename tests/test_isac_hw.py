"""ISAC I4.1, the kit-independent half (docs/isac-i4-plan.md).

The Tx buffer, the PRI constraint, enter_fmcw_mode's ISAC step 6 and its
unwind, and the capability gate -- against the recording fakes of
test_fmcw_hw.py. None of it needs the bench answers: the gate keeps ISAC off
kits until tools/isac_probe.py has run on one.
"""

import numpy as np
import pytest

import phaser_isac as isac
import phaser_radar_dsp as dsp
import phaser_fmcw_radar as fm
from test_fmcw_hw import Kit, CENTER  # noqa: E402 -- also stubs adi

FS = 2e6
TONE = 100e3


def _symbols(n):
    bits = isac.prbs9(isac.capacity(n))
    return isac.burst_symbols(bits, n)


# --- tx_burst_buffer ------------------------------------------------------

def test_buffer_matches_an_independent_synthesis():
    s = _symbols(32)
    p = 1000
    got = isac.tx_burst_buffer(s, p, TONE, FS, scale=3.0)
    want = []
    phase = 0.0
    for k in range(32):
        for _ in range(p):
            want.append(3.0 * s[k] * np.exp(1j * phase))
            phase += 2 * np.pi * TONE / FS
    np.testing.assert_allclose(got, np.array(want), atol=1e-6)


def test_change_at_moves_every_boundary():
    s = _symbols(16)
    a = isac.tx_burst_buffer(s, 1000, TONE, FS)
    b = isac.tx_burst_buffer(s, 1000, TONE, FS, change_at=700)
    tone = np.exp(2j * np.pi * TONE / FS * np.arange(len(a)))
    sym_b = (b / tone).reshape(16, 1000)
    np.testing.assert_allclose(sym_b[3, 700:], s[3])
    np.testing.assert_allclose(sym_b[3, :700], s[2])
    np.testing.assert_allclose(np.roll(a, 700), b, atol=1e-9)


def test_buffer_refuses_a_fractional_tone_and_non_unit_symbols():
    with pytest.raises(ValueError, match="whole"):
        isac.tx_burst_buffer(_symbols(16), 1001, TONE, FS)
    with pytest.raises(ValueError, match="unit"):
        isac.tx_burst_buffer(2 * _symbols(16), 1000, TONE, FS)


# --- chirp_plan(isac=True) ------------------------------------------------

def test_range_doppler_needs_no_nudge():
    cfg = dsp.fmcw_config({}, preset="range_doppler")
    plan = dsp.chirp_plan(cfg, dsp.RAMP_SYNCED, 300, isac=True)
    assert plan["isac_guard_nudged_ms"] == 0
    assert plan["frame_samples"] == 1000
    assert plan["isac_tx_samples"] == 256 * 1000
    assert plan["chirp_phase_step_deg"] == pytest.approx(0, abs=1e-9)


def test_an_odd_ramp_is_nudged_to_whole_samples_and_cycles():
    # The ADF4159 reads back 304 us: PRI 0.504 ms = 1008 samples but 50.4
    # tone cycles. The next whole-cycle PRI is 0.51 ms.
    cfg = dsp.fmcw_config({}, preset="range_doppler")
    plain = dsp.chirp_plan(cfg, dsp.RAMP_SYNCED, 304)
    plan = dsp.chirp_plan(cfg, dsp.RAMP_SYNCED, 304, isac=True)
    assert plan["pri_ms"] == pytest.approx(0.51)
    assert plan["isac_guard_nudged_ms"] == pytest.approx(0.006)
    assert plan["frame_samples"] == 1020
    assert plan["tone_cycles_per_pri"] == pytest.approx(51)
    # Nothing else about the plan moves.
    for k in ("good_ramp_samples", "start_offset_samples", "rx_buffer_size", "num_chirps"):
        assert plan[k] == plain[k]


def test_every_multi_chirp_preset_plans_under_isac():
    for name in dsp.FMCW_PRESETS:
        cfg = dsp.fmcw_config({}, preset=name)
        if int(cfg["num_chirps"]) < 2:
            continue
        plan = dsp.chirp_plan(cfg, dsp.RAMP_SYNCED, dsp.ramp_time_us(cfg), isac=True)
        assert plan["frame_samples"] * TONE == pytest.approx(
            plan["sample_rate"] * round(plan["tone_cycles_per_pri"]))


def test_an_unreachable_pri_is_refused():
    cfg = dsp.fmcw_config({"signal_freq": 100_003.7}, preset="range_doppler")
    with pytest.raises(ValueError, match="ISAC needs a PRI"):
        dsp.chirp_plan(cfg, dsp.RAMP_SYNCED, 300, isac=True)


def test_free_running_refuses_isac():
    cfg = dsp.fmcw_config({}, preset="range")
    with pytest.raises(ValueError, match="synced"):
        dsp.chirp_plan(cfg, dsp.RAMP_FREE_RUNNING, 300, isac=True)


def test_plain_plans_are_unchanged():
    for name in dsp.FMCW_PRESETS:
        cfg = dsp.fmcw_config({}, preset=name)
        plan = dsp.chirp_plan(cfg, dsp.RAMP_SYNCED, dsp.ramp_time_us(cfg))
        assert "isac_guard_nudged_ms" not in plan


# --- the gate ---------------------------------------------------------------

def test_kits_are_gated_until_the_bench_fills_the_constants():
    assert fm.ISAC_HW_BRANCH is None and fm.ISAC_TX_MAX_SAMPLES is None
    ok, why = fm.isac_capability(True)
    assert not ok and "isac_probe" in why
    assert fm.isac_capability(False)[0] is False


def test_gate_opens_once_the_bench_has_answered(monkeypatch):
    monkeypatch.setattr(fm, "ISAC_HW_BRANCH", "A")
    monkeypatch.setattr(fm, "ISAC_TX_MAX_SAMPLES", 2 ** 20)
    assert fm.isac_capability(True) == (True, "")


# --- enter_fmcw_mode(isac=...) ---------------------------------------------

def _enter(kit, symbols, **kw):
    cfg = dsp.fmcw_config({"center_freq": CENTER, "sample_rate": FS,
                           "ramp_time": 296e-6}, preset="range_doppler")
    kit.saved = {}
    return fm.enter_fmcw_mode(kit.sdr, cfg, kit.saved, kit.hw,
                              isac={"symbols": symbols}, **kw)


def test_enter_refuses_isac_on_an_unverified_kit_before_touching_it():
    kit = Kit()
    with pytest.raises(RuntimeError, match="bench-verified"):
        _enter(kit, _symbols(256))
    assert kit.log == []


def test_enter_loads_the_symbol_buffer_instead_of_the_tone():
    kit = Kit()
    s = _symbols(256)
    _, plan = _enter(kit, s, isac_hw=True)
    payload = kit.sdr.tx_payload
    iq = payload[0] if isinstance(payload, list) else payload
    assert len(iq) == 256 * plan["frame_samples"]
    want = isac.tx_burst_buffer(s, plan["frame_samples"], TONE, FS, scale=fm.TX_TONE_SCALE)
    np.testing.assert_allclose(iq, want)


def test_an_oversized_isac_buffer_is_refused_and_unwound(monkeypatch):
    monkeypatch.setattr(fm, "ISAC_TX_MAX_SAMPLES", 100_000)
    kit = Kit()
    with pytest.raises(ValueError, match="takes 100000"):
        _enter(kit, _symbols(256), isac_hw=True)
    assert ("tx()", 2) not in kit.writes("sdr")
    kit.exit()
    assert kit.synth.enable == 0
    assert kit.sdr.sample_rate == 30_000_000


def test_a_symbol_count_mismatch_is_refused():
    kit = Kit()
    with pytest.raises(ValueError, match="ISAC symbols"):
        _enter(kit, _symbols(200), isac_hw=True)


def test_a_failed_isac_tx_unwinds_like_any_other_step():
    kit = Kit()
    kit.fail.add(("sdr", "tx()"))
    with pytest.raises(IOError):
        _enter(kit, _symbols(256), isac_hw=True)
    kit.exit()
    assert ("tx_destroy_buffer()", None) in kit.writes("sdr")
    assert kit.tdd.enable is False
