"""Physics-based hardware stubs for --sim mode in phaser_headless.py.

The stubs mimic just enough of adi.one_bit_adc_dac / adi.adar1000_array /
adi.ad9361 for phaser_headless.py to run with no Phaser attached. The SDR
stub synthesizes element-level IQ from a boresight HB100 tone, applies the
element phases + taper the ADAR stub has captured, sums into two digital
sub-arrays (chan0 = elements 1-4, chan1 = elements 5-8), and returns the
same [chan0, chan1] shape SDR_getData produces on real hardware.

PORTED TO JAVASCRIPT. frontend/src/sim/ runs this same physics in the browser
so the dashboard works with no Pi attached (and so the GitHub Pages demo works
at all), and frontend-radar/src/sim/ ports the radar half (_synthesize_cw,
_synthesize_fmcw) for the radar UI. This file is the source of truth; the
ports follow it.

Changing the physics here means:
  1. python tools/gen_sim_constants.py   -- if a constant moved
  2. mirror the change in frontend/src/sim/ (beamforming) or
     frontend-radar/src/sim/ (radar)
  3. pytest tests/test_sim_parity.py tests/test_radar_sim_parity.py
     -- which fail until you do
"""

import time

import numpy as np

from ADAR_pyadi_functions import RX_GAIN_AMPLITUDE

_UNSET = object()


class _StubGPIOs:
    """Swallows attribute writes (gpio_vctrl_1 = 1, gpio_tx_sw = 0, ...)."""

    def __setattr__(self, name, value):
        object.__setattr__(self, name, value)


class _StubElement:
    """One element slot on the ADAR array.

    Models the two-stage write the real part has: `rx_gain` / `rx_phase` land
    in SPI shadow registers, and only a latch (RX_LOAD / `rx_load_spi`) moves
    them into the beam state the RF path actually uses. `latched_gain` and
    `latched_phase` are that beam state, and they are what SimSDR reads.

    Modeling this is the point, not pedantry: a caller that writes phases and
    forgets to latch gets a beam that never moves, on the real array and here
    alike -- which is the flat-line-instead-of-a-beam-pattern failure.
    """

    def __init__(self):
        # SPI shadow registers (what the driver writes).
        self.rx_gain = 100
        self.rx_phase = 0.0
        self.rx_attenuator = False
        # Live beam state (what the RF path uses). Starts matching the
        # shadow, so a correctly-latching caller behaves exactly as before.
        self.latched_gain = 100
        self.latched_phase = 0.0

    def latch(self):
        self.latched_gain = 0 if self.rx_attenuator else self.rx_gain
        self.latched_phase = self.rx_phase


class _StubChannel:
    """One of the four Rx channels on an ADAR1000 chip."""

    def __init__(self):
        self.rx_enable = False


class _StubDevice:
    """One ADAR1000 chip. reset() is a no-op; register writes are recorded."""

    def __init__(self):
        self.mode = "rx"
        self.channels = [_StubChannel() for _ in range(4)]

    def reset(self):
        pass


class _StubADARArray:
    """Stands in for adi.adar1000_array.

    Exposes:
      - elements: dict {1..8 -> _StubElement}, written by ADAR_set_Taper/Phase
      - devices:  dict {name -> _StubDevice}, iterated by ADAR_init/ADAR_set_mode
      - latch_rx_settings(), which commits the element writes to beam state

    The SDR stub reads back the *latched* gain/phase to build the per-element
    weighting used to synthesize IQ.
    """

    def __init__(self):
        self.elements = {i + 1: _StubElement() for i in range(8)}
        self.devices = {"BEAM0": _StubDevice(), "BEAM1": _StubDevice()}
        self.latch_count = 0
        # Intrinsic per-element phase error, degrees -- the thing the phase
        # calibration exists to cancel. Zero by default, so a plain sim run is
        # a perfectly matched array; a test sets it to give pcal something
        # real to correct.
        self.element_phase_error = [0.0] * 8

    def latch_rx_settings(self):
        """Commit every element's shadow registers to its beam state."""
        for element in self.elements.values():
            element.latch()
        self.latch_count += 1


# --- Live FMCW scenes ---------------------------------------------------------
#
# Moving targets that stream indefinitely, after the ECE 444 course's own
# simulator (ece444 scripts/radar/fmcw_sim.py, which made the course's
# recorded captures): each scatterer's range is a function of absolute time,
# its echo level comes from the L25 link budget, and the 0 m leakage and the
# noise floor are the course's. A running clock (SimSDR.scene_clock) supplies
# the absolute time of each chirp, so motion and Doppler phase carry on from
# frame to frame instead of every frame being the same instant.
#
# Port of fmcw_sim's add_point / add_hand / add_walker kinematics and its
# echo_dbfs; the array response (taper, angle, subarrays) stays this file's.
SCENE_PT_DBM = -16.0            # transmit power
SCENE_GTGR_DB = 6.0 + 15.0      # transmit antenna + the 8-element array
SCENE_NF_DB = 2.0               # receiver noise figure
SCENE_NOISE_DBFS = -60.0        # receiver noise per complex sample, summed array
SCENE_LEAKAGE_DBFS = -20.0      # Tx->Rx leakage, the 0 m spike
SCENE_R_MIN = 0.3               # m: the echo level stops growing inside this
SCENE_FULL_SCALE = 2 ** 11      # counts: |x| = 2048 is 0 dBFS, as the DSP reads it
SCENE_C = 299_792_458.0

