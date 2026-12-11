"""tools/isac_probe.py's analysis, against synthetic kits.

Each fake kit plays the probe's own Tx buffer into the Rx the way one of the
docs/isac-i4-plan.md branches would: a restart per burst (A), a free-running
DMA landing on segment boundaries (B) or anywhere (C), or a restart per PRI
frame (D). The probe has to name the right one, so bench day is a single run.
"""

import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import isac_probe as probe  # noqa: E402

FS = 2e6
TONE = 100e3
N, P = 64, 1000
START, GOOD = 60, 540
PLAN = {"num_chirps": N, "frame_samples": P, "start_offset_samples": START,
        "good_ramp_samples": GOOD, "sample_rate": FS, "synced": True}


def kit_burst(buf, mode, offset, rng, snr_db=30.0, dead_guard=False):
    """N*P Rx samples of the direct path, as the given branch would play buf.

    mode "burst": buffer read from `offset` at the burst start, contiguous.
    mode "frame": every PRI slot restarts the buffer at `offset`.
    A small beat and a burst-wide random phase stand in for the 1 m path.
    """
    L = len(buf)
    n = np.arange(N * P)
    if mode == "frame":
        idx = (offset + n % P) % L
    else:
        idx = (offset + n) % L
    x = buf[idx] * np.exp(1j * rng.uniform(0, 2 * np.pi))
    x = x * np.exp(2j * np.pi * 300.0 * n / FS)
    if dead_guard:  # no signal after the ramp: only noise in the guard
        x = x * ((n % P) < 600)
    sigma = np.abs(buf).mean() * 10 ** (-snr_db / 20) / np.sqrt(2)
    return x + sigma * (rng.standard_normal(len(x)) + 1j * rng.standard_normal(len(x)))


def measure(iq, fbin):
    slots = probe.burst_slots(iq, N, P)
    return (probe.chirp_values(slots, START, GOOD, fbin),
            probe.phase_trajectory(slots, fbin, GOOD))


def fake_run(mode, offsets, shift=0, e4=False, seed=7, dead_guard=False):
    rng = np.random.default_rng(seed)
    pattern = probe.qpsk_pattern(N)
    tone = probe.test_buffer(FS, TONE, P, np.ones(N))
    buf = probe.test_buffer(FS, TONE, P, pattern, shift=shift)
    first = probe.burst_slots(kit_burst(tone, "burst", 0, rng), N, P)
    fbin = probe.direct_path_bin(first, START, GOOD)
    data = {"plan": PLAN, "pattern": pattern, "fbin": fbin}
    ref = [measure(kit_burst(tone, mode, o, rng, dead_guard=dead_guard), fbin) for o in offsets[:5]]
    data["e5_z"] = np.array([r[0] for r in ref])
    data["e5_traj"] = np.array([r[1] for r in ref])
    runs = [measure(kit_burst(buf, mode, o, rng, dead_guard=dead_guard), fbin) for o in offsets]
    data["e1_z"] = np.array([r[0] for r in runs])
    data["e1_traj"] = np.array([r[1] for r in runs])
    if e4:
        trajs = []
        for frac in probe.SHIFT_FRACTIONS:
            b = probe.test_buffer(FS, TONE, P, pattern, shift=int(frac * P))
            trajs += [measure(kit_burst(b, mode, o, rng), fbin)[1] for o in offsets[:2]]
        data["e4_traj"] = np.array(trajs)
    return data


def test_buffer_segments_and_wrap():
    pat = probe.qpsk_pattern(N)
    b = probe.test_buffer(FS, TONE, P, pat, scale=1.0)
    assert len(b) == N * P
    assert probe.wrap_cycles_ok(FS, TONE, len(b))
    tone = np.exp(2j * np.pi * TONE / FS * np.arange(N * P))
    sym = (b / tone).reshape(N, P)
    np.testing.assert_allclose(sym, np.repeat(pat[:, None], P, axis=1), atol=1e-5)


def test_pattern_names_a_segment_uniquely():
    pat = probe.qpsk_pattern(N)
    for d in (0, 1, 17, N - 1):
        z = np.roll(pat, -d) * np.exp(0.4j)     # chirp m carries pat[(m + d) % N]
        got, sharp, flat = probe.segment_offset(z, pat)
        assert got == d
        assert sharp > 3


def test_branch_a_restart_per_burst():
    data = fake_run("burst", [5 * P] * 6)
    out = probe.analyze(data)
    assert out["q1"].startswith("A")
    assert set(out["offsets"]) == {5}


def test_branch_b_free_running_on_boundaries():
    data = fake_run("burst", [k * P for k in (3, 40, 11, 59, 22, 7)])
    out = probe.analyze(data)
    assert out["q1"].startswith("B/C")
    assert out["offsets"] == [3, 40, 11, 59, 22, 7]
    assert "0 of" in next(l for l in out["lines"] if l.startswith("Q2"))


def test_branch_c_changes_inside_chirps():
    # 3*P + 600: every change lands 400 samples into the slot, in the good samples.
    data = fake_run("burst", [3 * P + 600, 20 * P + 600, 41 * P + 600])
    out = probe.analyze(data)
    q2 = next(l for l in out["lines"] if l.startswith("Q2"))
    n_in, n_all = (int(x) for x in q2.split("->")[1].split()[:3:2])
    assert n_all > 0 and n_in == n_all
    assert any("400 (good)" in l for l in out["lines"])


def test_branch_d_restart_per_frame():
    data = fake_run("frame", [0] * 4)
    assert probe.analyze(data)["q1"].startswith("D")


def test_no_drift_when_p_is_exact():
    data = fake_run("burst", [3 * P + 600, 20 * P + 600])
    q3 = next(l for l in probe.analyze(data)["lines"] if l.startswith("Q3"))
    assert abs(float(q3.split()[3])) < 0.05


def test_e4_reports_each_region():
    data = fake_run("burst", [3 * P, 30 * P], e4=True)
    lines = probe.analyze(data)["lines"]
    for region in ("guard", "settle", "good"):
        assert any(f"change in {region}" in l for l in lines)


def test_save_load_roundtrip(tmp_path):
    data = fake_run("burst", [3 * P] * 3)
    data["e3"] = ["  262144 x ok"]
    path = tmp_path / "run.npz"
    probe.save(data, path)
    back = probe.load(path)
    assert back["plan"] == PLAN
    assert back["e3"] == data["e3"]
    assert probe.analyze(back)["lines"] == probe.analyze(data)["lines"]


def test_dead_guard_is_blind_not_full_of_steps():
    # Changes at 400 (good) are still found; the noise-only guard is masked
    # out instead of reported as hundreds of changes.
    data = fake_run("burst", [3 * P + 600, 20 * P + 600], dead_guard=True)
    lines = probe.analyze(data)["lines"]
    assert any("blind slot positions" in l for l in lines)
    q2 = next(l for l in lines if l.startswith("Q2"))
    n_in, n_all = (int(x) for x in q2.split("->")[1].split()[:3:2])
    assert n_all > 0 and n_in == n_all
