# ISAC I4 — the hardware Tx path

Status, 2026-12-11: **kit-free half done, bench not yet run.** I0–I3
(docs/isac-plan.md) run ISAC end to end in both simulators. I4 makes a kit
transmit the symbols. It starts with bench measurements, because the code
depends on what they find.

- I4.0 probe: `tools/isac_probe.py`, tested against fake kits for every
  branch in `tests/test_isac_probe.py`. Not yet run on a kit.
- I4.1 shared code: done and stub-tested (`tests/test_isac_hw.py`).
  `phaser_isac.tx_burst_buffer`, `chirp_plan(isac=True)` with
  `isac_guard_ms`, `enter_fmcw_mode(isac=...)`, `isac_capability` in
  `probe_fmcw`, and the long-burst refusal. Kits stay gated: ISAC is offered
  only once `phaser_fmcw_radar.ISAC_HW_BRANCH` and `ISAC_TX_MAX_SAMPLES` are
  filled in from the probe's findings.
- Branches A–D: waiting on the bench.

## Where things stand on a kit

`phaser_fmcw_radar.enter_fmcw_mode` today:

- step 3 sets `tx_cyclic_buffer = True` ("required for TDD burst mode");
- step 5 programs the TDD: `frame_length_ms = pri_ms`, `burst_count =
  num_chirps`, three channels with `TDD_ON_RAW`/`TDD_OFF_RAW`, external sync;
  `fire_burst` pulses the Phaser's `burst` GPIO for each frame;
- step 6 loads a **short tone** (`coherent_tone_length`, ~`TX_TONE_SAMPLES`)
  and `sdr.tx()` loops it forever.

A tone is the same at every buffer index, so it never mattered where in the
loop a chirp started. A symbol pattern is not: chirp m transmits whatever
buffer samples are playing while TDD has Tx on. ISAC needs a buffer of
`L = num_chirps * P` samples (P = samples per PRI), each P-sample segment
carrying one symbol. Then the questions are:

| # | Question | Why it matters |
|---|----------|----------------|
| Q1 | Does the Tx DMA free-run, or does a TDD channel restart it at each burst (or each frame)? | Free-running: the offset is random per burst. Restart per burst: fixed, calibrate once. Restart per frame: every chirp gets segment 0 and no symbols get through at all. |
| Q2 | Where does a burst start in the buffer: on a segment boundary (whole-chirp offset, what I0–I3 model), or anywhere (a symbol change inside a chirp)? | Inside a chirp, a symbol change puts a phase step in the beat tone. Per-chirp `strip()` can't remove it, so it would hurt both radar and comms. |
| Q3 | Is P an integer number of samples, and does the TDD frame clock match the baseband sample clock? | A fraction of a sample per PRI makes segment boundaries drift across the burst. 256 chirps × 0.3 samples moves them ~77 samples. |
| Q4 | What is the largest cyclic Tx buffer Pluto firmware v0.39 accepts, and how long does loading it take? | `range_doppler` at 256 chirps is ~10^5–10^6 samples per channel, doubled for the two Tx channels in `_tx_payload`. |
| Q5 | Does the gated-off Tx between chirps leak a symbol change into the next chirp's settle window? | Decides whether symbol changes must sit in the guard time, or anywhere outside `good_ramp_samples` is enough. |

The sizing limit (Q4) and the TDD channel wiring (Q1) are not documented
anywhere this project trusts, so the bench answers both. Nothing below
assumes an answer.

## I4.0 — Bench measurements (on the Pi, no UI)

A script `tools/isac_probe.py` that runs **on the Pi** (like
`tools/bench_fmcw_capture.py`; no laptop-side tool). It enters FMCW through
the normal `enter_fmcw_mode`, swaps in a test Tx buffer, captures raw bursts,
writes a `.npz` plus a one-page summary, and puts everything back through
`exit_fmcw_mode`.

Setup: the Tx horn facing the array about 1 m away, so the direct path is
the strongest return, plus a corner reflector at about 2 m for the radar
checks. `tx_gain` as the preset sets it.

