# ISAC — joint radar/comms on the FMCW chirp

Status, 2026-12-11:
- **Decisions made** (see *Decisions* at the end).
- **I0 is done**: `phaser_isac.py`, `tests/test_isac_dsp.py`.
- **I1 is done**: `SimSDR.set_isac()`, `tests/test_isac_sim.py`.
- **I2 is done**: `phaser_headless.py` (`isac`, `isac_range`), `tests/test_isac_headless.py`.
- **I3 is done**: `frontend-radar/src/sim/isac.js`, `frontend-radar/src/isac-panel.js`,
  parity cases; kept out of the GitHub Pages build.
- **I4 (hardware) is planned** in `docs/isac-i4-plan.md`: bench measurements
  first, then code by what they find.

## Idea

Embed data in the FMCW burst by giving each chirp a phase symbol
`s_m = exp(j*phi_m)` on the Pluto baseband tone (option 2 of the three we
discussed: time-division and OFDM radar were the others). The ADF4159 still
sweeps the LO, so range resolution is unchanged.

- **Radar** knows the symbols it sent. After dechirp, chirp `m` of every echo
  carries `s_m`; multiplying slow-time by `conj(s_m)` before the Doppler FFT
  ("symbol strip") gives back today's range-Doppler map exactly.
- **Comms** reads `phi_m` from the phase of one range bin across chirps. On a
  single kit that bin is the direct TX-horn -> array path, and steering the
  beam at the horn raises SNR — the ISAC demo.
- **Rate** is one symbol per chirp: `(num_chirps - P) * bits_per_symbol`
  per burst, P = preamble length. About 2–4 kbps at current PRIs. Teaching
  demo, not throughput.

Echo delay (≈200 ns at 30 m) is tiny against the ramp (hundreds of µs), so a
symbol boundary corrupts a negligible slice of each chirp. The sim ignores it;
I4 must confirm it on the bench.

## Physics in the simulator

`SimSDR._synthesize_fmcw` already builds `chirps[m, n]` with a slow-time
Doppler term. ISAC is one more slow-time factor:

```
chirps[m, :] *= s[(m + offset) % num_chirps]
```

`offset` models the unknown alignment between the TX cyclic buffer and the
TDD chirp boundaries (the real hardware risk, see I4). The scene path
(`_synthesize_fmcw_scene`) gets the same factor. The direct-path leakage
target is what the comms decoder reads.

## Phases

### I0 — DSP module (`phaser_isac.py`, root)

Pure functions, no hardware, no sim. Root because the backend imports it by
bare name; it joins `BACKEND_FILES` in `install.sh` in I2, when the backend
first imports it.

- `symbols(bits, mod)` / `bits_from_symbols(...)`: BPSK, QPSK, DBPSK.
- `burst_phases(payload, num_chirps, mod, preamble)`: the `s_m` vector; the
  first P chirps are a known preamble (Barker-13 phases, so an offset is
  detectable, which a single pilot chirp is not).
- `find_offset(slow_time, preamble)`: circular correlation across slow time.
- `strip(matrix, s, offset)`: the radar-side `conj(s_m)` multiply.
- `decode(matrix, range_bin, s_ref, offset)` -> symbols, EVM, BER.

Tests (`tests/test_isac_dsp.py`): round-trip bits at high SNR (BER 0);
EVM tracks injected noise; `find_offset` recovers every offset; stripping
with the right offset reproduces the plain range-Doppler map within float
tolerance; a wrong offset visibly smears Doppler (the failure we must be able
to see).

### I1 — Simulator

- `SimSDR.set_isac(symbols, offset)`, or `set_fmcw_mode(..., isac={...})`,
  stores the phase vector and offset; a symbol count that no longer matches
  `num_chirps` is refused at synthesis rather than silently wrapped.
- Apply `s_m` in both FMCW synthesis paths.
- Constants that move go through `tools/gen_sim_constants.py`.

Tests (`tests/test_isac_sim.py`): a static target's range-Doppler with ISAC
on + strip equals ISAC off; the leakage bin decodes the payload; a random
offset is found and corrected.

### I2 — Backend, `--sim` only

- FMCW params gain `isac` (`off` or `dbpsk`) and `isac_range` (m; unset =
  the strongest range bin, on one kit the Tx->Rx direct path). The payload
  is PRBS-9 for now; free text comes with QPSK later.
- **Simulator only.** On a kit `isac` is refused before any hardware is
  touched, until I4 gives it a Tx path; so are single-chirp presets.
- Each enter puts the symbols at a random offset in the sim, as nothing
  locks the kit's Tx buffer to the chirps; the frame must find it.
