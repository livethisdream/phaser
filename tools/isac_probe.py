#!/usr/bin/env python3
"""ISAC I4.0 bench probe: how a symbol-per-chirp Tx buffer lands on a kit.

docs/isac-i4-plan.md asks five questions the code in I4.1 depends on:

  Q1  Does the Tx DMA free-run, or does the TDD restart it per burst or
      per frame (PRI)?
  Q2  Does a burst start on a segment boundary, or can a symbol change
      fall inside a chirp?
  Q3  Do segment boundaries drift across a burst (P not an integer, or the
      TDD clock not the baseband clock)?
  Q4  What is the largest cyclic Tx buffer the Pluto accepts, and how long
      does it take to load?
  Q5  Does a symbol change in the guard time or the settle window leak into
      the first good samples of the chirp?

This runs ON the Pi, against the installed backend, with the service
stopped (it takes the SDR the same way calibration does):

    sudo systemctl stop phaser-headless
    cd /home/analog/pyadi-iio/examples/phaser
    python3 /path/to/isac_probe.py            # writes isac_probe_<time>.npz
    sudo systemctl start phaser-headless

Setup: the Tx horn facing the array about 1 m away, so the direct path is
the strongest return; a corner reflector at about 2 m.

It enters FMCW through PhaserHeadless itself (same probe, ramp, TDD and
buffer sizing as the service), with prefetch off so every capture is the
burst it just fired. Then it swaps the Tx buffer per experiment:

  E5  the plain tone, as today: the baseline, and the reference phase
      trajectory every other experiment is compared against
  E1  L = N*P samples, segment k = tone * q_k with q a seeded random QPSK
      sequence. Unlike the plan's 90deg*k ramp, which only names a segment
      mod 4, a random sequence names it uniquely: per burst, the whole-chirp
      offset D (chirp m got segment (m + D) % N) and how sharp the match is
  E2  same captures as E1, read inside each PRI: where in the slot every
      symbol change lands, to the window, and whether that drifts
  E4  E1's buffer with every segment boundary shifted by a fraction of P,
      so changes land in the guard, the settle window and the good samples:
      the phase error in the first good window against where the change was
  E3  tone buffers of growing length, up to twice the largest ISAC burst any
      preset needs: does tx() succeed, how long it takes, is the tone there

It changes nothing on the kit: exit_fmcw_mode unwinds everything, as the
service does. Raw IQ for the first --keep-raw bursts of each experiment goes
in the .npz with the per-chirp numbers, so the analysis can be redone on a
laptop (`--analyze FILE`, no hardware).
"""

import argparse
import os
import subprocess
import sys
import time

import numpy as np

INSTALL_DIR = "/home/analog/pyadi-iio/examples/phaser"
TX_SCALE = 0.9 * 2 ** 14
SEED = 553                      # the QPSK test pattern; fixed so runs compare
WINDOWS_PER_SLOT = 40           # phase-trajectory windows per PRI
STEP_THRESH_DEG = 45.0          # a QPSK change is 90 or 180 deg
SHIFT_FRACTIONS = (0.0, 0.125, 0.25, 0.375, 0.5, 0.625, 0.75, 0.875)


# ---------------------------------------------------------------------------
# Pure part: buffers and analysis. No hardware; tests/test_isac_probe.py.
# ---------------------------------------------------------------------------

def qpsk_pattern(n, seed=SEED):
    """n unit QPSK symbols, seeded. Random, so one segment index fits."""
    k = np.random.default_rng(seed).integers(0, 4, int(n))
    return np.exp(1j * np.pi / 2 * k)


