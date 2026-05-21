# riotduck

SDR-based RF baseline and anomaly detection.

`riotduck` sweeps user-defined frequency ranges with an RTL-SDR (or
HackRF, or both), learns the steady-state spectral baseline, and
alerts when an emitter **appears** (a new transmitter shows up where
the band was quiet) or **disappears** (a previously-reliable emitter
goes silent — e.g., a covert transmitter being removed or jammed).

On a new appearance, riotduck captures I/Q to disk and hands the
suspect frequency off to an identification pipeline (`rtl_433`,
later URH and an unknown-signal analyzer). Repeat detections at the
same frequency are folded into one logical event with a
re-observation / dedup tracker, so a chatty key fob doesn't generate
an alert storm.

See [`specification.md`](specification.md) for the full design and
current status.

## Status

v0.1.8 — Phases 1, 2, and the start of Phase 4 are in. **Validated on
real RTL-SDR hardware** end-to-end: sweep → baseline → dedup →
capture → rtl_433 → URH → unknown-signal analysis → library lookup.
200 unit tests; `pytest -q` runs in ~5 s.

What works today:
- RTL-SDR streaming (via SoapySDR or pyrtlsdr; HackRF via SoapySDR
  not yet hardware-tested but the streaming path is in)
- Per-bin rolling-baseline detection of appearance + disappearance,
  with hysteresis, dedup, and bin-cluster suppression that collapses
  the ±N sidelobes of a strong emitter into one detection
- Pre-detection ring buffer — captures contain the actual burst
  samples, not 400 ms of post-burst noise
- I/Q captures with a `.meta.json` sidecar (sample rate, tune
  center, originating detection) so offline `analyze` works without
  flags
- **Persistent baselines** across restarts (`.npz` per (range,
  device), 24 h max age by default) — restarts skip warmup
- Four-stage identification pipeline:
  1. **rtl_433** for known protocols
  2. **URH** as a second-stage demodulator (file mode, via URH's
     bundled Python) when rtl_433 has no match
  3. **Unknown-signal analyzer**: burst segmentation, bandwidth at
     -3/-6/-20 dB, modulation classification
     (CW/OOK/FSK/FM/BPSK/QPSK via M-th power cyclic test), symbol-
     rate via edge-spacing
  4. **User fingerprint library** — YAML of operator-curated
     entries, scored against the analyzer's output
- Notification sinks: stdout, JSONL, webhook, **SQLite** (indexed
  durable history with retention + a `riotduck events` query CLI)
- Synthetic SDR backend for hardware-free demos and tests

Try it without an SDR:
```bash
pip install -e .
riotduck scan --fake 1 --config config/default.yaml
```

## Install

### System dependencies

```bash
# --- Linux (Debian/Ubuntu) -----------------------------------------
sudo apt install rtl-sdr librtlsdr-dev \
                 hackrf libhackrf-dev \
                 soapysdr-tools \
                 soapysdr-module-rtlsdr \
                 soapysdr-module-hackrf \
                 python3-soapysdr \
                 rtl-433 \
                 urh

# --- macOS (Homebrew) ----------------------------------------------
brew install librtlsdr hackrf soapysdr soapyrtlsdr soapyhackrf rtl_433 urh
```

Everything except SoapySDR is technically optional — riotduck falls
back to `pyrtlsdr` if SoapySDR isn't present, `rtl_433` is only
required when you want named-protocol fingerprinting, and `urh` is
only required if you want the second-stage demodulator to recover
bits when rtl_433 misses. `riotduck doctor` actually executes
`urh_cli --help` (not just a PATH probe) so stale Homebrew leftovers
get flagged immediately.

### Python package

```bash
git clone https://github.com/<your-handle>/riotduck.git
cd riotduck
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"     # dev extras include pytest/ruff/mypy
```

Minimum Python: 3.11. The `dev` extra is only needed if you want to
run the tests; runtime use just needs `pip install -e .`.

### udev (Linux only)

```bash
sudo cp etc/udev/rules.d/99-riotduck.rules /etc/udev/rules.d/
sudo udevadm control --reload
sudo usermod -aG plugdev $USER     # then log out + back in
```

This gives the `plugdev` group access to RTL-SDR and HackRF dongles
so you don't need to run riotduck as root.

## Quick start

```bash
# 1. Confirm the environment sees what it needs.
riotduck doctor

# 2. See discovered SDRs.
riotduck devices

# 3. Browse the predefined ISM / common-allocation range library.
riotduck ranges --predefined

# 4. Run the main detection loop. Ctrl-C to stop.
riotduck scan --config config/default.yaml
```