- These rebuild the TX buffer, so they are **not** `_FMCW_WRITE_KEYS`; they
  re-enter FMCW mode like the other plan-changing keys. `isac_range` is a
  live key.
- Frame processing: `find_offset` -> `strip` -> existing `range_doppler_map`;
  comms decode in parallel. Frame payload adds `isac: {mod, range, offset,
  lock_ratio, bits_per_burst, rate_bps, ber, bit_errors, evm_db, rotation,
  constellation}` (constellation thinned to at most 128 points).
- Existing tests in `test_fmcw_radar_headless.py` must pass untouched with
  ISAC off.

### I3 — Frontend + JS mirror

- Mirror I0/I1 in `frontend-radar/src/sim/` (the radar simulator, not
  `frontend/src/sim/`).
- Add ISAC cases to `CASES` and `SCENE_CASES` in
  `tests/test_radar_sim_parity.py`: each modulation, a nonzero offset, ISAC
  off. A knob without a case is untested on the JS side.
- `frontend-radar/` panel: modulation select, constellation plot,
  EVM/BER/offset readouts. Plotly, vendored as today.
- **As built:** the panel injects its own rows, Comms tab and styles, so
  `index.html` and `style.css` carry none of it. `main.js` and the browser
  engine use it only behind `ISAC_BUILD = import.meta.env?.VITE_TRANSPORT
  !== 'sim'`, which Vite folds to `false` in the Pages build; Rollup then
  drops `isac.js` and `isac-panel.js`. Under node (the parity tests) the
  constant is true. `deploy-pages.yml` fails if "isac" appears anywhere in
  `dist-pages/` outside the vendored Plotly.
- **Not on the public website** (decided 2026-12-11). The Pages demo builds
  `frontend-radar/` too (`deploy-pages.yml`, as `radar/`), so the ISAC panel
  and its controls must stay out of the `VITE_TRANSPORT=sim` Pages build,
  with a check in that workflow that fails if they appear. The Pi build and
  `?sim=1` on the Pi keep them.

### I4 — Hardware (separate plan before code)

**Planned in `docs/isac-i4-plan.md`** (bench measurements first, then code by
what they find). The questions below are its starting point.

Today `enter_fmcw_mode` loops one short tone (`tx_cyclic_buffer = True`), and
TDD gates it into chirps. ISAC needs the cyclic buffer to hold the whole
burst, `num_chirps * frame_samples` samples, with the symbol phases on each
chirp's segment. Questions to answer on the bench:

1. Largest cyclic TX buffer the Pluto (fw v0.39) accepts at our sample rates.
2. Is `PRI * fs` an integer at every preset? If not, the buffer drifts against
   TDD and the offset walks across bursts.
3. Is the buffer-to-TDD offset stable per session (calibrate once) or per
   burst (preamble every burst, as planned)?
4. Do symbol transitions during the TDD off-time leak into the next chirp?

## Out of scope for now

- Second Pluto as a narrowband comms receiver (it would see a short pulse
  per chirp as the sweep crosses its band; phase of that pulse = symbol).
- Coding/FEC, framing beyond one payload per burst, throughput tuning.

## I0 findings

- **The burst wrap.** Received chirps 0..N-1 are adjacent in time, but the
  transmitted sequence wraps somewhere inside them, so one sequence pair has
  no measured differential. Decoding in received order and anchoring the
  sign on the preamble recovers that bit too. Derotating Doppler across the
  whole burst instead accumulates the rotation estimate's error over ~N
  chirps and gets it wrong (`test_wrap_bit_decoded_under_noise`).
- **Preamble-only lock is unreliable at 256 chirps.** 12 differential
  Barker pairs false-lock on a PRBS-9 stretch, at a peak ratio (~1.02) that
  true locks also reach. Fine at 64 and 128. The radar side correlates
  against the whole known burst and always locks, and on one kit the comms
  decoder reuses that offset. A separate receiver (out of scope) needs a
  longer preamble or a scrambled payload. Pinned as a strict xfail.

## I3 findings

- The preamble's sign anchor in `decode()` does not change DBPSK bits: each
  bit compares two chirps, so a global sign cancels. It is kept for the
  coherent modulations (QPSK) to come, and mutating it in the JS port
  changes no test, correctly.

## Decisions

Made 2026-12-08:
1. **Modulation:** DBPSK first; QPSK later.
2. **Payload:** PRBS-9 known sequence, so BER is measurable; free text later.
3. **Preamble:** Barker-13.
4. **UI home:** wherever it fits; planned as `frontend-radar/` (I3).