def test_buffer(fs, tone_freq, seg_len, pattern, shift=0, scale=TX_SCALE):
    """L = len(pattern) * seg_len samples: a phase-continuous tone, with
    segment k (boundaries at k*seg_len + shift) multiplied by pattern[k].

    The tone runs on across segment boundaries, so the only phase step at a
    boundary is the symbol's. The buffer wraps cleanly when the tone has a
    whole number of cycles in L (wrap_cycles_ok says whether it does).
    """
    n_seg = len(pattern)
    L = n_seg * int(seg_len)
    n = np.arange(L)
    tone = np.exp(2j * np.pi * float(tone_freq) / float(fs) * n)
    seg = ((n - int(shift)) // int(seg_len)) % n_seg
    return (scale * tone * np.asarray(pattern)[seg]).astype(np.complex64)


def wrap_cycles_ok(fs, tone_freq, length):
    cycles = float(tone_freq) * int(length) / float(fs)
    return abs(cycles - round(cycles)) < 1e-6


def burst_slots(iq, n_chirps, seg_len):
    """The first n_chirps whole PRI slots of a synced capture: (N, P)."""
    iq = np.asarray(iq)
    need = int(n_chirps) * int(seg_len)
    if len(iq) < need:
        raise ValueError(f"capture of {len(iq)} samples is shorter than {need}")
    return iq[:need].reshape(int(n_chirps), int(seg_len))


def direct_path_bin(slots, start, good):
    """Range-FFT bin of the strongest return, over all chirps' good samples."""
    g = slots[:, start:start + good]
    mag = np.abs(np.fft.fft(g, axis=1)).mean(axis=0)
    mag[0] = 0.0  # DC: Rx LO leakage, never the direct path
    return int(np.argmax(mag[: good // 2]))


def chirp_values(slots, start, good, fbin):
    """Per-chirp complex value at range bin fbin (good samples only)."""
    g = slots[:, start:start + good]
    k = np.exp(-2j * np.pi * fbin * np.arange(good) / good)
    return g @ k / good


def segment_offset(z, pattern, ref=None):
    """Whole-chirp offset D: chirp m carries pattern[(m + D) % N].

    `ref` is the same chirps' values with the plain tone (E5, averaged over
    bursts): dividing by it removes the chirp-to-chirp tone walk and any
    per-chirp gain, leaving one common phase per burst.

    Returns (D, sharpness, flat): sharpness is the correlation peak over the
    best other lag (>~3 is a clean lock, ~1 is no pattern); flat is
    |mean(unit z)|, near 1 when every chirp got the same segment (a restart
    per frame, Q1's worst case).
    """
    z = np.asarray(z, dtype=complex)
    if ref is not None:
        z = z * np.conj(ref) / np.maximum(np.abs(ref), 1e-12)
    u = z / np.maximum(np.abs(z), 1e-12)
    p = np.asarray(pattern)
    # c[D] = sum_m u[m] conj(p[(m + D) % N]): FFT circular cross-correlation.
    c = np.abs(np.fft.ifft(np.conj(np.fft.fft(u)) * np.fft.fft(p)))
    d = int(np.argmax(c))
    rest = np.delete(c, d)
    sharp = float(c[d] / max(rest.max(), 1e-12))
    flat = float(np.abs(u.mean()))
    return d, sharp, flat


def phase_trajectory(slots, fbin, good, windows=WINDOWS_PER_SLOT):
    """Complex mean of each window after mixing the direct-path bin to DC.

    Runs over whole slots, guard and settle included, so a symbol change is
    seen wherever it falls. Returns (N, windows).
    """
    n, p = slots.shape
    w = p // windows
    mix = np.exp(-2j * np.pi * fbin * np.arange(p) / good)
    x = (slots * mix)[:, : w * windows].reshape(n, windows, w)
    return x.mean(axis=2)


def window_jumps(traj):
    """Phase change (deg) from each window to the next, across slot edges
    too: (N*W - 1,) for the burst as one stream."""
    t = np.asarray(traj).reshape(-1)
    return np.degrees(np.angle(t[1:] * np.conj(t[:-1])))


def symbol_steps(traj, ref_jumps, thresh=STEP_THRESH_DEG, blind=None):
    """Where symbol changes land. Returns window indices into the burst
    stream (window i means between window i and i+1) and the jump sizes.

    `ref_jumps` is window_jumps of the plain tone, averaged: the ramp's own
    phase behavior, which is the same every burst, comes out with it.
    `blind` (W,) bool marks slot positions where even the plain tone jumps
    (no signal in the guard, flyback): changes there can't be seen.
    """
    j = window_jumps(traj)
    resid = (j - ref_jumps + 180.0) % 360.0 - 180.0
    hit = np.abs(resid) > thresh
    if blind is not None:
        w = np.asarray(traj).shape[-1]
        hit &= ~np.asarray(blind)[(np.arange(len(j)) + 1) % w]
    idx = np.flatnonzero(hit)
    return idx, resid[idx]


def mean_jumps(trajs):
    """Average window_jumps over bursts, as a phasor (so +-180 doesn't cancel)."""
    acc = 0
    for t in trajs:
        acc = acc + np.exp(1j * np.radians(window_jumps(t)))
    return np.degrees(np.angle(acc))


def blind_windows(ref_trajs, ref_jumps, thresh=STEP_THRESH_DEG, rate=0.05):
    """Slot positions where the plain tone itself shows a step in more than
    `rate` of chirps: no signal there, or the ramp's flyback."""
    ref_trajs = np.asarray(ref_trajs)
    w = ref_trajs.shape[-1]
    hits = np.zeros(w)
    total = 0
    for t in ref_trajs:
        idx, _ = symbol_steps(t, ref_jumps, thresh)
        np.add.at(hits, (idx + 1) % w, 1)
        total += t.shape[0]
    return hits / max(total, 1) > rate


def step_slot_positions(idx, windows, win_len):
    """Window-boundary index -> (chirp, sample within the slot)."""
    b = np.asarray(idx) + 1             # the change sits before window b
    return b // windows, (b % windows) * win_len


def drift_per_chirp(chirps, pos, seg_len):
    """Slope of step position (samples) vs chirp, unwrapped around P."""
    if len(chirps) < 3:
        return None
    pos = np.asarray(pos, dtype=float)
    ang = np.unwrap(2 * np.pi * pos / seg_len)
    slope = np.polyfit(np.asarray(chirps, dtype=float), ang, 1)[0]
    return float(slope * seg_len / (2 * np.pi))


def first_good_error(traj, ref_traj, start, win_len, good):
    """Per chirp: phase of the first good window relative to the middle of
    the good samples, minus the plain tone's. Large when a change in the
    settle window (or inside the good samples) leaks forward."""
    w0 = int(np.ceil(start / win_len))
    wm = int((start + good // 2) // win_len)
    def rel(t):
        return np.angle(t[:, w0] * np.conj(t[:, wm]))
    e = rel(traj) - rel(ref_traj)
    return np.degrees((e + np.pi) % (2 * np.pi) - np.pi)


def region_of(pos, plan):
    """Which part of the PRI slot sample `pos` is in."""
    start = int(plan["start_offset_samples"])
    good = int(plan["good_ramp_samples"])
    if pos < start:
        return "settle"
    if pos < start + good:
        return "good"
    return "guard"


def analyze(data):
    """Everything the summary prints, from the arrays the run saved."""
    plan = data["plan"]
    N, P = int(plan["num_chirps"]), int(plan["frame_samples"])
    start, good = int(plan["start_offset_samples"]), int(plan["good_ramp_samples"])
    W = WINDOWS_PER_SLOT
    wl = P // W
    out = {"lines": []}
    say = out["lines"].append

    ref_z = data["e5_z"].mean(axis=0)
    ref_traj = data["e5_traj"].mean(axis=0)
    ref_j = mean_jumps(data["e5_traj"])
    base_steps = [len(symbol_steps(t, ref_j)[0]) for t in data["e5_traj"]]
    say(f"E5 plain tone: {len(data['e5_z'])} bursts, direct path at bin {int(data['fbin'])}, "
        f"|z| {np.abs(data['e5_z']).mean():.0f}; false steps per burst "
        f"{np.median(base_steps):.0f} (median), {max(base_steps)} max")
    blind = blind_windows(data["e5_traj"], ref_j)
    if blind.any():
        say(f"   blind slot positions (plain tone jumps there too, changes can't be seen): "
            f"{blind.sum()} of {W}, samples {[int(i * wl) for i in np.flatnonzero(blind)][:12]}")

    # Q1 / E1: whole-chirp offset per burst.
    offs = [segment_offset(z, data["pattern"], ref_z) for z in data["e1_z"]]
    ds = [o[0] for o in offs]
    sharp = [o[1] for o in offs]
    flat = [o[2] for o in offs]
    out["offsets"] = ds
    say(f"E1 offsets D over {len(ds)} bursts: {sorted(set(ds))[:12]}"
        f"{' ...' if len(set(ds)) > 12 else ''}; lock sharpness median {np.median(sharp):.1f}, "
        f"min {min(sharp):.1f}; flatness median {np.median(flat):.2f}")
    if np.median(sharp) < 2.0 and np.median(flat) > 0.8:
        verdict = "D: every chirp sees the same segment -- a restart per frame"
    elif np.median(sharp) < 2.0:
        verdict = "no lock: the pattern is not getting through (check the direct path)"
    elif len(set(ds)) == 1:
        verdict = "A: one offset every burst -- the TDD restarts the Tx DMA per burst"
    else:
        verdict = "B/C: the offset changes per burst -- the Tx DMA free-runs"
    out["q1"] = verdict
    say(f"Q1 -> {verdict}")

    # Q2 / Q3 / E2: where the changes land inside the slot.
    all_pos, drifts, per_burst = [], [], []
    for t in data["e1_traj"]:
        idx, _ = symbol_steps(t, ref_j, blind=blind)
        ch, pos = step_slot_positions(idx, W, wl)
        all_pos.extend(pos.tolist())
        d = drift_per_chirp(ch, pos, P)
        if d is not None:
            drifts.append(d)
        if len(pos):
            vals, cnt = np.unique(pos, return_counts=True)
            per_burst.append(int(vals[np.argmax(cnt)]))
    if all_pos:
        vals, cnt = np.unique(all_pos, return_counts=True)
        top = sorted(zip(cnt, vals), reverse=True)[:5]
        say("E2 step positions in the slot (sample: count): "
            + ", ".join(f"{int(v)} ({region_of(v, plan)}): {int(c)}" for c, v in top))
        say(f"   per-burst modal position: {per_burst[:20]}"
            f"{' ...' if len(per_burst) > 20 else ''}")
        in_good = sum(region_of(p, plan) == "good" for p in all_pos)
        say(f"Q2 -> {in_good} of {len(all_pos)} changes inside the good samples "
            f"(resolution {wl} samples; position 0 is a segment boundary)")
    else:
        say("Q2 -> no symbol changes found (see Q1)")
    if drifts:
        say(f"Q3 -> drift {np.median(drifts):+.3f} samples/chirp (median over bursts), "
            f"{np.median(drifts) * (N - 1):+.1f} across the burst")

    # Q5 / E4.
    if "e4_traj" in data and len(data["e4_traj"]):
        rows = {}
        for t in data["e4_traj"]:
            idx, _ = symbol_steps(t, ref_j, blind=blind)
            ch, pos = step_slot_positions(idx, W, wl)
            err = first_good_error(t, ref_traj, start, wl, good)
            for c, p in zip(ch, pos):
                if c < N:
                    rows.setdefault(region_of(p, plan), []).append(abs(err[c]))
        clean = np.abs(np.concatenate(
            [first_good_error(t, ref_traj, start, wl, good) for t in data["e5_traj"]]))
        say(f"E4 first-good-window phase error, plain tone: {np.median(clean):.1f} deg median")
        for region in ("guard", "settle", "good"):
            if region in rows:
                say(f"   change in {region:<6}: {np.median(rows[region]):6.1f} deg median, "
                    f"{np.percentile(rows[region], 95):6.1f} p95 over {len(rows[region])} chirps")

    # Q4 / E3.
    if "e3" in data:
        say("E3 Tx buffer sizes (samples per channel):")
        for row in data["e3"]:
            say("   " + row)
    return out


# ---------------------------------------------------------------------------
# Hardware part.
# ---------------------------------------------------------------------------

def dmesg_tail():
    try:
        return subprocess.run(["dmesg"], capture_output=True, text=True, timeout=5).stdout.splitlines()
    except Exception:  # noqa: BLE001 -- dmesg may need root; then we just don't know
        return None


def isac_lengths(dsp, fs_now):
    """Burst buffer length L = N * P for every multi-chirp preset."""
    out = {}
    for name, preset in dsp.FMCW_PRESETS.items():
        cfg = dsp.fmcw_config({}, preset=name)
        if int(cfg.get("num_chirps", 1)) < 2:
            continue
        try:
            plan = dsp.chirp_plan(cfg, dsp.RAMP_SYNCED, float(cfg["ramp_time"]) * 1e6)
        except ValueError:
            continue
        out[name] = plan["num_chirps"] * plan["frame_samples"]
    return out


class Probe:
    def __init__(self, h, keep_raw):
        import phaser_fmcw_radar as fr
        self.fr = fr
        self.h = h
        self.sdr, self.hw, self.plan, self.cfg = h.sdr, h.fmcw_hw, h.fmcw_plan, h.fmcw_cfg
        self.keep_raw = keep_raw
        self.fs = float(self.plan["sample_rate"])
        self.tone = float(self.cfg["signal_freq"])
        self.N = int(self.plan["num_chirps"])
        self.P = int(self.plan["frame_samples"])
        self.start = int(self.plan["start_offset_samples"])
        self.good = int(self.plan["good_ramp_samples"])
        self.raw = {}

    def load(self, iq):
        try:
            self.sdr.tx_destroy_buffer()
        except Exception:  # noqa: BLE001
            pass
        t0 = time.perf_counter()
        self.sdr.tx(self.fr._tx_payload(self.sdr, iq))
        dt = time.perf_counter() - t0
        self.burst()  # throw one away: it may straddle the swap
        return dt

    def burst(self):
        self.fr.fire_burst(self.hw)
        return np.asarray(self.fr.read_summed(self.sdr, raw=self.plan.get("raw_read", False)))

    def run(self, tag, n_bursts, fbin):
        zs, trajs = [], []
        for i in range(n_bursts):
            iq = self.burst()
            slots = burst_slots(iq, self.N, self.P)
            if i < self.keep_raw:
                self.raw.setdefault(tag, []).append(iq[: self.N * self.P].astype(np.complex64))
            zs.append(chirp_values(slots, self.start, self.good, fbin))
            trajs.append(phase_trajectory(slots, fbin, self.good))
        return np.array(zs), np.array(trajs)

    def plain_tone(self, length):
        import phaser_radar_dsp as dsp
        n = dsp.coherent_tone_length(self.fs, self.tone, length) or length
        return dsp.build_iq_tone(self.fs, n, self.tone, scale=TX_SCALE)


def run_hardware(args):
    os.chdir(args.dir)
    sys.path.insert(0, args.dir)
    import phaser_headless  # noqa: E402 -- needs the install dir on the path
    import phaser_radar_dsp as dsp

    h = phaser_headless.PhaserHeadless(pub_port=15555, rep_port=15556, sim_mode=args.sim)
    data = {}
    try:
        resp = h.start_fmcw_radar({"preset": args.preset, "prefetch": False})
        if resp.get("status") != "ok":
            sys.exit(f"could not enter FMCW: {resp.get('message')}")
        p = Probe(h, args.keep_raw)
        if not h.fmcw_plan.get("synced") or p.N < 2:
            sys.exit("the probe needs a synced, multi-chirp preset")
        L = p.N * p.P
        print(f"\n{args.preset}: N={p.N} chirps, P={p.P} samples/PRI "
              f"(PRI {h.fmcw_plan['pri_ms']} ms x {p.fs / 1e6:g} MS/s = "
              f"{h.fmcw_plan['pri_ms'] * p.fs / 1e3:.4f}), settle {p.start}, good {p.good}, "
              f"tone {p.tone:g} Hz, L={L}, raw read {h.fmcw_plan.get('raw_read')}")
        if not wrap_cycles_ok(p.fs, p.tone, L):
            print("  warning: the tone is not a whole number of cycles in L; "
                  "the buffer wrap adds a phase step of its own")
        data["plan"] = {k: v for k, v in h.fmcw_plan.items()
                        if isinstance(v, (int, float, bool, str)) or v is None}
        data["pattern"] = qpsk_pattern(p.N)

        # E5 first: it finds the direct-path bin and is everyone's reference.
        print("E5 plain tone ...")
        p.load(p.plain_tone(dsp.TX_TONE_SAMPLES if hasattr(dsp, "TX_TONE_SAMPLES") else 2 ** 18))
        slots = burst_slots(p.burst(), p.N, p.P)
        fbin = direct_path_bin(slots, p.start, p.good)
        data["fbin"] = fbin
        data["e5_z"], data["e5_traj"] = p.run("e5", args.bursts_ref, fbin)

        print("E1/E2 QPSK segments ...")
        load_s = p.load(test_buffer(p.fs, p.tone, p.P, data["pattern"]))
        print(f"  loaded {L} samples in {load_s * 1e3:.0f} ms")
        data["e1_z"], data["e1_traj"] = p.run("e1", args.bursts, fbin)

        print("E4 shifted boundaries ...")
        e4 = []
        for frac in SHIFT_FRACTIONS:
            p.load(test_buffer(p.fs, p.tone, p.P, data["pattern"], shift=int(frac * p.P)))
            e4.append(p.run(f"e4_{frac:g}", args.bursts_e4, fbin)[1])
        data["e4_traj"] = np.concatenate(e4)
        data["e4_shifts"] = np.repeat([int(f * p.P) for f in SHIFT_FRACTIONS], args.bursts_e4)

        if not args.skip_e3:
            print("E3 buffer sizes ...")
            data["e3"] = run_e3(p, dsp, fbin, args.max_len)

        # Leave the service's own tone loaded; exit_fmcw_mode destroys it anyway.
        p.load(p.plain_tone(2 ** 18))
        for tag, bursts in p.raw.items():
            data[f"raw_{tag}"] = np.array(bursts)
    finally:
        try:
            h.stop_fmcw_radar()
        finally:
            h.stop()
    return data


def run_e3(p, dsp, fbin, max_len):
    rows = []
    lengths = isac_lengths(dsp, p.fs)
    biggest = max(lengths.values()) if lengths else 2 ** 20
    targets = sorted({2 ** 18, *lengths.values(), 2 * biggest, *([max_len] if max_len else [])})
    ref = None
    for L in targets:
        before = dmesg_tail()
        who = ", ".join(k for k, v in lengths.items() if v == L) or ("2x largest" if L == 2 * biggest else "")
        try:
            dt = p.load(p.plain_tone(L))
        except Exception as e:  # noqa: BLE001 -- the answer is "this size fails"
            rows.append(f"{L:>9} {who:<28} FAILED: {e}")
            print("  " + rows[-1])
            break
        slots = burst_slots(p.burst(), p.N, p.P)
        mag = float(np.abs(chirp_values(slots, p.start, p.good, fbin)).mean())
        ref = ref or mag
        after = dmesg_tail()
        new = [] if before is None or after is None else after[len(before):]
        noisy = [x for x in new if "underflow" in x.lower() or "dma" in x.lower() or "error" in x.lower()]
        rows.append(f"{L:>9} {who:<28} ok, {dt * 1e3:6.0f} ms, direct path {20 * np.log10(mag / ref):+5.1f} dB"
                    + (f", dmesg: {noisy[-1].strip()}" if noisy else "")
                    + ("" if after is not None else ", dmesg unreadable"))
        print("  " + rows[-1])
    return rows


def save(data, path):
    flat = {}
    for k, v in data.items():
        if k == "plan":
            for pk, pv in v.items():
                flat[f"plan__{pk}"] = np.asarray(pv if pv is not None else np.nan)
        elif k == "e3":
            flat["e3"] = np.array(v, dtype=str)
        else:
            flat[k] = np.asarray(v)
    np.savez_compressed(path, **flat)


def load(path):
    f = np.load(path, allow_pickle=False)
    data = {"plan": {}}
    for k in f.files:
        if k.startswith("plan__"):
            data["plan"][k[6:]] = f[k].item()
        elif k == "e3":
            data["e3"] = [str(x) for x in f[k]]
        else:
            data[k] = f[k]
    return data


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dir", default=INSTALL_DIR, help="installed backend (default: %(default)s)")
    ap.add_argument("--preset", default="range_doppler")
    ap.add_argument("--bursts", type=int, default=50, help="E1/E2 bursts (default %(default)s)")
    ap.add_argument("--bursts-ref", type=int, default=20, help="E5 bursts (default %(default)s)")
    ap.add_argument("--bursts-e4", type=int, default=4, help="E4 bursts per shift (default %(default)s)")
    ap.add_argument("--keep-raw", type=int, default=2, help="raw bursts saved per experiment")
    ap.add_argument("--max-len", type=int, default=0, help="also try this Tx length in E3")
    ap.add_argument("--skip-e3", action="store_true", help="don't grow the Tx buffer")
    ap.add_argument("--sim", action="store_true", help="run against --sim (plumbing check only)")
    ap.add_argument("--out", default=None, help="output .npz (default isac_probe_<time>.npz)")
    ap.add_argument("--analyze", metavar="NPZ", help="re-analyze a saved run; no hardware")
    args = ap.parse_args()

    if args.analyze:
        data = load(args.analyze)
    else:
        out = os.path.abspath(args.out or time.strftime("isac_probe_%Y%m%d_%H%M%S.npz"))
        data = run_hardware(args)
        save(data, out)
        print(f"\nsaved {out}")
    print("\n" + "\n".join(analyze(data)["lines"]))


if __name__ == "__main__":
    main()