# The scenes the radar UI offers in simulation. "static" is the original
# fixed scene (FMCW_DEFAULT_TARGETS), unchanged.
FMCW_SCENES = {
    "static": "Static targets: 1 m, 3.5 m walking in place, 7 m",
    "corners": "Corner reflectors at 1, 2 and 3 m",
    "walker": "A person walking out from 1 m to 4 m and back",
    "hand": "A hand waving at 0.6 m, 1 Hz",
}
FMCW_DEFAULT_SCENE = "static"
# The walker's five scatterer phases (torso, two legs, two arms): what
# fmcw_sim.add_walker draws from np.random.default_rng(1).uniform(0, 6.28),
# written out so the JS port carries the same numbers.
SCENE_WALKER_PHASES = (3.2142, 5.9689, 0.9053, 5.9575, 1.9583)

# How messy a live scene is. A kit sees more than fmcw_sim's clean targets:
# a higher floor, a skirt of leakage past 0 m, a room full of things that
# hold still (which MTI is for), and targets whose return fades as they turn.
# These are estimates, to be tuned against kit captures. "clean" is the
# course's simulator exactly. The static scene ignores all of this.
SCENE_NOISE_LEVELS = {
    "clean": "Clean: the course's simulator, targets and noise floor only",
    "typical": "Typical: a room's clutter, leakage skirt, ~3 dB target fading, 10 dB more noise",
    "noisy": "Noisy: stronger clutter, ~6 dB fading, 18 dB more noise",
}
FMCW_DEFAULT_SCENE_NOISE = "clean"
# floor_dbfs: receiver noise per complex sample, summed array (replaces
# SCENE_NOISE_DBFS for the floor only; echo levels stay referenced to it).
# clutter_db: added to every clutter and skirt return, or None for none.
# fluct_db: peak depth of the moving targets' fading, dB.
SCENE_NOISE = {
    "clean": {"floor_dbfs": -60.0, "clutter_db": None, "fluct_db": 0.0},
    "typical": {"floor_dbfs": -50.0, "clutter_db": 0.0, "fluct_db": 3.0},
    "noisy": {"floor_dbfs": -42.0, "clutter_db": 6.0, "fluct_db": 6.0},
}
# A lab room: (range m, rcs m^2, phase0, az deg). Desk, cabinet, the far
# wall and a back corner. Stationary, so MTI cancels them.
SCENE_CLUTTER = (
    (1.6, 0.3, 0.4, -25.0),
    (3.3, 0.8, 2.1, 30.0),
    (5.0, 4.0, 4.4, 0.0),
    (6.5, 2.0, 1.7, -15.0),
)
# The leakage's skirt: (range m, level dBFS, phase0), falling off past 0 m.
SCENE_SKIRT = ((0.15, -34.0, 2.9), (0.3, -42.0, 5.1), (0.5, -48.0, 0.3))
# Fading: three incommensurate tones, offset per scatterer. Deterministic in
# time, so the Python and browser simulators still match frame for frame.
SCENE_FLUCT_HZ = (1.7, 2.9, 4.3)
SCENE_FLUCT_PHASE = (1.1, 2.3, 0.7)


def scene_fluct_db(t, k, depth_db):
    """Scatterer k's fading at time t: within +-depth_db, smooth, deterministic."""
    if not depth_db:
        return 0.0
    tone = sum(np.sin(2 * np.pi * f * t + p * (k + 1))
               for f, p in zip(SCENE_FLUCT_HZ, SCENE_FLUCT_PHASE))
    return depth_db * tone / len(SCENE_FLUCT_HZ)


def scene_echo_dbfs(r, rcs, fs, fc):
    """fmcw_sim.echo_dbfs: the radar-equation echo level, per sample, dBFS."""
    r = np.maximum(r, SCENE_R_MIN)
    lam = SCENE_C / fc
    pr_dbm = (SCENE_PT_DBM + SCENE_GTGR_DB + 10 * np.log10(lam ** 2 * rcs)
              - 30 * np.log10(4 * np.pi) - 40 * np.log10(r))
    noise_dbm = -174.0 + 10 * np.log10(fs) + SCENE_NF_DB
    return SCENE_NOISE_DBFS + pr_dbm - noise_dbm