| Exp | Tx buffer | Measured on the direct-path bin | Answers |
|-----|-----------|---------------------------------|---------|
| E1 | `L = N*P`, segment k = tone × q_k, q a seeded random QPSK sequence (90°·k would name a segment only mod 4) | per-chirp phase (which segment each chirp got), over 50 bursts | Q1, Q2 (whole-segment part) |
| E2 | same | phase *within* each chirp: the sample where any step falls, per chirp, per burst | Q2 (inside-chirp), Q3 (drift across the burst) |
| E3 | tone loops of growing L, up to the largest preset ×2 | `tx()` success, load time, Tx underflow messages in `dmesg` | Q4 |
| E4 | segments whose change sits only in the guard time, vs. inside the settle window | phase error in the first good samples | Q5 |
| E5 | plain tone (today's) | the same metrics | baseline: what "no symbols" looks like on this kit |

**Pass criteria to go on to I4.1:**
- E1/E2: the chirp-to-segment map is either fixed per session or found per
  burst to the sample. Either way, the plan below has a branch for it.
- E3: `range_doppler` (256 chirps) fits; anything that doesn't is refused,
  not truncated.
- E5 vs E1: with the right map, the stripped radar matches today's within the
  MTI residual already measured on this kit (phaser-01: still corner 36–48 dB
  down without MTI, ~60 dB with).

The probe results get written into this doc under *Findings* and then decide
the branch below.

## I4.1 — Code, by finding

Shared by every branch:
- `phaser_isac.tx_burst_buffer(symbols, plan, tone_freq, fs, scale)`:
  `L = N*P` complex samples, segment k = coherent tone × s_k, with symbol
  changes only in the guard time if E4 says so. Pure, unit-tested against an
  independent synthesis, like I0.
- `chirp_plan` learns an ISAC constraint: `P = PRI·fs` an integer, and a whole
  number of tone cycles per P (the `chirp_phase_step_deg` check already warns
  about the second). `pri_guard_ms` gets nudged to satisfy both, and the plan
  says so; if it can't, the plan refuses.
- `enter_fmcw_mode(..., isac=None)`: step 6 loads the burst buffer instead of
  the tone. On any failure the plain tone goes back (unwound by
  `exit_fmcw_mode`, like every other step).
- `probe_fmcw` gains an `isac` check (buffer size from E3, firmware). The
  backend offers `isac_modes` on a kit only when that check passes, which
  replaces the current "simulator only" refusal in `_isac_for`.
- The long-burst Save Capture path (`_capture_long_burst`) refuses ISAC when
  its burst buffer would exceed the E3 limit, instead of truncating.

Then, depending on what E1/E2 find:

- **A. Restarts per burst, on a segment boundary.** The offset is a constant.
  It gets measured once per enter, the way calibration already reads the 0 m
  beat, and pinned. `find_offset` still runs as a check, and a disagreement
  is reported in the frame.
- **B. Free-running, but chirps land on segment boundaries.** This is exactly
  what I0–I3 model: a whole-chirp offset, random per burst, found every
  frame. No new DSP.
- **C. Free-running, with symbol changes inside chirps.** Per-chirp strip is
  not enough. Add `strip_samples()`: find the burst's start in the buffer to
  the sample (correlate the known Tx sequence on the direct path), rebuild
  the exact transmitted phase of every sample, and remove it sample by
  sample. Comms decodes each chirp from its longer segment. The simulators
  then need a sub-chirp offset: `SimSDR.set_isac(offset_samples=...)`, the JS
  mirror, and parity cases for it, before any of this ships.
- **D. Restarts per frame.** Per-chirp symbols can't go through the Tx DMA
  this way. Stop and re-plan: the options are a TDD channel setup that
  restarts per burst, or writing the symbol through a different control
  (e.g. the ADAR1000 Tx phase per chirp, which the Phaser's Tx path may not
  allow). This branch comes back to you before any code.

Tests: `tests/test_fmcw_hw.py`-style stub tests for the new step 6 (buffer
contents, length, unwinding on failure), the plan constraint, and the
capability gate. Plus a `tests/hardware/` test, run on a kit, that does
E1 + decode and asserts BER 0 and offset stability.

## I4.2 — Bench validation, end to end

On phaser-01 or another kit, with `PHASER_REF=<branch>` through `install.sh`
(the only deployment path):
1. Comms: BER 0 over 1,000 bursts on the direct path; EVM vs `tx_gain` in
   5 dB steps down to where errors start: the kit's link margin.
2. Radar: corner reflector range-Doppler with ISAC on vs off, MTI on and off.
   Peak range and velocity the same, and the MTI residual within 1 dB.
3. A moving target (hand or walker): decoded from `isac_range` at the
   target, as the simulator already shows. This is the ISAC demo itself.
4. Timing: frame rate with ISAC on vs off (the bigger Tx buffer and the
   per-frame decode), against the ~5 fps `range_doppler` budget.

Results go into this doc. Then ISAC is offered on kits that pass the probe.

## Not in I4

- QPSK and free-text payloads (next after I4; QPSK uses the preamble sign
  anchor, see docs/isac-plan.md *I3 findings*).
- A second receiver (second Pluto or kit).
- The public GitHub Pages demo: ISAC stays off it (docs/isac-plan.md, I3).

## Needs from you before I4.0

1. A kit and bench time: which one (phaser-01?), with a Tx horn and a corner
   reflector set up as above.
2. OK for the probe to run on the Pi while the service is stopped. It takes
   the SDR exclusively, the same way calibration does.