`config/default.yaml` watches the 433 MHz ISM band and US 902-928 MHz.
Copy it to `~/.config/riotduck/config.yaml` and edit, or keep an
explicit `--config` flag.

## No SDR yet? Use the synthetic backend

```bash
# 1 fake SDR with the built-in emitter profile (keyfob-style 433.92
# burst, steady 915 MHz carrier, drifting 2.44 GHz transmitter).
riotduck scan --fake 1 --config config/default.yaml

# Custom emitter profile:
riotduck scan --fake 1 \
              --fake-profile config/fake_profile.yaml \
              --config config/default.yaml
```

The synthetic backend produces real `complex64` I/Q that flows through
the same scanner → baseline → dedup → capture → fingerprint pipeline,
so detections, captures, and rtl_433 invocations all happen normally.
You'll see something like:

```
[detection.appearance]   ^ ism_433 @ 433.9200 MHz bw=10.0 kHz snr=68.5 dB ...
[detection.disappearance] v ism_433 @ 433.9200 MHz bw=70.0 kHz snr= 0.3 dB ...
[detection.appearance]   ^ ism_433 @ 433.9200 MHz bw=10.0 kHz snr=68.5 dB ...
```

Repeat bursts at the same frequency share an event id — that's the
dedup tracker working. Set `RIOTDUCK_FAKE_DEVICES=2` to exercise
multi-device discovery.

## Offline analysis

`riotduck analyze` runs the identification pipeline against any I/Q
file. The file doesn't need to come from riotduck; rtl_433's test
corpus is a useful regression source.

```bash
# riotduck-produced captures have a .meta.json sidecar — no flags needed.
riotduck analyze captures/2026-05-21/abc.cf32

# Foreign cf32 — supply sample rate (and optionally center).
riotduck analyze capture.cf32 -s 2400000 -f 433920000

riotduck analyze capture.cf32 -s 2400000 --json    # one JSON per hit
riotduck analyze capture.cf32 --no-urh             # rtl_433 only
```

When rtl_433 has no hit, `analyze` falls through to URH and renders
the modulation it inferred plus the first few decoded bit/hex
messages. Exit code is 2 if rtl_433 isn't on `$PATH` (override with
`--binary`); URH unavailability is a soft warning, not a hard fail.

## What you see on a live unknown signal

In a real run against an unknown 433.92 MHz transmitter that rtl_433
couldn't decode, riotduck produces:

```
[detection.appearance]   ^ ism_433 @ 433.9080 MHz bw=8.0 kHz snr=31.1 dB id=3f0094b2 iq=captures/.../3f0094b2....cf32
[identification]         ?? no rtl_433 match det=3f0094b2
[identification]         URH demod: mod=ASK sps=500 n_msg=2 conf=0.50 det=3f0094b2
[analysis.report]        >> analysis: mod=OOK bw_3dB=937 Hz sym_rate=6497 Hz det=3f0094b2
```

The URH line is the second-stage decoder reporting what it recovered
when rtl_433 had no decoder. The analyzer line characterizes the
signal independently. Add a library entry once you know what the
signal is (`library add --from-capture <cf32>`) and future bursts
will publish `Identification(source="library")` with your name on it.

## Configuration

YAML, schema documented in `specification.md` §13. Common knobs:

```yaml
ranges:
  - use: ism_433              # reference the predefined library
  - name: my_local_lpd        # or define a custom range
    f_start: 433.075e+6
    f_end:   434.775e+6
    bin_hz:  2000
    short_burst: true

detection:
  k_up: 8              # std-devs above bin median to trigger appearance
  n_up: 3              # consecutive sweeps required
  n_down: 5            # consecutive sweeps below noise to declare gone
  warmup_min: 60       # sweeps before any alerts fire
  window_size: 300     # rolling baseline depth (per bin)
  min_freq_tolerance_hz: 5000   # dedup floor (wider for wideband signals)

orchestrator:
  re_observation_s: 30          # repeat-detection fold window
  capture_ms: 500               # I/Q captured per appearance

identification:
  rtl_433:
    enabled: true
    binary: rtl_433
  urh:
    enabled: true               # second-stage demod on rtl_433 miss
    binary: urh_cli

library:
  enabled: true
  path: library.yaml
  suggest_new: true             # paste-ready YAML in analysis notes

notify:
  - sink: stdout
  - sink: jsonl
    path: events.jsonl
  - sink: sqlite
    path: riotduck.db           # indexed, queryable via `events`
  - sink: webhook
    url: https://hooks.example.com/riotduck

storage:
  captures_dir: captures
  baselines_dir: baselines
  baseline_persist: true        # restarts skip warmup
  baseline_max_age_s: 86400
  retain_events_days: 90
```