def scene_scatterers(name, t, fs, fc, noise=FMCW_DEFAULT_SCENE_NOISE):
    """The scatterers of a scene at absolute times t (s, any shape).

    Returns [(range_m, level_dbfs, phase0, az_deg)], range and level arrays
    shaped like t. fmcw_sim's conventions: range falls as a target closes.
    `noise` (SCENE_NOISE) adds the room's clutter and the leakage skirt
    after the scene's own scatterers, and fades the moving ones.
    """
    out = _scene_targets(name, t, fs, fc)
    if name == "static":
        return out
    if noise not in SCENE_NOISE:
        raise ValueError(f"unknown scene noise {noise!r}; expected one of {sorted(SCENE_NOISE)}")
    level = SCENE_NOISE[noise]
    depth = level["fluct_db"]
    if depth and name != "corners":       # corner reflectors hold steady
        out = [out[0]] + [(r, lv + scene_fluct_db(t, k, depth), p0, az)
                          for k, (r, lv, p0, az) in enumerate(out[1:])]
    if level["clutter_db"] is not None:
        extra = level["clutter_db"]
        for r0, lv, p0 in SCENE_SKIRT:
            out.append((np.full_like(t, r0), np.full_like(t, lv + extra), p0, 0.0))
        for r0, rcs, p0, az in SCENE_CLUTTER:
            r = np.full_like(t, r0)
            out.append((r, scene_echo_dbfs(r, rcs, fs, fc) + extra, p0, az))
    return out


def _scene_targets(name, t, fs, fc):
    """A scene's own scatterers, as fmcw_sim places them: leakage first."""
    out = [(np.zeros_like(t), np.full_like(t, SCENE_LEAKAGE_DBFS), 0.7, 0.0)]
    if name == "corners":
        for r0, ph in ((1.0, 0.0), (2.0, 1.1), (3.0, 2.3)):
            r = np.full_like(t, r0)
            out.append((r, scene_echo_dbfs(r, 0.47, fs, fc), ph, 0.0))
    elif name == "hand":
        # add_hand: r0 0.6 m, swing 0.15 m, 1 Hz, rcs 0.02 m^2.
        r = 0.6 + 0.15 * np.sin(2 * np.pi * 1.0 * t)
        out.append((r, scene_echo_dbfs(r, 0.02, fs, fc), 1.3, 0.0))
    elif name == "walker":
        # add_walker: 1 m out to 4 m and back at 1 m/s, limbs at 0.9 Hz.
        r_start, r_turn, speed, stride_hz, rcs_body = 1.0, 4.0, 1.0, 0.9, 0.5
        leg = 2 * (r_turn - r_start) / speed
        s = np.mod(t, leg) / leg
        torso = r_start + (r_turn - r_start) * (1 - np.abs(2 * s - 1))
        phases = SCENE_WALKER_PHASES
        out.append((torso, scene_echo_dbfs(torso, rcs_body, fs, fc), phases[0], 0.0))
        limbs = ((0.25, 0.0, 0.08), (0.25, np.pi, 0.08), (0.15, np.pi, 0.04), (0.15, 0.0, 0.04))
        for (swing, ph, share), p0 in zip(limbs, phases[1:]):
            r = torso + swing * np.sin(2 * np.pi * stride_hz * t + ph)
            out.append((r, scene_echo_dbfs(r, share * rcs_body, fs, fc), p0, 0.0))
    elif name != "static":
        raise ValueError(f"unknown FMCW scene {name!r}; expected one of {sorted(FMCW_SCENES)}")
    return out


