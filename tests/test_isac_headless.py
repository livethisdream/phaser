"""ISAC in the fmcw_radar mode of a sim-mode PhaserHeadless (docs/isac-plan.md, I2).

The backend builds the burst's symbols on enter, the simulator puts them on
the chirps at a random offset, and every frame must find that offset, decode
the payload, and hand the radar a matrix with the symbols removed.
"""

import json

import pytest

from test_fmcw_radar_headless import _headless, _start, np

import phaser_isac as isac
import phaser_radar_dsp as dsp


def _frame(h, quiet=False):
    if quiet:
        h.sdr.NOISE_SIGMA = 0.0
    return h.do_fmcw_radar_frame()


def test_isac_frame_decodes_and_finds_the_sims_offset():
    h = _headless()
    _start(h, preset="range_doppler", isac="dbpsk")
    f = _frame(h)["isac"]
    assert f["offset"] == h.sdr._isac_offset
    assert f["ber"] == 0 and f["bit_errors"] == 0
    assert f["bits_per_burst"] == 256 - isac.PREAMBLE_LEN
    assert f["evm_db"] < -10
    assert f["range"] == pytest.approx(1.0, abs=0.45)    # strongest: the 1 m corner
    assert f["rate_bps"] > 0
    assert 0 < len(f["constellation"]) <= 128


@pytest.mark.parametrize("mti", ["none", "2pulse"])
def test_radar_with_isac_matches_radar_without(mti):
    plain = _headless()
    _start(plain, preset="range_doppler", mti=mti)
    coded = _headless()
    _start(coded, preset="range_doppler", mti=mti, isac="dbpsk")
    a, b = _frame(plain, quiet=True), _frame(coded, quiet=True)
    for key in ("peak_range", "cal_peak_range", "peak_velocity"):
        assert b[key] == pytest.approx(a[key], abs=1e-6), key
    np.testing.assert_allclose(dsp.decode_db_u8(b["map"]), dsp.decode_db_u8(a["map"]), atol=0.5)


def test_isac_offset_is_redrawn_on_each_enter():
    h = _headless()
    _start(h, preset="range_doppler", isac="dbpsk")
    seen = set()
    for _ in range(6):
        h._set_mode("idle")
        h._set_mode("fmcw_radar")
        f = _frame(h)["isac"]
        assert f["offset"] == h.sdr._isac_offset and f["ber"] == 0
        seen.add(f["offset"])
    assert len(seen) > 1


def test_isac_range_is_live_and_reads_the_mover():
    h = _headless()
    _start(h, preset="range_doppler", isac="dbpsk")
    resp = h.set_fmcw_radar_params({"isac_range": 3.5})
    assert resp["reentered"] is False
    f = _frame(h)["isac"]
    assert f["range"] == pytest.approx(3.5, abs=0.3)
    assert f["ber"] == 0


def test_turning_isac_on_and_off_reenters():
    h = _headless()
    _start(h, preset="range_doppler")
    assert "isac" not in _frame(h)
    assert h.set_fmcw_radar_params({"isac": "dbpsk"})["reentered"] is True
    assert h.sdr._isac_symbols is not None and "isac" in _frame(h)
    assert h.set_fmcw_radar_params({"isac": "off"})["reentered"] is True
    assert h.sdr._isac_symbols is None and "isac" not in _frame(h)


def test_stop_clears_isac_in_the_sim():
    h = _headless()
    _start(h, preset="range_doppler", isac="dbpsk")
    h.stop_fmcw_radar()
    assert h.fmcw_isac is None
    assert h.sdr._isac_symbols is None


@pytest.mark.parametrize("preset", ["range", "cfar"])
def test_single_chirp_presets_refuse_isac(preset):
    h = _headless()
    resp = h.start_fmcw_radar({"preset": preset, "isac": "dbpsk"})
    assert resp["status"] != "ok"
    assert "chirp" in resp.get("message", "")
    assert h.mode == "idle"


def test_unknown_modulation_is_refused():
    h = _headless()
    resp = h.start_fmcw_radar({"preset": "range_doppler", "isac": "qpsk"})
    assert resp["status"] != "ok" and h.mode == "idle"


def test_a_kit_refuses_isac_until_its_tx_path_exists():
    h = _headless()
    h.sim_mode = False
    h.fmcw_capability = {**h.fmcw_capability, "isac": False,
                         "isac_reason": "ISAC is not yet bench-verified on a kit"}
    with pytest.raises(RuntimeError, match="bench-verified"):
        h._isac_for({"isac": "dbpsk"}, True, 256)
    assert h._isac_for({"isac": "off"}, True, 256) is None
    assert "isac_modes" not in h.get_fmcw_radar_state()["data"]


def test_a_bench_verified_kit_offers_isac():
    h = _headless()
    h.sim_mode = False
    h.fmcw_capability = {**h.fmcw_capability, "isac": True, "isac_reason": ""}
    assert len(h._isac_for({"isac": "dbpsk"}, True, 256)["symbols"]) == 256
    assert h.get_fmcw_radar_state()["data"]["isac_modes"] == ["off", "dbpsk"]


def test_long_isac_burst_over_the_kit_limit_is_refused_untouched(monkeypatch):
    import phaser_fmcw_radar as fm
    h = _headless()
    _start(h, preset="micro_doppler", isac="dbpsk")
    plan = h.fmcw_plan
    monkeypatch.setattr(fm, "ISAC_TX_MAX_SAMPLES", 300 * plan["frame_samples"])
    h.sim_mode = False
    with pytest.raises(RuntimeError, match="Tx buffer"):
        h._capture_long_burst(512, False)
    assert h.fmcw_plan is plan and h.mode == "fmcw_radar"


def test_long_burst_capture_rebuilds_symbols_and_puts_them_back():
    h = _headless()
    _start(h, preset="micro_doppler", isac="dbpsk")
    h._capture_long_burst(512, False)
    assert len(h.fmcw_isac["symbols"]) == h.fmcw_plan["num_chirps"] == 256
    assert len(h.sdr._isac_symbols) == 256
    assert _frame(h)["isac"]["ber"] == 0


def test_isac_frame_serializes():
    h = _headless()
    _start(h, preset="range_doppler", isac="dbpsk")
    json.dumps(_frame(h))


def test_state_lists_isac_modes_in_sim():
    h = _headless()
    assert h.get_fmcw_radar_state()["data"]["isac_modes"] == ["off", "dbpsk"]
