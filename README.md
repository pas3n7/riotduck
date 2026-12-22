# riotduck

**SDR-based RF baseline and anomaly detection.** riotduck sweeps
user-defined frequency ranges with one or more RTL-SDRs (HackRF
streaming path exists but isn't hardware-tested yet), learns the
steady-state spectral baseline per bin, and alerts on two classes of
change:

- **Appearance** — a new transmitter shows up where the band was
  quiet. The classic "rogue beacon", "new threat emitter", or "FPV
  drone just powered on" case.
- **Disappearance** — a previously-reliable emitter goes silent.
  Catches a covert transmitter being removed, jammed, or running out
  of battery — the half no one watches for.

On an appearance, riotduck captures I/Q to disk and routes it through
a four-stage identification pipeline (rtl_433 → URH → unknown-signal
analyzer → user library). Repeat detections at the same frequency
fold into one logical event so a chatty key fob doesn't generate an
alert storm. With two SDRs sharing a range, the dedup is global — one
event, not two.

See [`specification.md`](specification.md) for the full design.

---

## Status

**v0.1.13** — Phases 1, 2, the start of Phase 4, and the user
fingerprint library are in. Validated end-to-end on real RTL-SDR
hardware including a **two-RTL-SDR concurrent** scan against a live
433.92 MHz transmitter: cross-agent dedup folds matching detections
across both dongles into one event, the four-stage identification
pipeline runs, URH recovers the bit/hex stream rtl_433 can't decode,
and the auto-curation tracker promotes the signal to a candidate
library entry after the operator presses the button a few times.
v0.1.13 adds the **Orchestrator + CaptureAgent split**: a device
tagged `role: analyze` runs a dedicated capture agent, and the
Orchestrator routes capture jobs whenever a ScannerAgent's buffered
fast path misses — so no scanner has to pause its sweep.
**253 unit tests**, all passing, no hardware required.

What works today:

- RTL-SDR streaming (SoapySDR or pyrtlsdr). HackRF streaming path
  is in but not yet hardware-tested. Two RTL-SDRs in parallel
  works; libusb darwin threading is handled.
- Per-bin rolling-baseline appearance/disappearance detection with
  hysteresis, dedup, and bin-cluster suppression (collapses the ±N
  sidelobes of a strong emitter into one detection).
- Pre-detection ring buffer — captures contain the actual burst
  samples, not 400 ms of post-burst noise.
- I/Q captures with `.meta.json` sidecars so offline `analyze` and
  `library add --from-capture` work without flags.
- **Persistent baselines** across restarts (`.npz` per (range,
  device), 24 h max age by default) — restarts skip warmup.
- **Four-stage identification pipeline:**
  1. **rtl_433** — ~250 known protocols
  2. **URH** — second-stage demodulator (file mode, via URH's
     bundled Python) when rtl_433 misses
  3. **Unknown-signal analyzer** — burst segmentation, bandwidth
     at -3/-6/-20 dB, modulation classification
     (CW/OOK/FSK/FM/BPSK/QPSK via M-th power cyclic test),
     symbol-rate via edge-spacing
  4. **User fingerprint library** — YAML of operator-curated
     entries, scored against the analyzer's output
- **Cross-agent dedup** — two SDRs sweeping overlapping ranges fold
  matching detections into one event with one id; continuity
  preserved across disappearance/reappearance on different devices.
- **Auto-curated library candidates** — repeated unknown signals
  with stable features write paste-ready entries to
  `library_candidates.yaml`. The raw-appearance counter lives
  upstream of the per-event-id dedup, so cross-agent folding
  doesn't hide repeat presses from the promotion threshold.
- **Sweep recorder + `riotduck replay`** for offline detection
  tuning against a real-spectrum corpus, plus `--plot` for a
  time×frequency PSD heatmap with detection markers.
- Notification sinks: stdout, JSONL, **SQLite** (indexed, queryable
  via `riotduck events`), webhook.
- Synthetic SDR backend — full pipeline runs end-to-end without
  hardware.

Try it without an SDR:

```bash
pip install -e .
riotduck scan --fake 1 --config config/default.yaml
```

---

## Project description

riotduck is built around a simple premise: the cheapest way to know
what's happening on your RF spectrum is to **learn what's normal and
flag the deltas**. Instead of cataloguing every possible signal in
advance, it runs a sliding-window statistical baseline per FFT bin
and watches for the kind of changes a human operator would care
about — a new emitter appearing, a known one going quiet.

That makes it useful for:

- **TSCM / counter-surveillance** — covert transmitters tend to be
  *present and steady*; the disappearance signal catches one being
  removed.
- **Spectrum monitoring at events / venues** — find out which
  bands fill up over time, who's transmitting where, and what
  starts when.
- **Lab / range monitoring** — when a sensor or remote goes silent
  riotduck tells you within sweeps, not minutes.
- **Hobby / education** — a hands-on platform for working with FFT
  baselines, demodulation, and the rtl_433 / URH ecosystems.

The architecture is **agents on an async bus** (one scanner agent
per SDR; fingerprint, analysis, and notification sinks subscribe).
Captures are durable on disk; sweeps optionally are too. Both
support full offline replay so you can iterate on detection
parameters without re-scanning the air.

---

## Hardware

### Bill of materials

| qty | item | notes |
|----:|------|-------|
| 1+  | RTL-SDR Blog V3 or V4 dongle | ~$35 ea. R820T2 tuner, 24 MHz – 1.766 GHz, up to 2.56 MS/s. Two for the multi-SDR dedup case. |
| (opt) 1 | HackRF One | ~$320. 1 MHz – 6 GHz, up to 20 MS/s. Streaming path is in but not yet hardware-validated; the `hackrf_sweep` fast path for wide ranges is on the roadmap. |
| 1+  | Antenna matched to band | discone for general 25 MHz – 1.3 GHz coverage; tuned dipole for 433/915 MHz ISM; magnetic mount for vehicles. RTL-SDR Blog kits ship with a passable telescopic dipole. |
| 1   | Powered USB hub | Multi-SDR draws ~400-800 mA from USB. A powered hub avoids bus-power instability and gives clean ground for two-radio setups. |
| 1+  | Short USB-A extension (~1 m) | Keeps the SDR away from the host's switching-supply hash. Don't go longer than ~1.8 m on USB 2.0 or you'll start dropping samples. |
| (opt) | SMA → BNC / N-type adapter | If you already have a discone or roof antenna terminated in something other than SMA-male. |
| (opt) | RF attenuator (10–20 dB) | If you're near a strong local transmitter and want to keep the front end out of compression. |

### Wiring

Single-SDR setup:

```
   [ antenna ]
       │  SMA-male
       │
   ┌───┴────┐
   │RTL-SDR │ ── USB-A ──── [ host ]
   └────────┘
```

Two-SDR setup (the cross-agent-dedup case):

```
   [ antenna A ]               [ antenna B ]
       │                            │
   ┌───┴────┐                  ┌────┴───┐
   │RTL-SDR │                  │RTL-SDR │
   │   #0   │                  │   #1   │
   └───┬────┘                  └────┬───┘
       │                            │
   USB-A                        USB-A
       │                            │
       └──────┬─────────────┬───────┘
              │             │
        ┌─────┴─────────────┴─────┐
        │   powered USB-2/3 hub   │
        └────────────┬────────────┘
                     │ USB-A → host
              ┌──────┴──────┐
              │    host     │
              │ (Mac/Linux) │
              └─────────────┘
```

Both dongles can share one antenna with a passive splitter if you
want overlapping coverage; expect ~3 dB insertion loss. Separate
antennas tuned per band gives the cleanest signal.

A note on RTL-SDR serials: most dongles ship with the factory default
`00000001`. riotduck detects the collision and exposes the dongles as
`00000001#0` / `00000001#1` (the `#<idx>` suffix is the pyrtlsdr
enumeration position), so you can address each physically without
flashing. To flash a unique serial:

```bash
rtl_eeprom -d 0 -s rtl-sdr-rooftop
rtl_eeprom -d 1 -s rtl-sdr-bench
```

`riotduck doctor` surfaces the duplicate-serial warning automatically.

---

## Dependencies

### System packages

```bash
# Debian / Ubuntu
sudo apt install rtl-sdr librtlsdr-dev \
                 hackrf libhackrf-dev \
                 soapysdr-tools soapysdr-module-rtlsdr \
                 soapysdr-module-hackrf python3-soapysdr \
                 rtl-433 urh

# macOS (Homebrew)
brew install librtlsdr hackrf soapysdr soapyrtlsdr soapyhackrf \
             rtl_433 urh
```

Only SoapySDR is strongly recommended (uniform API across radios).
Everything else is optional:

- `rtl_433` — first-stage fingerprinting (~250 protocols)
- `urh` — second-stage demodulator (auto-detect modulation +
  bit/hex stream extraction). riotduck invokes URH's bundled
  Python directly so it doesn't pollute your venv.
- `pyrtlsdr` — fallback when SoapySDR isn't installed

`riotduck doctor` reports what's missing and actually executes
`urh_cli --help` (not just a PATH probe) so stale Homebrew leftovers
get flagged immediately.

### Python package

Minimum Python: 3.11. Install riotduck itself:

```bash
git clone https://github.com/haxorthematrix/riotduck.git
cd riotduck
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"            # dev extras: pytest, ruff, mypy
pip install -e ".[rtlsdr]"         # pyrtlsdr fallback
pip install -e ".[plot]"           # matplotlib (for replay --plot)
```

Runtime-only install needs just `pip install -e .`.

### udev (Linux only)

```bash
sudo cp etc/udev/rules.d/99-riotduck.rules /etc/udev/rules.d/
sudo udevadm control --reload
sudo usermod -aG plugdev $USER     # then log out + back in
```

This gives the `plugdev` group access to RTL-SDR / HackRF dongles
so riotduck doesn't need root.

---

## Quick start

```bash
# 1. Confirm the environment.
riotduck doctor

# 2. See discovered SDRs (each dongle shows up by serial, including
#    the #idx disambiguation if you have unflashed duplicates).
riotduck devices

# 3. Browse predefined frequency ranges.
riotduck ranges --predefined

# 4. Main detect+capture+identify loop. Ctrl-C to stop.
riotduck scan --config config/default.yaml
```

`config/default.yaml` watches the 433 MHz ISM band and US 902-928 MHz
with both rtl_433 and URH enabled, plus the SQLite sink. Copy it to
`~/.config/riotduck/config.yaml` and edit, or keep an explicit
`--config` flag.

### No SDR yet? Use the synthetic backend

```bash
riotduck scan --fake 1 --config config/default.yaml

# Custom emitter profile:
riotduck scan --fake 1 \
              --fake-profile config/fake_profile.yaml \
              --config config/default.yaml

# Multi-device discovery:
RIOTDUCK_FAKE_DEVICES=2 riotduck devices
```

The synthetic backend produces real `complex64` I/Q that flows
through the same scanner → baseline → dedup → capture → fingerprint
pipeline.

### Test the capture-on-detect path without a transmitter

```bash
riotduck scan --inject-detection 433920000 --inject-after 5
```

Fires one synthetic Detection at 433.92 MHz, 5 seconds after the
scan starts. Exercises the full buffered-capture + rtl_433 + URH +
analysis chain end-to-end. Useful for verifying a fresh hardware
setup before you have a test transmitter.

---

## Architecture

```
                ┌───────────────────────────────────┐
                │            EventBus               │
                │   (in-process asyncio pub/sub)    │
                └─────┬─────────────┬─────────────┬─┘
                      │             │             │
            ┌─────────▼─────────┐   │             │
            │  ScannerAgent(s)  │   │             │
            │ ─ sweep planner   │   │             │
            │ ─ Scanner.sweep() │   │             │
            │ ─ BaselineEngine  │   │             │
            │ ─ EventTracker    │   │             │
            │   (shared!)       │   │             │
            │ ─ inline capture  │   │             │
            └─────────┬─────────┘   │             │
                      │             │             │
   detection.appearance              │             │
   internal.appearance_raw           │             │
   ↓ capture.result                  │             │
   ┌──────────────────────┐   ┌──────▼─────────┐   │
   │  FingerprintAgent    │   │  AnalysisAgent │   │
   │ 1. rtl_433 (file)    │   │ ─ classifier   │   │
   │ 2. URH on miss       │   │ ─ library      │   │
   │  → identification    │   │   lookup       │   │
   └──────────┬───────────┘   │ ─ candidate    │   │
              │                │   tracker      │   │
              │                │   (raw count   │   │
              │                │   upstream of  │   │
              │                │   dedup)       │   │
              │                └────────┬───────┘   │
              │   identification (rtl_433 / urh)    │
              │             analysis.report         │
              ▼                                     ▼
   ┌─────────────────────────────────────────────────┐
   │    notification sinks (filterable by topic)     │
   │   stdout · jsonl · sqlite · webhook · syslog    │
   └─────────────────────────────────────────────────┘

   storage/
     captures/YYYY-MM-DD/<id>.cf32 (+ .meta.json)
     baselines/<range>__<device>.npz
     sweeps/<range>__<device>__<ts>/        (when record_sweeps=true)
     riotduck.db                            (SQLite events)
     library.yaml                           (operator-curated)
     library_candidates.yaml                (auto-curated)
```

Each ScannerAgent owns one SDR and runs on a dedicated single-thread
executor — libusb's darwin backend asserts when two threads do
concurrent sync bulk transfers, so pinning per-device I/O to one
thread keeps two SDRs running cleanly side-by-side.

---

## Offline analysis

`riotduck analyze` runs the identification pipeline against any I/Q
file:

```bash
# riotduck-produced captures have a .meta.json sidecar — no flags.
riotduck analyze captures/2026-05-21/abc.cf32

# Foreign cf32 — supply sample rate (and optionally center).
riotduck analyze capture.cf32 -s 2400000 -f 433920000

riotduck analyze capture.cf32 --json       # one JSON per hit
riotduck analyze capture.cf32 --no-urh     # rtl_433 only
```

When rtl_433 has no hit, `analyze` falls through to URH and renders
the modulation it inferred plus the first decoded bit/hex messages.

### What you see on a live unknown signal

In a real run against a 433.92 MHz transmitter that rtl_433 cannot
decode:

```
[detection.appearance]   ^ ism_433 @ 433.9080 MHz bw=8.0 kHz snr=31.1 dB id=3f0094b2
[identification]         ?? no rtl_433 match det=3f0094b2
[identification]         URH demod: mod=ASK sps=500 n_msg=2 conf=0.50 det=3f0094b2
[analysis.report]        >> analysis: mod=OOK bw_3dB=937 Hz sym_rate=6497 Hz det=3f0094b2
```

URH recovered the bits; the analyzer characterized the signal
independently. Add a library entry with
`riotduck library add --from-capture <cf32>` and future bursts
publish a fourth `Identification(source="library")` with your name
on it.

---

## Offline detection tuning (sweep recorder + replay)

Turn on `storage.record_sweeps: true` in your config. ScannerAgent
writes every FFT frame to `sweeps/<range>__<device>__<timestamp>/`
as chunked `.npz` files. Then:

```bash
# Replay through the same detection params (sanity check).
riotduck replay sweeps/ism_433__rtl-001__2026-05-21T17-30-00

# Tune k_up / n_up / window_size offline.
riotduck replay sweeps/.../... --k-up 10 --n-up 4 --window-size 64

# Save a time×frequency power heatmap with detection markers.
riotduck replay sweeps/.../... --plot heatmap.png
```

The heatmap (requires `pip install -e .[plot]`) shows appearance
markers in red, disappearance in blue, on a viridis power scale.
Default color bounds are 5th/99th percentile; override with
`--plot-power-min` / `--plot-power-max`.

---

## Configuration

YAML, full schema documented in `specification.md` §13. Common knobs:

```yaml
devices:
  - serial: "00000001"
    role: scan
    ranges: [ism_433]         # optional; default is every range
  - serial: "00000002"
    role: scan
    ranges: [ism_902_928]

ranges:
  - use: ism_433              # reference predefined library
  - name: my_local_lpd
    f_start: 433.075e+6
    f_end:   434.775e+6
    bin_hz:  2000
    short_burst: true

detection:
  k_up: 8               # std-devs above bin median to trigger
  n_up: 3               # consecutive sweeps required
  n_down: 5             # consecutive sweeps below noise to declare gone
  warmup_min: 60        # sweeps before any alerts fire
  window_size: 300      # rolling baseline depth (per bin)
  cluster_suppression: true   # shadow sidelobes of strong emitters

orchestrator:
  re_observation_s: 30        # repeat-detection fold window
  capture_ms: 500             # I/Q captured per appearance

identification:
  rtl_433: {enabled: true, binary: rtl_433}
  urh:     {enabled: true, binary: urh_cli}

library:
  enabled: true
  path: library.yaml
  suggest_new: true
  auto_curate: true           # promote stable repeats to candidates
  candidate_path: library_candidates.yaml
  candidate_min_observations: 3

notify:
  - sink: stdout
  - sink: jsonl
    path: events.jsonl
  - sink: sqlite
    path: riotduck.db         # indexed; query with `events`
  - sink: webhook
    url: https://hooks.example.com/riotduck

storage:
  captures_dir: captures
  baselines_dir: baselines
  sweeps_dir: sweeps
  baseline_persist: true      # restarts skip warmup
  baseline_max_age_s: 86400
  record_sweeps: false        # set true when tuning offline
  retain_events_days: 90
```

### Running unattended

`riotduck scan` exits with a non-zero status when it can no longer
scan as configured, so a service manager can start it again with the
devices present at that moment:

| Status | Meaning |
|---|---|
| 0 | Clean shutdown (SIGINT/SIGTERM) |
| 3 | No SDR found at start |
| 4 | A scanner stopped: its SDR was unplugged or stopped answering (5 failed sweeps in a row) |
| 5 | A device listed under `devices:` that was missing at start can now be seen (checked every 60 s) |

With systemd, `Restart=on-failure` plus a delay avoids a tight loop
while a device is away:

```ini
[Service]
Restart=on-failure
RestartSec=10
RestartSteps=5
RestartMaxDelaySec=300

[Unit]
StartLimitIntervalSec=0
```

---

## CLI reference

```
riotduck scan                            # main detect+capture+identify loop
riotduck devices                         # list discovered SDRs
riotduck ranges                          # configured + predefined ranges
riotduck doctor                          # env / dependency check (probes URH)
riotduck capture                         # one-shot I/Q dump to .cf32
riotduck analyze <cf32>                  # rtl_433 → URH on miss
riotduck replay <session>                # re-feed recorded sweeps through detection
riotduck library list/show               # browse the fingerprint library
riotduck library add/remove              # curate (incl. --from-capture)
riotduck library import/export           # share libraries between machines
riotduck baseline list/show/clear        # inspect persisted baselines
riotduck events list/show                # query the SQLite event store
```

Notable flags:

- `scan --inject-detection FREQ_HZ` — fire one synthetic Detection to
  exercise capture-on-detect without a transmitter
- `replay --k-up N --n-up N --window-size N --plot path.png` —
  detection-param overrides + heatmap rendering
- `analyze --no-urh` — skip URH fallthrough on rtl_433 miss
- `library add --from-capture <cf32>` — read sidecar + run analyzer
  to pre-fill match fields
- `baseline clear --range R --device D --dry-run` — targeted reset

---

## Development

```bash
pip install -e ".[dev]"
pytest -q                             # full test suite (~7 s, 253 tests)
pytest tests/test_dedup.py -v         # specific module
ruff check src/                       # lint
```

The tests cover config loading, FFT/DSP correctness, the detection
state machine + bin-cluster suppression, the dedup tracker
(including cross-agent dedup), the rtl_433 and URH wrappers (mocked
+ one self-skipping end-to-end test against the real URH), the
analyze CLI in both rtl_433 and URH-fallthrough modes, the
fingerprint and analysis agents, the buffered-capture path, the
capture sidecar, persistent baselines, the SQLite event-store sink +
`events` CLI, the library (scoring, CRUD CLI, import/export,
auto-curation), the sweep recorder + replay CLI (+ heatmap), the
classifier (incl. BPSK/QPSK), duplicate-RTL-SDR-serial handling, and
the synthetic SDR backend. No SDR hardware required; the URH
end-to-end test self-skips when URH isn't reachable.

---

## Layout

```
src/riotduck/
  config.py            pydantic models + YAML loader
  events.py            bus payload dataclasses
  bus.py               in-process asyncio pub/sub
  dsp.py               FFT, windowing, decimation, dBFS helpers
  scanner.py           sweep planning + execution
  baseline.py          per-bin rolling stats + state machine
                       + bin-cluster shadow suppression
  dedup.py             re-observation / event tracker
  capture.py           inline I/Q capture on detection
  library.py           fingerprint library + auto-curation tracker
  runner.py            top-level wiring (bus + agents + sinks)
  cli.py               click entry points
  sdr/
    base.py            SDRBackend / SDRSession interfaces
    rtlsdr.py          SoapySDR + pyrtlsdr backends
                       (with #idx disambiguation for duplicate serials)
    hackrf.py          SoapySDR HackRF backend
    fake.py            synthetic emitter SDR (no hardware)
    manager.py         discovery + reservation
  agents/
    base.py            async Agent lifecycle
    scanner_agent.py   one per scanning SDR; per-device single-thread
                       executor for libusb safety; baseline restore/persist;
                       sweep recorder; inject_synthetic_detection;
                       publishes internal.appearance_raw per burst
    fingerprint_agent.py   rtl_433, then URH on miss
    analysis_agent.py  runs when both miss; library lookup; subscribes to
                       identification (record_features) AND
                       internal.appearance_raw (observe_raw); candidate
                       tracker promotes on combined count
  notify/
    base.py            stdout / jsonl / webhook
    sqlite.py          SQLite event store + retention sweeper
  fingerprint/
    rtl_433.py         rtl_433 subprocess wrapper
    urh.py             URH file-mode wrapper (subprocesses into
                       URH's bundled libexec Python)
    _urh_runner.py     driver script executed by URH's Python
  storage/
    files.py           cf32 capture file layout + .meta.json sidecar
    baselines.py       per-(range,device) .npz snapshots
    sweeps.py          chunked .npz per session (record_sweeps=true)
  analysis/
    classifier.py      burst seg + BW + modulation (incl. BPSK/QPSK)
                       + symbol rate
config/
  default.yaml         default user config
  ism_bands.yaml       predefined range library (18 bands)
  fake_profile.yaml    sample synthetic emitter profile
docs/                  GitHub Pages site (riotduck.io)
etc/udev/rules.d/
  99-riotduck.rules    Linux device permissions
tests/                 253 unit tests, no hardware required
```

---

## Legal note

riotduck *records* whatever the attached antenna picks up. Recording
broadcast or licensed traffic for analysis may be regulated in your
jurisdiction; the operator is responsible for compliance. Default
I/Q retention is 14 days (`storage.retain_iq_days`); tune that and
the configured ranges to match your operational and legal
constraints.

---

## License

MIT.