class SimSDR:
    """Stub adi.ad9361. Records LO/gain/etc.; rx() synthesizes IQ per call.

    The array stub is passed in so rx() can read the currently-commanded
    per-element rx_gain and rx_phase and produce a physically-consistent
    beam response.
    """

    # Target sits at boresight (0°) by default — matches an HB100 pointed
    # straight at the array, per user preference. This is only the start
    # value: target_angle_deg on the instance is what rx() uses, and the
    # Scene tab drags it via set_state's sim_target_angle_deg.
    TARGET_ANGLE_DEG = 0.0

    # Range to the simulated HB100, meters. It is a one-way beacon, so the
    # received amplitude goes as 1/r (power as 1/r^2), referenced to
    # TARGET_RANGE_M: the default range reproduces the level AMP_SCALE sets,
    # and 2 m reads 6 dB lower. The wavefront stays planar at every range --
    # only the level moves. Below the array's far-field distance (2D^2/lambda,
    # ~0.9 m at 10.5 GHz) a real HB100 would also defocus the beam, which this
    # does not model. The limits run from ~6 dB above today's level (headroom
    # before full scale) to ~26 dB below it, which is down at this simulator's
    # noise floor (about -38 dBFS in a default sweep): past ~5 m the measured
    # peak reads high by the noise, and at 20 m the beam is sinking into it.
    TARGET_RANGE_M = 1.0
    TARGET_RANGE_MIN_M = 0.5
    TARGET_RANGE_MAX_M = 20.0

    # IF tone the sim places in the baseband spectrum (Hz). Real target
    # appears at some frequency after downconversion; we just pick a value
    # inside the passband so the FFT plot shows a peak.
    TARGET_IF_HZ = 1.0e6

    # Output scaling. Chosen so a full-taper on-boresight beam peaks around
    # -10 dBFS in the sum channel, matching typical HB100 signal levels on real
    # hardware (leaves headroom before the 2^11 fixed-point full-scale).
    AMP_SCALE = 60.0

    # Additive complex noise, per sub-array, independent. Sigma keeps
    # per-element SNR ~28 dB, so the beam pattern shows a clean main lobe with
    # a realistic sidelobe-vs-noise ratio. Set to 0 to get a noiseless array --
    # tests/test_sim_parity.py does exactly that, because NumPy's PCG64 stream
    # cannot be reproduced in JS and only the deterministic physics can be
    # compared.
    NOISE_SIGMA = 4.0

    # Inter-channel mismatch of a real kit: sub-array 1's digital channel
    # relative to sub-array 0's, after the element calibration. The element
    # phase cal lines the eight elements up through the ADAR, but the two
    # Pluto Rx paths carry their own phase and gain offset on top, and on a
    # kit it is not zero (Neil's kit, 2026-11-09: MVDR at K=128, load 1e-3
    # spent its null on the boresight HB100 instead of a -10 dBFS interferer).
    # The synthetic interferer is injected after rx() and never sees this,
    # exactly as on hardware, which is what makes MVDR's look vector wrong for
    # the real target. 0 by default so every other test sees ideal channels.
    CHANNEL_PHASE_ERROR_DEG = 0.0
    CHANNEL_GAIN_ERROR_DB = 0.0

    # CW radar scene. Each target is (velocity_mps, angle_deg, amplitude);
    # velocity is positive for closing targets. The zero-velocity entry is the
    # Tx->Rx leakage every real CW radar has, and it is deliberately the
    # strongest return -- it is what puts the big spike at 0 m/s that the
    # workshop asks you to look past.
    CW_DEFAULT_TARGETS = (
        (0.0, 0.0, 1.0),     # direct leakage / stationary clutter
        (2.5, 0.0, 0.45),    # a walking target, closing
        (-1.2, 15.0, 0.25),  # a slower one receding, off boresight
    )

    # FMCW radar scene. Each target is (range_m, velocity_mps, angle_deg,
    # amplitude); velocity is positive for closing targets. Ranges are chosen
    # to sit inside the default 20 m window and to be resolvable at the
    # default 500 MHz of chirp bandwidth (0.3 m resolution), so the range plot
    # shows separate returns rather than one smear.
    FMCW_DEFAULT_TARGETS = (
        (1.0, 0.0, 0.0, 1.0),    # the lab's corner reflector, stationary at 1 m
        (3.5, 1.8, 0.0, 0.6),    # something walking in at 3.5 m
        (7.0, -2.4, 12.0, 0.35), # receding, off boresight
    )

    def __init__(self, array, signal_freq, element_spacing, sample_rate=3e6,
                 buffer_size=1024 * 16):
        self._array = array
        self._SignalFreq = signal_freq
        self._d = element_spacing
        self.sample_rate = int(sample_rate)
        self.rx_buffer_size = int(buffer_size)

        # Attributes touched by SDR_init / SDR_setRx / SDR_setTx / CW radar
        self.rx_lo = 0
        self.tx_lo = 0
        self.rx_rf_bandwidth = int(sample_rate)
        self.tx_rf_bandwidth = int(sample_rate)
        self.rx_enabled_channels = [0, 1]
        self.tx_enabled_channels = [0, 1]
        self.tx_cyclic_buffer = True
        self.gain_control_mode_chan0 = "manual"
        self.gain_control_mode_chan1 = "manual"
        self.rx_hardwaregain_chan0 = 30
        self.rx_hardwaregain_chan1 = 30
        self.tx_hardwaregain_chan0 = -30
        self.tx_hardwaregain_chan1 = -30

        # CW radar state. Off until phaser_headless enters cw_radar mode, at
        # which point rx() synthesizes Doppler returns instead of the plain
        # HB100 beamforming scene.
        self._cw_enable = False
        self._cw_signal_freq = 100_000.0
        self._cw_output_freq = 12.2e9
        self._cw_targets = list(self.CW_DEFAULT_TARGETS)

        # FMCW radar state. Like the CW state above, off until the backend
        # enters the mode.
        self._fmcw_enable = False
        self._fmcw_plan = None
        self._fmcw_targets = list(self.FMCW_DEFAULT_TARGETS)
        # Live scenes (FMCW_SCENES). scene_clock returns the absolute time, s,
        # of the frame being synthesized; tests replace it with a fixed one.
        self._fmcw_scene = FMCW_DEFAULT_SCENE
        self._fmcw_scene_noise = FMCW_DEFAULT_SCENE_NOISE
        self._scene_t0 = time.monotonic()
        self.scene_clock = lambda: time.monotonic() - self._scene_t0
        self._fmcw = {
            "chirp_bw": 500e6,
            "ramp_time": 1e-3,
            "pri": 1e-3,
            "num_chirps": 1,
            "signal_freq": 100_000.0,
            "output_freq": 12.2e9,
        }
        # ISAC (docs/isac-plan.md): one phase symbol per chirp, or None.
        self._isac_symbols = None
        self._isac_offset = 0

        # Tx buffer bookkeeping, so enter_cw_mode's tx()/tx_destroy_buffer()
        # calls have something to land on.
        self._tx_buffer = None

        self._rng = np.random.default_rng(0)

        # Where the simulated HB100 sits: degrees from boresight, meters away.
        self.target_angle_deg = self.TARGET_ANGLE_DEG
        self.target_range_m = self.TARGET_RANGE_M
        self.channel_phase_error_deg = self.CHANNEL_PHASE_ERROR_DEG
        self.channel_gain_error_db = self.CHANNEL_GAIN_ERROR_DB

    def set_signal_freq(self, freq_hz):
        """Kept in sync from phaser_headless.set_signal_freq so the spatial
        phase progression uses the current SignalFreq."""
        self._SignalFreq = float(freq_hz)

    def set_cw_mode(self, enable, signal_freq=None, output_freq=None,
                    targets=None):
        """Switch the synthesized scene between beamforming and CW radar.

        phaser_headless calls this when entering/leaving cw_radar mode, so
        --sim exercises the whole radar path -- capture, Doppler processing,
        waterfall, taper response -- with no Phaser attached. Radar mode used
        to be refused outright under --sim, which meant the radar UI could not
        be developed or demonstrated without hardware on the bench.
        """
        self._cw_enable = bool(enable)
        if self._cw_enable:
            self._fmcw_enable = False
        if signal_freq is not None:
            self._cw_signal_freq = float(signal_freq)
        if output_freq is not None:
            self._cw_output_freq = float(output_freq)
        if targets is not None:
            self.set_cw_targets(targets)

    def set_cw_targets(self, targets):
        """Replace the simulated CW scene. Each entry is (v_mps, angle_deg, amp)."""
        scene = []
        for entry in targets or ():
            try:
                v, angle, amp = entry
            except (TypeError, ValueError):
                continue
            scene.append((float(v), float(angle), float(amp)))
        self._cw_targets = scene or list(self.CW_DEFAULT_TARGETS)

    def set_fmcw_mode(self, enable, **params):
        """Switch the synthesized scene to (or away from) FMCW radar.

        Accepts any of chirp_bw, ramp_time, pri, num_chirps, signal_freq,
        output_freq, and a `targets` list. CW and FMCW are mutually exclusive:
        entering one leaves the other, the same way the hardware's mode
        dispatcher works.

        `plan` is a phaser_radar_dsp.chirp_plan(), as the backend's FMCW mode
        builds one. Given a synced plan, chirps land in PRI slots the way the
        TDD delivers them; without one they are back to back, as before.
        The plan's ramp time, PRI and chirp count override the params, since
        the plan is built from what the (stub) ADF4159 read back.

        `isac` is set_isac()'s keywords as a dict, or None to turn it off;
        omitted, ISAC stays as it was.
        """
        targets = params.pop("targets", None)
        plan = params.pop("plan", None)
        isac = params.pop("isac", _UNSET)
        if isac is not _UNSET:
            if isac:
                self.set_isac(**isac)
            else:
                self.set_isac(None)
        scene = params.pop("scene", None)
        if scene is not None:
            self.set_fmcw_scene(scene)
        scene_noise = params.pop("scene_noise", None)
        if scene_noise is not None:
            self.set_fmcw_scene_noise(scene_noise)
        for key, value in params.items():
            if key in self._fmcw and value is not None:
                self._fmcw[key] = float(value)
        if enable:
            self._fmcw_plan = plan
            if plan is not None:
                self._fmcw["ramp_time"] = float(plan["effective_ramp_time"])
                self._fmcw["num_chirps"] = float(plan["num_chirps"])
                if plan.get("pri_ms"):
                    self._fmcw["pri"] = float(plan["pri_ms"]) / 1e3
        else:
            self._fmcw_plan = None
        if targets is not None:
            self.set_fmcw_targets(targets)
        self._fmcw_enable = bool(enable)
        if self._fmcw_enable:
            self._cw_enable = False

    def set_isac(self, symbols, offset=0):
        """Put symbols[(m + offset) % N] on received chirp m, or None for off.

        `symbols` is phaser_isac.burst_symbols(); `offset` stands in for the
        unknown alignment of the Pluto's cyclic Tx buffer against the TDD
        chirps (docs/isac-plan.md, I4). The symbol rides the Tx baseband, so
        every echo of chirp m carries it -- leakage, clutter and targets alike.
        Echo delay is ignored: it is ~1e-3 of a ramp at the ranges simulated.
        """
        if symbols is None:
            self._isac_symbols = None
            self._isac_offset = 0
            return
        s = np.asarray(symbols, dtype=complex)
        if s.ndim != 1 or len(s) < 1:
            raise ValueError("ISAC symbols must be a non-empty 1D sequence")
        self._isac_symbols = s
        self._isac_offset = int(offset)

    def _isac_slow(self, num_chirps):
        """The per-chirp symbol column for this burst, or None when off."""
        s = self._isac_symbols
        if s is None:
            return None
        if len(s) != num_chirps:
            raise ValueError(f"ISAC has {len(s)} symbols for a {num_chirps}-chirp burst; "
                             "rebuild them when num_chirps changes")
        return s[(np.arange(num_chirps) + self._isac_offset) % num_chirps]

    def set_fmcw_scene(self, name):
        """Pick a live scene from FMCW_SCENES ("static" is the original)."""
        name = str(name or FMCW_DEFAULT_SCENE)
        if name not in FMCW_SCENES:
            raise ValueError(f"unknown FMCW scene {name!r}; expected one of {sorted(FMCW_SCENES)}")
        self._fmcw_scene = name

    def set_fmcw_scene_noise(self, name):
        """How messy a live scene is: a key of SCENE_NOISE ("clean" is the course's)."""
        name = str(name or FMCW_DEFAULT_SCENE_NOISE)
        if name not in SCENE_NOISE:
            raise ValueError(f"unknown scene noise {name!r}; expected one of {sorted(SCENE_NOISE)}")
        self._fmcw_scene_noise = name

    def set_fmcw_targets(self, targets):
        """Replace the simulated FMCW scene.

        Each entry is (range_m, velocity_mps, angle_deg, amplitude).
        """
        scene = []
        for entry in targets or ():
            try:
                r, v, angle, amp = entry
            except (TypeError, ValueError):
                continue
            scene.append((float(r), float(v), float(angle), float(amp)))
        self._fmcw_targets = scene or list(self.FMCW_DEFAULT_TARGETS)

    def _synthesize_fmcw(self):
        """FMCW scene: one beat tone per target, with slow-time Doppler phase.

        The Phaser mixes the echo against the transmitted ramp in hardware, so
        what reaches the Pluto is already the beat -- there is no chirp to
        synthesize, only its result. For a target at range R closing at v:

            f_b = 2*S*R/c        (S = chirp_bw / ramp_time)
            f_d = 2*v*f_c/c

        and sample n of chirp m carries phase
            2*pi*[ (signal_freq + f_b + f_d)*t_fast + f_d*m*PRI ]

        The fast-time term is what the range FFT reads; the slow-time term,
        advancing by f_d*PRI per chirp, is what the Doppler FFT reads. Those
        are exactly the two relations phaser_radar_dsp inverts, so a sign error
        on either side shows up as a target in the wrong place rather than
        cancelling out.

        Samples are laid out chirp-major to match chirp_matrix(), which
        reshapes (num_chirps, samples_per_chirp) and transposes.
        """
        n_total = int(self.rx_buffer_size)
        fs = float(self.sample_rate)
        cfg = self._fmcw
        plan = self._fmcw_plan

        num_chirps = max(1, int(cfg["num_chirps"]))
        if plan is not None and plan.get("synced"):
            # Laid out the way a chirp-synced capture arrives: chirp m starts
            # at m * frame_samples, the beat lasts as long as the ramp, and
            # the rest of the PRI is empty (the shared noise fills it). That
            # is what makes --sim exercise slice_chirps' offsets.
            slot = max(1, int(plan["frame_samples"]))
            ramp_n = max(1, min(slot, int(round(float(plan["ramp_time"]) * fs))))
        else:
            slot = max(1, n_total // num_chirps)
            ramp_n = slot
        usable = slot * num_chirps

        slope = float(cfg["chirp_bw"]) / float(cfg["ramp_time"])
        f_c = float(cfg["output_freq"])
        c = 299_792_458.0
        wavelength = c / max(f_c, 1.0)

        t_fast = np.arange(ramp_n) / fs
        m_idx = np.arange(num_chirps)

        chan_sub = [
            np.zeros(n_total, dtype=np.complex64),
            np.zeros(n_total, dtype=np.complex64),
        ]

        isac = self._isac_slow(num_chirps)

        if self._fmcw_scene != "static":
            self._synthesize_fmcw_scene(chan_sub, slot, ramp_n, num_chirps, n_total, fs,
                                        slope, f_c, wavelength, isac)
            return chan_sub

        for target_range, velocity, angle_deg, amplitude in self._fmcw_targets:
            f_beat = 2.0 * slope * float(target_range) / c
            f_doppler = 2.0 * float(velocity) * f_c / c

            fast_phase = 2 * np.pi * (float(cfg["signal_freq"]) + f_beat + f_doppler) * t_fast
            slow_phase = 2 * np.pi * f_doppler * m_idx * float(cfg["pri"])

            chirps = np.exp(1j * (fast_phase[None, :] + slow_phase[:, None]))
            if isac is not None:
                chirps = chirps * isac[:, None]
            if ramp_n < slot:
                slotted = np.zeros((num_chirps, slot), dtype=complex)
                slotted[:, :ramp_n] = chirps
                chirps = slotted
            wave = chirps.ravel().astype(np.complex64)

            if usable > n_total:
                wave = wave[:n_total]
            elif usable < n_total:
                # A buffer that is not a whole number of chirps gets the
                # remainder zero-filled; chirp_matrix drops it anyway.
                wave = np.concatenate([wave, np.zeros(n_total - usable, np.complex64)])

            self._superpose_wave(chan_sub, wave, angle_deg, amplitude, wavelength)

        return chan_sub

    def _synthesize_fmcw_scene(self, chan_sub, slot, ramp_n, num_chirps, n_total, fs,
                               slope, f_c, wavelength, isac=None):
        """A live scene (scene_scatterers), chirp by chirp at absolute time.

        fmcw_sim._add_scatterer's beat: for a scatterer at range r(t),
            phase = 2 pi (IF + 2 S r / c) t_fast - 4 pi r f_c / c + phase0
        where t is the absolute time of the sample -- the frame's clock plus
        the chirp's slot plus its fast time -- so range and Doppler move on
        from frame to frame. The level (dBFS) becomes counts of full scale;
        the array gain is normalized to the untapered broadside sum, so the
        course's levels are what a rect-tapered array at boresight shows.
        Scaled back by AMP_SCALE here because _synthesize_channels applies it.
        """
        cfg = self._fmcw
        t0 = float(self.scene_clock())
        pri = float(cfg["pri"])
        t_fast = np.arange(ramp_n) / fs
        t = t0 + np.arange(num_chirps)[:, None] * pri + t_fast[None, :]
        f_if = float(cfg["signal_freq"])
        for r, level, phase0, az in scene_scatterers(self._fmcw_scene, t, fs, f_c,
                                                     self._fmcw_scene_noise):
            amp = SCENE_FULL_SCALE * 10 ** (np.asarray(level) / 20) / self.AMP_SCALE
            phase = (2 * np.pi * (f_if + 2 * slope * r / SCENE_C) * t_fast[None, :]
                     - 4 * np.pi * r * f_c / SCENE_C + phase0)
            chirps = (amp * np.exp(1j * phase)) / 8.0     # /8: the 8-element rect sum
            if isac is not None:
                chirps = chirps * isac[:, None]
            wave = np.zeros(n_total, dtype=np.complex64)
            for m in range(num_chirps):
                start = m * slot
                if start >= n_total:
                    break
                k = min(ramp_n, n_total - start)
                wave[start:start + k] = chirps[m, :k]
            self._superpose_wave(chan_sub, wave, az, 1.0, wavelength)

    # enter_cw_mode loads a cyclic Tx buffer and tears it down again. Nothing
    # in the sim transmits, but the calls have to succeed.
    def tx(self, data):
        self._tx_buffer = data

    def tx_destroy_buffer(self):
        self._tx_buffer = None

    def rx_destroy_buffer(self):
        pass

    def _synthesize_cw(self):
        """CW radar scene: the IF tone plus one Doppler-shifted line per target.

        A target closing at v shifts the return by f_d = 2*v*f_carrier/c, so it
        lands at (signal_freq + f_d) in the baseband spectrum. That is exactly
        the relation process_cw_frame inverts to get velocity back, which makes
        this a real round trip rather than a canned plot: get the LO or the
        carrier wrong and the recovered velocity is wrong with it.
        """
        N = self.rx_buffer_size
        fs = float(self.sample_rate)
        t = np.arange(N) / fs

        c = 299_792_458.0
        # Spatial phase uses the transmitted carrier, not the HB100 SignalFreq:
        # in radar mode the array is receiving our own echo at output_freq.
        wavelength = c / max(self._cw_output_freq, 1.0)

        chan_sub = [
            np.zeros(N, dtype=np.complex64),
            np.zeros(N, dtype=np.complex64),
        ]

        for velocity, angle_deg, amplitude in self._cw_targets:
            f_doppler = 2.0 * velocity * self._cw_output_freq / c
            self._superpose_source(
                chan_sub, t,
                if_hz=self._cw_signal_freq + f_doppler,
                arrival_angle_deg=angle_deg,
                amplitude=amplitude,
                wavelength=wavelength,
            )

        return chan_sub

    def _superpose_source(self, chan_sub, t, if_hz, arrival_angle_deg,
                          amplitude, wavelength):
        """Add one narrowband plane-wave source at (arrival_angle_deg, if_hz,
        amplitude) into the two sub-array accumulators.

        Physical model per element k (k=0..7):
          phi_incident_k = 2*pi * (k * d / lambda) * sin(theta)
          elem_signal   = A(gain_k) * exp(j*if*t)
                          * exp(j*(phi_incident_k - rx_phase_k))
        A() is RX_GAIN_AMPLITUDE, the register's voltage response.
        Sub-array 0 = elements 0..3, sub-array 1 = elements 4..7 (matches
        the ADAR device_element_map wiring in _do_init_hardware).
        """
        wave = np.exp(1j * 2 * np.pi * if_hz * t).astype(np.complex64)
        self._superpose_wave(chan_sub, wave, arrival_angle_deg, amplitude,
                             wavelength)

    def _superpose_wave(self, chan_sub, wave, arrival_angle_deg, amplitude,
                        wavelength):
        """The element loop of _superpose_source, over a precomputed waveform.

        Split out for the FMCW scene, whose waveform is not a single tone: its
        phase advances across slow time as well as fast, so it cannot be
        expressed as exp(j*2*pi*f*t) for one f. The spatial half -- taper,
        latched phase, element error, sub-array mapping -- is identical, which
        is the point of sharing it: the simulated radar array steers and tapers
        exactly like the simulated beamforming array.
        """
        theta_rad = np.radians(arrival_angle_deg)
        for k in range(8):
            el = self._array.elements[k + 1]
            # Latched beam state, not the shadow registers -- an unlatched
            # write must not steer the simulated array either.
            # The register is not linear in voltage; model the chip's curve,
            # so the backend's inverse of it leaves the sim linear in slider %.
            gain = RX_GAIN_AMPLITUDE[max(0, min(127, int(el.latched_gain)))]
            rx_phase_rad = np.radians(float(el.latched_phase))
            # Intrinsic element phase error, which the commanded rx_phase has
            # to absorb via the phase calibration.
            err_rad = np.radians(float(self._array.element_phase_error[k]))
            phi_incident = (
                2 * np.pi * (k * self._d / wavelength) * np.sin(theta_rad) + err_rad
            )
            elem_signal = amplitude * gain * wave * np.exp(
                1j * (phi_incident - rx_phase_rad)
            )
            sub = 0 if k < 4 else 1
            chan_sub[sub] = chan_sub[sub] + elem_signal

    def _synthesize_channels(self):
        """Return (chan0, chan1) as 1D complex arrays, shape (buffer_size,).

        In CW radar mode the scene comes from _synthesize_cw() instead (the
        Doppler returns), and in FMCW mode from _synthesize_fmcw() (beat tones
        with slow-time Doppler); only the scaling and noise below are shared.

        Sums:
          - Target: plane wave at target_angle_deg, IF = TARGET_IF_HZ,
            amplitude TARGET_RANGE_M / target_range_m (1/r, one way)
          - Independent complex noise per sub-array

        No interferer here: that is injected by PhaserHeadless.do_sweep()
        after the read, on hardware and in sim alike, so there is one model.
        """
        N = self.rx_buffer_size
        fs = float(self.sample_rate)

        if self._fmcw_enable:
            chan_sub = self._synthesize_fmcw()
        elif self._cw_enable:
            chan_sub = self._synthesize_cw()
        else:
            t = np.arange(N) / fs

            c = 299_792_458.0
            wavelength = c / self._SignalFreq

            chan_sub = [
                np.zeros(N, dtype=np.complex64),
                np.zeros(N, dtype=np.complex64),
            ]

            # Target (always present)
            self._superpose_source(
                chan_sub, t,
                if_hz=self.TARGET_IF_HZ,
                arrival_angle_deg=self.target_angle_deg,
                amplitude=self.TARGET_RANGE_M / self.target_range_m,
                wavelength=wavelength,
            )

        amp = self.AMP_SCALE
        chan0 = chan_sub[0] * amp
        chan1 = chan_sub[1] * amp
        if self.channel_phase_error_deg or self.channel_gain_error_db:
            chan1 = chan1 * np.complex64(
                10 ** (self.channel_gain_error_db / 20)
                * np.exp(1j * np.radians(self.channel_phase_error_deg)))

        noise_sigma = self.NOISE_SIGMA
        if noise_sigma <= 0:
            return chan0, chan1
        if self._fmcw_enable and self._fmcw_scene != "static":
            # The scene's floor (the course's is SCENE_NOISE_DBFS) per complex
            # sample of the summed array, half the power in each channel.
            floor = SCENE_NOISE[self._fmcw_scene_noise]["floor_dbfs"]
            noise_sigma = SCENE_FULL_SCALE * 10 ** (floor / 20) / 2
        chan0 = chan0 + (self._rng.normal(0, noise_sigma, N)
                         + 1j * self._rng.normal(0, noise_sigma, N)).astype(np.complex64)
        chan1 = chan1 + (self._rng.normal(0, noise_sigma, N)
                         + 1j * self._rng.normal(0, noise_sigma, N)).astype(np.complex64)

        return chan0, chan1

    def rx(self):
        c0, c1 = self._synthesize_channels()
        return [c0, c1]


def make_stub_gpios():
    return _StubGPIOs()


def make_stub_array():
    return _StubADARArray()


class _StubTDD(_StubGPIOs):
    """adi.tddn: attributes plus three channels, which is all FMCW writes."""

    def __init__(self):
        self.enable = False
        self.channel = [_StubGPIOs() for _ in range(3)]


def make_stub_fmcw_hardware(phaser_gpios):
    """The handles FMCW opens on a kit, stubbed: an ADF4159, the Pluto TDD,
    and the Pluto GPIOs as v0.39 labels them (phaser_enable, no tdd_ext_sync).

    With these, --sim runs the same enter_fmcw_mode / exit_fmcw_mode a kit
    runs. The stub ADF4159 reads freq_dev_time back as written; nothing
    rounds it, so the plan is the requested one.
    """
    import phaser_fmcw_radar  # pure; imports no pyadi-iio

    synth = _StubGPIOs()
    synth.frequency = 0
    synth.ramp_mode = "disabled"
    synth.enable = 0
    pins = _StubGPIOs()
    pins.gpio_phaser_enable = False
    return phaser_fmcw_radar.FmcwHardware(
        synth, _StubTDD(), pins, phaser_gpios, pluto_labels={"phaser_enable", "muxout"})