## CLI

```
riotduck scan                       # main detect+capture+identify loop
riotduck devices                    # list discovered SDRs
riotduck ranges                     # configured + predefined ranges
riotduck doctor                     # env / dependency check (probes URH)
riotduck capture                    # one-shot I/Q dump to .cf32
riotduck analyze <cf32>             # offline rtl_433 → URH → analyzer
riotduck library list/show          # browse the fingerprint library
riotduck library add/remove         # curate (incl. --from-capture)
riotduck library import/export      # share libraries between machines
riotduck baseline list/show/clear   # inspect persisted baselines
riotduck events list/show           # query the SQLite event store
```

Flags on `scan` and `devices`:
- `--fake N` — bring up N synthetic SDRs
- `--fake-profile <yaml>` — emitter profile for the synthetic SDR
- `--config <path>` — override the user config

Flags on `analyze`:
- `-s / --samp-rate`, `-f / --center` — required if no sidecar
- `--no-urh` — skip URH fallthrough on rtl_433 miss
- `--json` — one JSON object per hit on stdout

## Development

```bash
pip install -e ".[dev]"
pytest -q                                  # full test suite (~2 s)
pytest tests/test_dedup.py -v              # specific module
ruff check src/                            # lint
```

The tests cover config loading, FFT/DSP correctness, the detection
state machine + bin-cluster suppression, the dedup tracker, the
rtl_433 and URH wrappers (mocked subprocess for unit tests + one
self-skipping end-to-end test against the real URH if installed),
the analyze CLI in both rtl_433 and URH-fallthrough modes, the
fingerprint and analysis agents, the buffered-capture path, the
capture sidecar, persistent baselines (snapshot round-trip + shape
guard), the SQLite event-store sink + `events` CLI, the library
(scoring, CRUD CLI, import/export), the notification sinks, the
classifier (burst segmentation, bandwidth, modulation including
BPSK/QPSK, symbol rate on synthesized signals), and the synthetic
SDR backend. They do not require SDR hardware; the URH end-to-end
test self-skips when URH isn't reachable.

## Layout

```
src/riotduck/
  config.py            # pydantic models + YAML loader
  events.py            # bus payload dataclasses
  bus.py               # in-process asyncio pub/sub
  dsp.py               # FFT, windowing, decimation, dBFS helpers
  scanner.py           # sweep planning + execution
  baseline.py          # per-bin rolling stats + state machine
                       #   + bin-cluster shadow suppression
  dedup.py             # re-observation / event tracker
  capture.py           # inline I/Q capture on detection
  library.py           # user fingerprint library (load/save/match)
  runner.py            # top-level wiring (bus + agents + sinks)
  cli.py               # click entry points
  sdr/
    base.py            # SDRBackend / SDRSession interfaces
    rtlsdr.py          # SoapySDR + pyrtlsdr backends
    hackrf.py          # SoapySDR HackRF backend
    fake.py            # synthetic emitter SDR (no hardware)
    manager.py         # discovery + reservation
  agents/
    base.py            # async Agent lifecycle
    scanner_agent.py   # one per scanning SDR; restores + persists baselines
    fingerprint_agent.py   # rtl_433, then URH on miss
    analysis_agent.py  # runs on rtl_433+URH misses; library lookup
  notify/
    base.py            # stdout / jsonl / webhook
    sqlite.py          # SQLite event store + retention sweeper
  fingerprint/
    rtl_433.py         # rtl_433 subprocess wrapper
    urh.py             # URH file-mode wrapper (subprocesses into
                       #   URH's bundled libexec Python)
    _urh_runner.py     # driver script executed by URH's Python
  storage/
    files.py           # cf32 capture file layout + .meta.json sidecar
    baselines.py       # per-(range,device) .npz snapshots
  analysis/
    classifier.py      # burst seg + BW + modulation (incl. BPSK/QPSK)
                       #   + symbol rate
config/
  default.yaml         # default user config
  ism_bands.yaml       # predefined range library (18 bands)
  fake_profile.yaml    # sample synthetic emitter profile
etc/udev/rules.d/
  99-riotduck.rules    # Linux device permissions
tests/                 # 200 unit tests, no hardware required
```

## Legal note

riotduck *records* whatever the attached antenna picks up. Recording
broadcast or licensed traffic for analysis may be regulated in your
jurisdiction; the operator is responsible for compliance. Default
I/Q retention is 14 days (`storage.retain_iq_days`); tune that and
the configured ranges to match your operational and legal constraints.

## License

MIT.
