"""riotduck CLI."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path

import click
from loguru import logger
from rich.console import Console
from rich.table import Table

from riotduck.config import Config, load_config, load_predefined_ranges
from riotduck.runner import run_scan
from riotduck.sdr.manager import DeviceManager

console = Console()


def _apply_fake_env(n: int | None, profile: str | None) -> None:
    """Apply --fake / --fake-profile to the env vars the backend reads."""
    if n is not None:
        os.environ["RIOTDUCK_FAKE_DEVICES"] = str(n)
    if profile:
        os.environ["RIOTDUCK_FAKE_PROFILE"] = profile


def _resolve_config(path: str | None) -> Config:
    if path:
        p = Path(path)
    else:
        # Prefer user config; fall back to bundled default.
        user_path = Path.home() / ".config" / "riotduck" / "config.yaml"
        bundled = Path(__file__).parent.parent.parent / "config" / "default.yaml"
        p = user_path if user_path.exists() else bundled
    logger.info("loading config: {}", p)
    return load_config(p)


@click.group()
@click.option("--log-level", default="INFO", show_default=True)
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.pass_context
def main(ctx: click.Context, log_level: str, config_path: str | None) -> None:
    """riotduck — RF baseline + anomaly detection."""
    logger.remove()
    logger.add(sys.stderr, level=log_level.upper())
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path


@main.command()
@click.option("--fake", "fake_n", type=int, default=None,
              help="Use N synthetic SDRs (no hardware needed).")
@click.option("--fake-profile", type=click.Path(exists=True), default=None,
              help="YAML profile of emitters for the fake SDR.")
@click.option("--inject-detection", "inject_detection_hz", type=float, default=None,
              help="Fire one synthetic Detection at this frequency (Hz) after "
                   "--inject-after seconds, on the first ScannerAgent. Exercises "
                   "capture-on-detect end-to-end without a real transmitter.")
@click.option("--inject-after", "inject_after_s", type=float, default=10.0,
              show_default=True,
              help="Delay before the synthetic Detection fires (seconds).")
@click.option("--inject-range", "inject_range", default=None,
              help="Range name to inject into. Default: agent's first range.")
@click.pass_context
def scan(
    ctx: click.Context, fake_n: int | None, fake_profile: str | None,
    inject_detection_hz: float | None, inject_after_s: float,
    inject_range: str | None,
) -> None:
    """Run the continuous scan + detect + notify loop."""
    _apply_fake_env(fake_n, fake_profile)
    cfg = _resolve_config(ctx.obj.get("config_path"))
    rc = 0
    try:
        rc = asyncio.run(run_scan(
            cfg,
            inject_detection_hz=inject_detection_hz,
            inject_after_s=inject_after_s,
            inject_range=inject_range,
        ))
    except KeyboardInterrupt:
        pass
    if rc:
        sys.exit(rc)


@main.command()
@click.option("--fake", "fake_n", type=int, default=None,
              help="Include N synthetic SDRs in the listing.")
def devices(fake_n: int | None) -> None:
    """List discovered SDRs."""
    _apply_fake_env(fake_n, None)
    mgr = DeviceManager()
    recs = mgr.discover()
    if not recs:
        console.print("[red]No SDR devices found.[/red]")
        return
    t = Table(title="SDR devices")
    t.add_column("serial")
    t.add_column("type")
    t.add_column("driver")
    t.add_column("tuning (MHz)")
    t.add_column("sample rates (MS/s)")
    t.add_column("gain stages")
    for r in recs:
        lo, hi = r.info.tuning_range_hz
        t.add_row(
            r.info.serial or "(unknown)",
            r.info.type,
            r.info.driver,
            f"{lo/1e6:.1f}–{hi/1e6:.1f}",
            ", ".join(f"{s/1e6:g}" for s in r.info.samp_rates),
            ", ".join(r.info.gain_stages) or "-",
        )
    console.print(t)


@main.command()
@click.option("--predefined", is_flag=True, help="Show only predefined library")
@click.pass_context
def ranges(ctx: click.Context, predefined: bool) -> None:
    """List configured + predefined ranges."""
    lib = load_predefined_ranges()
    t = Table(title="Predefined ranges")
    t.add_column("name")
    t.add_column("start (MHz)")
    t.add_column("end (MHz)")
    t.add_column("bin (kHz)")
    t.add_column("short_burst")
    t.add_column("description")
    for name in sorted(lib.keys()):
        e = lib[name]
        t.add_row(
            name,
            f"{e['f_start']/1e6:.3f}",
            f"{e['f_end']/1e6:.3f}",
            f"{e.get('bin_hz', 4000)/1e3:g}",
            str(bool(e.get("short_burst", False))),
            e.get("description", ""),
        )
    console.print(t)

    if predefined:
        return

    try:
        cfg = _resolve_config(ctx.obj.get("config_path"))
    except Exception as e:
        console.print(f"[yellow]Could not load user config: {e}[/yellow]")
        return
    t2 = Table(title="Configured ranges")
    t2.add_column("name")
    t2.add_column("start (MHz)")
    t2.add_column("end (MHz)")
    t2.add_column("bin (kHz)")
    t2.add_column("short_burst")
    for r in cfg.ranges:
        # After load_config, refs are resolved to RangeConfig already.
        rc = r  # type: ignore[assignment]
        t2.add_row(
            rc.name,
            f"{rc.f_start/1e6:.3f}",
            f"{rc.f_end/1e6:.3f}",
            f"{rc.bin_hz/1e3:g}",
            str(rc.short_burst),
        )
    console.print(t2)


@main.command()
def doctor() -> None:
    """Check the environment: SDR backends, rtl_433, urh_cli, perms."""
    from riotduck.fingerprint.rtl_433 import (
        RTL_433_MIN_RECOMMENDED,
        get_rtl_433_info,
    )
    from riotduck.sdr.hackrf import hackrf_available
    from riotduck.sdr.rtlsdr import rtlsdr_available

    OK = "[green]ok[/green]"
    WARN = "[yellow]warn[/yellow]"
    MISSING = "[red]missing[/red]"

    t = Table(title="riotduck doctor")
    t.add_column("check")
    t.add_column("status")
    t.add_column("notes")

    t.add_row("RTL-SDR backend",
              OK if rtlsdr_available() else MISSING,
              "SoapySDR or pyrtlsdr")
    t.add_row("HackRF backend",
              OK if hackrf_available() else MISSING,
              "SoapySDR with hackrf driver")

    # rtl_433 — version + alternative-install detection.
    info = get_rtl_433_info()
    if not info.installed:
        t.add_row("rtl_433 binary", MISSING, "needed for fingerprinting")
    else:
        notes: list[str] = []
        status = OK
        if info.version is None:
            status = WARN
            notes.append(info.error or "version unparseable")
        else:
            notes.append(f"v{info.version_str}")
            if info.is_stale:
                status = WARN
                min_v = ".".join(str(x) for x in RTL_433_MIN_RECOMMENDED)
                notes.append(f"[yellow]old (< {min_v} recommended)[/yellow]")
        notes.append(info.path or "")
        t.add_row("rtl_433 binary", status, " · ".join(notes))
        for shadow in info.shadows:
            from riotduck.fingerprint.rtl_433 import probe_rtl_433_version
            sv = probe_rtl_433_version(shadow)
            sv_str = f"v{sv[0]}.{sv[1]:02d}" if sv else "?"
            # If the alternative is *newer* than the active binary,
            # warn — the user is probably running the wrong one.
            newer = sv is not None and info.version is not None and sv > info.version
            t.add_row(
                "rtl_433 alt install",
                WARN if newer else "[dim]info[/dim]",
                f"{sv_str} at {shadow}"
                + (" [yellow](newer than active)[/yellow]" if newer else ""),
            )

    # urh_cli — presence isn't enough; the file can be a stale Homebrew
    # leftover whose shebang points to a since-uninstalled Python. Try
    # to execute it (with a no-op flag) and capture the failure.
    urh_path = shutil.which("urh_cli")
    if urh_path is None:
        t.add_row("urh_cli binary", MISSING, "optional, URH-based demod")
    else:
        import subprocess
        try:
            r = subprocess.run(
                [urh_path, "--help"],
                capture_output=True, text=True, timeout=5,
            )
            if r.returncode == 0:
                t.add_row("urh_cli binary", OK,
                          f"optional, URH-based demod · {urh_path}")
            else:
                # urh_cli usually exits 2 when --help is unrecognized;
                # treat any non-crash exit as "responds, probably OK".
                tail = (r.stderr or r.stdout).strip().splitlines()[-1] \
                    if (r.stderr or r.stdout) else ""
                t.add_row("urh_cli binary", WARN,
                          f"exit {r.returncode} on --help — {tail[:60]}")
        except (OSError, subprocess.SubprocessError) as e:
            # Most useful failure: bad interpreter (stale shebang).
            t.add_row(
                "urh_cli binary", WARN,
                f"[yellow]not executable[/yellow]: {e} · {urh_path}",
            )

    mgr = DeviceManager()
    recs = mgr.discover()
    t.add_row("Devices discovered",
              OK if recs else MISSING,
              f"{len(recs)} device(s)")
    # Surface duplicate factory-default serials — common with two
    # un-flashed RTL-SDR dongles. The backend already disambiguates
    # them with #<idx> suffixes, but the user typically wants to flash
    # unique serials for stable device addressing.
    raw_serials = [
        r.info.extra.get("raw_serial", r.info.serial)
        for r in recs if r.info.extra
    ]
    dup_raws = {s for s in raw_serials if raw_serials.count(s) > 1}
    for raw in sorted(dup_raws):
        t.add_row(
            "RTL-SDR duplicate serial",
            WARN,
            f"{sum(1 for s in raw_serials if s == raw)} dongles share "
            f"serial {raw!r}; addressable via #<idx>. "
            "Flash unique IDs with: rtl_eeprom -d <idx> -s <new_serial>",
        )

    console.print(t)


@main.command()
@click.option("--center", "-f", "center", type=float, required=True, help="Center freq Hz")
@click.option("--samp-rate", "-s", "samp_rate", type=float, default=2.4e6, show_default=True)
@click.option("--duration", "-t", "duration", type=float, default=1.0, show_default=True, help="Seconds")
@click.option("--serial", default=None, help="Device serial; default first found")
@click.option("--out", "-o", "out_path", type=click.Path(), required=True, help="Output .cf32 file")
def capture(center: float, samp_rate: float, duration: float, serial: str | None, out_path: str) -> None:
    """One-shot I/Q capture to a complex64 file."""
    import numpy as np

    mgr = DeviceManager()
    recs = mgr.discover()
    if not recs:
        console.print("[red]No SDR found.[/red]")
        sys.exit(1)
    target_serial = serial or recs[0].info.serial
    sess = mgr.acquire(target_serial, holder="capture-cli")
    try:
        actual = sess.set_samp_rate(samp_rate)
        sess.set_center_hz(center)
        sess.set_gain({"tuner": 28.0})
        n = int(actual * duration)
        console.print(f"capturing {n} samples @ {actual/1e6:.3f} MS/s, {center/1e6:.4f} MHz")
        iq = sess.read_iq(n)
        np.asarray(iq, dtype=np.complex64).tofile(out_path)
        console.print(f"wrote {len(iq)} samples to {out_path}")
    finally:
        mgr.release(target_serial, sess)


@main.command()
@click.argument("iq_path", type=click.Path(exists=True))
@click.option("--samp-rate", "-s", "samp_rate", type=float, default=None,
              help="Sample rate in Hz. Auto-loaded from .meta.json sidecar if absent.")
@click.option("--center", "-f", "center", type=float, default=None,
              help="Tune-center frequency in Hz. Auto-loaded from sidecar if absent.")
@click.option("--binary", default=None,
              help="Override rtl_433 binary path; defaults to first on PATH.")
@click.option("--urh-binary", default=None,
              help="Override urh_cli binary path; defaults to first on PATH.")
@click.option("--no-urh", is_flag=True,
              help="Skip URH fallthrough even if URH is reachable.")
@click.option("--timeout", "timeout_s", type=float, default=60.0, show_default=True,
              help="Per-tool timeout in seconds.")
@click.option("--json", "json_out", is_flag=True,
              help="Print one JSON object per identification on stdout.")
@click.pass_context
def analyze(ctx: click.Context, iq_path: str, samp_rate: float | None,
            center: float | None, binary: str | None,
            urh_binary: str | None, no_urh: bool,
            timeout_s: float, json_out: bool) -> None:
    """Offline: run the identification pipeline against an I/Q file.

    riotduck writes a .meta.json sidecar next to every capture; if
    present, `samp_rate` and `center` come from it automatically.
    For captures from other tools, supply -s / -f explicitly.

    Example:

        riotduck analyze capture.cf32                  # uses sidecar
        riotduck analyze capture.cf32 -s 2400000       # override SR
    """
    import json as _json

    from riotduck.config import IdToolConfig
    from riotduck.fingerprint.rtl_433 import run_on_file
    from riotduck.storage.files import read_capture_meta

    # Sidecar fallback for samp_rate / center.
    if samp_rate is None or center is None:
        meta = read_capture_meta(iq_path)
        if meta is not None:
            if samp_rate is None and meta.get("samp_rate"):
                samp_rate = float(meta["samp_rate"])
            if center is None and meta.get("capture_center_hz"):
                center = float(meta["capture_center_hz"])
            if not json_out:
                console.print(
                    f"[dim]loaded from sidecar:[/dim] sr={samp_rate}, "
                    f"center={center}"
                )

    if samp_rate is None:
        console.print(
            "[red]no sample rate available[/red]: no .meta.json sidecar "
            "and no --samp-rate / -s flag."
        )
        sys.exit(2)

    cfg = ctx.obj.get("config_path")
    try:
        loaded = _resolve_config(cfg) if cfg else None
    except Exception:
        loaded = None

    bin_name = (
        binary
        or (loaded.identification.rtl_433.binary if loaded else None)
        or "rtl_433"
    )
    extra = list(
        loaded.identification.rtl_433.extra_args
        if loaded
        else IdToolConfig().extra_args
    )

    if shutil.which(bin_name) is None:
        console.print(
            f"[red]rtl_433 binary not found:[/red] {bin_name}. "
            "Install it (apt install rtl-433 / brew install rtl_433) or "
            "pass --binary."
        )
        sys.exit(2)

    console.print(
        f"[cyan]rtl_433[/cyan] on {iq_path} "
        f"(sr={samp_rate/1e6:.3f} MS/s"
        + (f", center={center/1e6:.4f} MHz" if center else "")
        + ")"
    )
    result = run_on_file(
        iq_path,
        samp_rate=samp_rate,
        binary=bin_name,
        center_hz=center,
        extra_args=extra,
        timeout_s=timeout_s,
    )

    if result.returncode != 0 and result.returncode > -10:
        console.print(f"[yellow]rtl_433 exited {result.returncode}[/yellow]")
    if result.stderr.strip() and not json_out:
        console.print(
            "[dim]stderr (tail):[/dim] "
            + result.stderr.strip().splitlines()[-1]
        )

    if result.hits:
        if json_out:
            for h in result.hits:
                print(_json.dumps({
                    "source": "rtl_433",
                    "model": h.model,
                    "decoded": h.decoded,
                    "confidence": h.confidence,
                }))
            return
        t = Table(title=f"rtl_433 hits ({len(result.hits)})")
        t.add_column("model")
        t.add_column("fields")
        for h in result.hits:
            # Drop fields that are mostly noise for human reading.
            skip = {"time", "model", "mod", "freq", "freq1", "freq2", "rssi",
                    "snr", "noise"}
            kv = ", ".join(f"{k}={v}" for k, v in h.decoded.items() if k not in skip)
            t.add_row(h.model, kv)
        console.print(t)
        return

    # rtl_433 missed — try URH if available and not disabled.
    if no_urh:
        if json_out:
            print(_json.dumps({"hits": [], "returncode": result.returncode}))
        else:
            console.print("[yellow]no rtl_433 hits[/yellow] (URH skipped)")
        return

    urh_bin = (
        urh_binary
        or (loaded.identification.urh.binary if loaded else None)
        or "urh_cli"
    )
    from riotduck.fingerprint.urh import _find_urh_python
    from riotduck.fingerprint.urh import run_on_file as urh_run_on_file
    if _find_urh_python(urh_bin) is None:
        if json_out:
            print(_json.dumps({"hits": [], "returncode": result.returncode,
                               "urh": "unreachable"}))
        else:
            console.print(
                "[yellow]no rtl_433 hits[/yellow] · "
                "[dim]URH not reachable; install/repair via `brew install urh`[/dim]"
            )
        return

    if not json_out:
        console.print(f"[cyan]URH[/cyan] fallback on {iq_path}")
    urh_hits = urh_run_on_file(
        iq_path, samp_rate=samp_rate, binary=urh_bin, timeout_s=timeout_s,
    )

    if not urh_hits:
        if json_out:
            print(_json.dumps({"hits": [], "returncode": result.returncode,
                               "urh": "no_hit"}))
        else:
            console.print("[yellow]no URH hit either[/yellow]")
        return

    if json_out:
        for h in urh_hits:
            print(_json.dumps({
                "source": "urh",
                "modulation": h.modulation,
                "samples_per_symbol": h.samples_per_symbol,
                "center": h.center,
                "noise_threshold": h.noise_threshold,
                "messages": [
                    {"bits": m.bits, "hex": m.hex, "len": m.bit_count}
                    for m in h.messages
                ],
                "confidence": h.confidence,
            }))
        return

    t = Table(title=f"URH demod ({len(urh_hits[0].messages)} message(s))")
    t.add_column("#")
    t.add_column("len")
    t.add_column("hex (head)")
    t.add_column("bits (head)")
    h = urh_hits[0]
    console.print(
        f"[bold]URH:[/bold] mod={h.modulation} sps={h.samples_per_symbol} "
        f"center={h.center:.3f}" + (f" noise={h.noise_threshold:.4f}"
                                    if h.noise_threshold is not None else "")
    )
    for i, m in enumerate(h.messages[:16]):
        t.add_row(
            str(i), str(m.bit_count),
            m.hex[:32] + ("…" if len(m.hex) > 32 else ""),
            m.bits[:48] + ("…" if len(m.bits) > 48 else ""),
        )
    console.print(t)
    if len(h.messages) > 16:
        console.print(f"[dim]+ {len(h.messages) - 16} more messages[/dim]")


@main.command()
@click.argument("session_dir", type=click.Path(exists=True))
@click.option("--k-up", type=float, default=None,
              help="Override DetectionConfig.k_up (std-devs above bin median).")
@click.option("--n-up", type=int, default=None,
              help="Override DetectionConfig.n_up (consecutive sweeps).")
@click.option("--n-down", type=int, default=None)
@click.option("--warmup-min", type=int, default=None)
@click.option("--window-size", type=int, default=None)
@click.option("--weak-signal-db", type=float, default=None)
@click.option("--cluster-suppression/--no-cluster-suppression", default=None)
@click.option("--limit", type=int, default=200, show_default=True,
              help="Max detections to print.")
@click.option("--json", "json_out", is_flag=True,
              help="Print one JSON object per detection on stdout.")
@click.option("--plot", "plot_path", type=click.Path(), default=None,
              help="Render a time×frequency heatmap of the session "
                   "to this PNG path; detection markers overlaid.")
@click.option("--plot-power-min", type=float, default=None,
              help="Lower color-scale bound in dBFS (default: 5th pctile).")
@click.option("--plot-power-max", type=float, default=None,
              help="Upper color-scale bound in dBFS (default: 99th pctile).")
@click.pass_context
def replay(  # noqa: PLR0913 — CLI surface mirrors detection knobs
    ctx: click.Context, session_dir: str, k_up: float | None,
    n_up: int | None, n_down: int | None, warmup_min: int | None,
    window_size: int | None, weak_signal_db: float | None,
    cluster_suppression: bool | None, limit: int, json_out: bool,
    plot_path: str | None, plot_power_min: float | None,
    plot_power_max: float | None,
) -> None:
    """Re-feed a recorded sweep session through detection.

    Tune detection params against a real-spectrum corpus without
    re-scanning. Recordings come from a normal `riotduck scan` with
    `storage.record_sweeps: true`.

    \b
    Example: tighter k_up than the live run used:
        riotduck replay sweeps/ism_433__rtl-001__2026-05-21T17-30-00 --k-up 10
    """
    import json as _json
    from riotduck.baseline import BaselineEngine
    from riotduck.config import DetectionConfig, RangeConfig
    from riotduck.storage.sweeps import iter_frames, load_session

    sess = load_session(session_dir)
    if sess is None:
        console.print(f"[red]not a sweep session:[/red] no manifest at {session_dir}")
        sys.exit(1)

    # Start from the user's current detection config (if available)
    # so untouched knobs match the live run's behavior.
    cfg_path = ctx.obj.get("config_path") if ctx.obj else None
    try:
        loaded = _resolve_config(cfg_path) if cfg_path else None
    except Exception:
        loaded = None
    det_cfg = (loaded.detection if loaded else DetectionConfig()).model_copy()
    if k_up is not None:
        det_cfg.k_up = k_up
    if n_up is not None:
        det_cfg.n_up = n_up
    if n_down is not None:
        det_cfg.n_down = n_down
    if warmup_min is not None:
        det_cfg.warmup_min = warmup_min
    if window_size is not None:
        det_cfg.window_size = window_size
    if weak_signal_db is not None:
        det_cfg.weak_signal_db = weak_signal_db
    if cluster_suppression is not None:
        det_cfg.cluster_suppression = cluster_suppression

    rng_cfg = RangeConfig(
        name=sess.range_name,
        f_start=float(sess.freqs_hz[0]),
        f_end=float(sess.freqs_hz[-1]),
        bin_hz=sess.bin_hz,
    )
    engine = BaselineEngine(range_cfg=rng_cfg, detect_cfg=det_cfg)

    if not json_out:
        console.print(
            f"[cyan]replay[/cyan] {sess.path} · {sess.n_frames} frames · "
            f"range={sess.range_name} · device={sess.device_serial}"
        )
        console.print(
            f"[dim]detection:[/dim] k_up={det_cfg.k_up} n_up={det_cfg.n_up} "
            f"n_down={det_cfg.n_down} warmup_min={det_cfg.warmup_min} "
            f"window_size={det_cfg.window_size} weak_signal_db={det_cfg.weak_signal_db}"
        )

    import numpy as np
    detections: list = []
    frames_seen = 0
    # When --plot is requested we need the full power-vs-time matrix.
    # Otherwise we stream to keep memory flat for long sessions.
    plot_power: list[np.ndarray] = []
    plot_ts: list[float] = []
    plot_requested = plot_path is not None

    for frame in iter_frames(sess):
        frames_seen += 1
        if plot_requested:
            plot_power.append(np.asarray(frame.power_dbfs, dtype=np.float32))
            plot_ts.append(frame.ts)
        for d in engine.ingest(frame):
            detections.append(d)
            if not plot_requested and len(detections) >= limit:
                break
        if not plot_requested and len(detections) >= limit:
            break

    if json_out:
        for d in detections:
            print(_json.dumps({
                "id": d.id, "type": d.type, "ts": d.ts,
                "range_name": d.range_name,
                "center_hz": d.center_hz, "bw_hz": d.bw_hz,
                "power_dbfs": d.power_dbfs, "snr_db": d.snr_db,
            }))
        return

    if not detections:
        console.print(
            f"[yellow]no detections[/yellow] in {frames_seen} frames"
        )
        return

    t = Table(title=f"replay detections ({len(detections)})")
    t.add_column("type")
    t.add_column("when")
    t.add_column("center (MHz)")
    t.add_column("bw (kHz)")
    t.add_column("snr (dB)")
    t.add_column("id")
    import datetime as _dt
    for d in detections:
        t.add_row(
            "^" if d.type == "appearance" else "v",
            _dt.datetime.fromtimestamp(d.ts).strftime("%H:%M:%S"),
            f"{d.center_hz/1e6:.4f}",
            f"{d.bw_hz/1e3:.1f}",
            f"{d.snr_db:.1f}",
            d.id[:8],
        )
    console.print(t)
    if len(detections) == limit and not plot_requested:
        console.print(f"[dim](limit {limit} reached; pass --limit higher to see more)[/dim]")

    if plot_requested:
        try:
            _render_replay_plot(
                plot_path,
                ts=np.asarray(plot_ts, dtype=np.float64),
                power=np.stack(plot_power) if plot_power else np.empty((0, 0)),
                freqs_hz=sess.freqs_hz,
                detections=detections,
                power_min=plot_power_min,
                power_max=plot_power_max,
                title=f"{sess.range_name} · {sess.device_serial}",
            )
            console.print(f"[green]heatmap written:[/green] {plot_path}")
        except ImportError as e:
            console.print(
                f"[red]matplotlib not installed:[/red] {e}. "
                "Install with `pip install -e .[plot]` or `pip install matplotlib`."
            )
            sys.exit(2)


def _render_replay_plot(
    out_path: str,
    *,
    ts: "np.ndarray",        # type: ignore[name-defined]
    power: "np.ndarray",     # type: ignore[name-defined]  (n_frames, n_bins)
    freqs_hz: "np.ndarray",  # type: ignore[name-defined]
    detections: list,
    power_min: float | None,
    power_max: float | None,
    title: str,
) -> None:
    """Render a time × frequency PSD heatmap + detection scatter overlay."""
    import numpy as np
    import matplotlib

    matplotlib.use("Agg")           # no display needed for file output
    import matplotlib.pyplot as plt

    if power.size == 0:
        raise RuntimeError("no frames to plot")

    vmin = power_min if power_min is not None else float(np.percentile(power, 5))
    vmax = power_max if power_max is not None else float(np.percentile(power, 99))

    # Use frame index for the time axis; absolute timestamps span a huge
    # range that makes matplotlib's default formatter ugly. We label the
    # ends with wall-clock times.
    fig, ax = plt.subplots(figsize=(11, 6), dpi=120)
    im = ax.imshow(
        power.T,                # rows = frequency, cols = time
        aspect="auto",
        origin="lower",
        interpolation="nearest",
        extent=[0, power.shape[0], freqs_hz[0] / 1e6, freqs_hz[-1] / 1e6],
        vmin=vmin, vmax=vmax,
        cmap="viridis",
    )
    cbar = fig.colorbar(im, ax=ax, pad=0.01)
    cbar.set_label("power (dBFS)")
    ax.set_xlabel("frame #")
    ax.set_ylabel("frequency (MHz)")

    # Overlay detection markers — small circles at (frame_idx, center_MHz).
    # We resolve frame index by binary-searching the timestamp array.
    if detections:
        det_ts = np.asarray([d.ts for d in detections])
        # Map ts -> nearest frame index.
        det_idx = np.searchsorted(ts, det_ts).clip(0, max(len(ts) - 1, 0))
        det_freq_mhz = np.asarray([d.center_hz for d in detections]) / 1e6
        det_color = ["#ff5050" if d.type == "appearance" else "#5080ff"
                     for d in detections]
        ax.scatter(det_idx, det_freq_mhz, c=det_color, s=30, edgecolor="white",
                   linewidth=0.6, label="detections")
        ax.legend(loc="upper right", framealpha=0.85)

    import datetime as _dt
    t0 = _dt.datetime.fromtimestamp(float(ts[0])).strftime("%Y-%m-%d %H:%M:%S")
    t1 = _dt.datetime.fromtimestamp(float(ts[-1])).strftime("%H:%M:%S")
    ax.set_title(f"{title}    {t0}  →  {t1}    ({power.shape[0]} frames)")

    fig.tight_layout()
    fig.savefig(out_path)
    plt.close(fig)


@main.group()
def baseline() -> None:
    """Inspect and manage persisted baselines (the .npz snapshots
    ScannerAgents write under `storage.baselines_dir`)."""


def _resolve_baselines_dir(ctx: click.Context, explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    cfg_path = ctx.obj.get("config_path") if ctx.obj else None
    try:
        cfg = _resolve_config(cfg_path) if cfg_path else None
    except Exception:
        cfg = None
    if cfg is not None:
        return Path(cfg.storage.baselines_dir)
    return Path("baselines")


def _resolve_max_age_s(ctx: click.Context) -> float:
    cfg_path = ctx.obj.get("config_path") if ctx.obj else None
    try:
        cfg = _resolve_config(cfg_path) if cfg_path else None
    except Exception:
        cfg = None
    return cfg.storage.baseline_max_age_s if cfg is not None else 24 * 3600.0


def _fmt_age(age_s: float | None) -> str:
    if age_s is None:
        return "[red]?[/red]"
    if age_s < 60:
        return f"{age_s:.0f}s"
    if age_s < 3600:
        return f"{age_s/60:.1f}m"
    if age_s < 86400:
        return f"{age_s/3600:.1f}h"
    return f"{age_s/86400:.1f}d"


@baseline.command("list")
@click.option("--path", "dir_path", default=None,
              help="Baselines dir; default from config (storage.baselines_dir).")
@click.pass_context
def baseline_list(ctx: click.Context, dir_path: str | None) -> None:
    """List saved baseline snapshots with freshness."""
    from riotduck.storage.baselines import list_baselines
    d = _resolve_baselines_dir(ctx, dir_path)
    infos = list_baselines(d)
    if not infos:
        console.print(f"[yellow]no baselines saved[/yellow] under {d}")
        return
    max_age = _resolve_max_age_s(ctx)
    t = Table(title=f"baselines — {d}")
    t.add_column("range")
    t.add_column("device")
    t.add_column("age")
    t.add_column("status")
    t.add_column("bins")
    t.add_column("filled/window")
    t.add_column("range (MHz)")
    t.add_column("size")
    for info in infos:
        if info.age_s is None:
            status = "[red]no ts[/red]"
        elif info.age_s > max_age:
            status = "[yellow]stale[/yellow]"
        elif info.ring_filled < info.window_size:
            status = "[cyan]warming[/cyan]"
        else:
            status = "[green]fresh[/green]"
        if info.f_start_hz is not None and info.f_end_hz is not None:
            freq_range = f"{info.f_start_hz/1e6:.3f}–{info.f_end_hz/1e6:.3f}"
        else:
            freq_range = "-"
        kb = info.size_bytes / 1024.0
        size_s = f"{kb:.0f}K" if kb < 1024 else f"{kb/1024:.1f}M"
        t.add_row(
            info.range_slug, info.device_slug or "-",
            _fmt_age(info.age_s), status,
            str(info.n_bins),
            f"{info.ring_filled}/{info.window_size}",
            freq_range, size_s,
        )
    console.print(t)


@baseline.command("show")
@click.argument("range_name")
@click.option("--device", "device_serial", default=None,
              help="Disambiguate when multiple devices saved this range.")
@click.option("--path", "dir_path", default=None,
              help="Baselines dir; default from config.")
@click.pass_context
def baseline_show(
    ctx: click.Context, range_name: str, device_serial: str | None,
    dir_path: str | None,
) -> None:
    """Show full detail for one saved baseline."""
    import numpy as np
    from riotduck.storage.baselines import find_baselines, load_baseline
    d = _resolve_baselines_dir(ctx, dir_path)
    matches = find_baselines(d, range_name=range_name, device_serial=device_serial)
    if not matches:
        console.print(
            f"[red]no baseline[/red] matching range={range_name!r}"
            + (f" device={device_serial!r}" if device_serial else "")
            + f" in {d}"
        )
        sys.exit(1)
    if len(matches) > 1 and device_serial is None:
        console.print(
            f"[yellow]{len(matches)} baselines[/yellow] match range "
            f"{range_name!r}; specify --device to pick one:"
        )
        for m in matches:
            console.print(f"  - {m.device_slug}")
        sys.exit(1)
    info = matches[0]
    snap = load_baseline(info.path)
    if snap is None:
        console.print(f"[red]failed to load[/red] {info.path}")
        sys.exit(1)
    console.print(f"[bold]{info.range_slug}[/bold] @ device {info.device_slug or '?'}")
    console.print(f"  file:           {info.path}")
    console.print(f"  saved:          {_fmt_age(info.age_s)} ago")
    console.print(f"  bins:           {info.n_bins}")
    if info.f_start_hz is not None and info.f_end_hz is not None:
        bin_hz = (info.f_end_hz - info.f_start_hz) / max(info.n_bins - 1, 1)
        console.print(
            f"  freq range:     {info.f_start_hz/1e6:.4f} – "
            f"{info.f_end_hz/1e6:.4f} MHz  (bin ≈ {bin_hz/1e3:.2f} kHz)"
        )
    console.print(f"  window filled:  {info.ring_filled}/{info.window_size}")
    median = snap.get("median_dbfs")
    mad = snap.get("mad_dbfs")
    if median is not None and median.size:
        console.print(
            f"  median dBFS:    min={float(np.min(median)):.1f}  "
            f"med={float(np.median(median)):.1f}  "
            f"max={float(np.max(median)):.1f}"
        )
    if mad is not None and mad.size:
        console.print(
            f"  MAD dBFS:       min={float(np.min(mad)):.2f}  "
            f"med={float(np.median(mad)):.2f}  "
            f"max={float(np.max(mad)):.2f}"
        )
    state = snap.get("state")
    if state is not None and state.size:
        n_present = int(np.sum(state == 3))      # S_PRESENT
        n_absent = int(np.sum(state == 1))       # S_ABSENT
        n_warmup = int(np.sum(state == 0))       # S_WARMUP
        console.print(
            f"  bin states:     PRESENT={n_present}  ABSENT={n_absent}  "
            f"WARMUP={n_warmup}"
        )


@baseline.command("clear")
@click.option("--range", "range_name", default=None,
              help="Only clear baselines for this range.")
@click.option("--device", "device_serial", default=None,
              help="Only clear baselines for this device.")
@click.option("--all", "clear_all", is_flag=True,
              help="Confirm clearing everything (required when no --range/--device).")
@click.option("--path", "dir_path", default=None,
              help="Baselines dir; default from config.")
@click.option("--dry-run", is_flag=True, help="Show what would be deleted, don't delete.")
@click.pass_context
def baseline_clear(
    ctx: click.Context, range_name: str | None, device_serial: str | None,
    clear_all: bool, dir_path: str | None, dry_run: bool,
) -> None:
    """Delete saved baseline snapshots."""
    from riotduck.storage.baselines import find_baselines, list_baselines
    d = _resolve_baselines_dir(ctx, dir_path)
    if range_name or device_serial:
        targets = find_baselines(d, range_name=range_name, device_serial=device_serial)
    else:
        if not clear_all:
            console.print(
                "[red]refusing to clear all baselines[/red] without --all "
                "(or pass --range / --device)."
            )
            sys.exit(2)
        targets = list_baselines(d)
    if not targets:
        console.print("[yellow]no matching baselines[/yellow]")
        return
    for info in targets:
        if dry_run:
            console.print(f"[dim]would delete[/dim] {info.path}")
        else:
            try:
                info.path.unlink()
                console.print(f"[red]deleted[/red] {info.path}")
            except OSError as e:
                console.print(f"[red]failed to delete {info.path}: {e}[/red]")


@main.group()
def events() -> None:
    """Query the SQLite event store written by the `sqlite` notify
    sink (detections, identifications, analysis reports)."""


def _resolve_events_db_path(ctx: click.Context, explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    cfg_path = ctx.obj.get("config_path") if ctx.obj else None
    try:
        cfg = _resolve_config(cfg_path) if cfg_path else None
    except Exception:
        cfg = None
    # Prefer storage.db_path; the sqlite sink uses it by default.
    if cfg is not None:
        # If a sqlite NotifySink is configured with an explicit path, prefer
        # that — it's what's actually being written to.
        for s in cfg.notify:
            if s.sink == "sqlite" and s.path:
                return Path(s.path)
        return Path(cfg.storage.db_path)
    return Path("riotduck.db")


def _fmt_ts(ts: float) -> str:
    import datetime as _dt
    return _dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


@events.command("list")
@click.option("--db", "db_path", default=None, help="Events DB path; default from config.")
@click.option("--type", "type_filter", default=None,
              help="Filter: appearance / disappearance.")
@click.option("--range", "range_filter", default=None, help="Filter by range_name.")
@click.option("--min-snr", type=float, default=None, help="Drop rows below this SNR.")
@click.option("--since", "since_days", type=float, default=None,
              help="Only events in the last N days.")
@click.option("--limit", type=int, default=50, show_default=True)
@click.pass_context
def events_list(  # noqa: PLR0913
    ctx: click.Context, db_path: str | None, type_filter: str | None,
    range_filter: str | None, min_snr: float | None,
    since_days: float | None, limit: int,
) -> None:
    """List recent detections with their identification + analysis (if any)."""
    import sqlite3
    p = _resolve_events_db_path(ctx, db_path)
    if not p.exists():
        console.print(f"[red]events DB not found:[/red] {p}")
        sys.exit(1)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row

    where: list[str] = []
    args: list = []
    if type_filter:
        where.append("type = ?")
        args.append(type_filter)
    if range_filter:
        where.append("range_name = ?")
        args.append(range_filter)
    if min_snr is not None:
        where.append("snr_db >= ?")
        args.append(min_snr)
    if since_days is not None:
        import time as _t
        where.append("ts >= ?")
        args.append(_t.time() - since_days * 86400.0)
    sql = "SELECT * FROM detections"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY ts DESC LIMIT ?"
    args.append(limit)

    rows = list(conn.execute(sql, args))
    if not rows:
        console.print("[yellow]no matching detections[/yellow]")
        return

    # Annotate with rtl_433 / library identification + analysis if present.
    t = Table(title=f"detections ({len(rows)})  —  {p}")
    t.add_column("when")
    t.add_column("type")
    t.add_column("range")
    t.add_column("center (MHz)")
    t.add_column("snr (dB)")
    t.add_column("ID")
    t.add_column("mod")
    t.add_column("det id")
    for r in rows:
        ids = list(conn.execute(
            "SELECT source, device_class, confidence FROM identifications "
            "WHERE detection_id = ? ORDER BY ts",
            (r["id"],),
        ))
        ar = conn.execute(
            "SELECT modulation FROM analysis_reports WHERE detection_id = ? "
            "ORDER BY ts DESC LIMIT 1",
            (r["id"],),
        ).fetchone()
        id_summary = "-"
        for ident in ids:
            if ident["device_class"]:
                id_summary = f"{ident['source']}:{ident['device_class']}"
                break
        if id_summary == "-" and ids:
            id_summary = f"{ids[0]['source']}:?"
        t.add_row(
            _fmt_ts(r["ts"]),
            "^" if r["type"] == "appearance" else "v",
            r["range_name"],
            f"{r['center_hz']/1e6:.4f}",
            f"{r['snr_db']:.1f}",
            id_summary,
            (ar["modulation"] if ar and ar["modulation"] else "-"),
            r["id"][:8],
        )
    console.print(t)


@events.command("show")
@click.argument("detection_id")
@click.option("--db", "db_path", default=None, help="Events DB path; default from config.")
@click.pass_context
def events_show(ctx: click.Context, detection_id: str, db_path: str | None) -> None:
    """Show full detail for one detection (accepts the 8-char prefix)."""
    import json as _json
    import sqlite3
    p = _resolve_events_db_path(ctx, db_path)
    if not p.exists():
        console.print(f"[red]events DB not found:[/red] {p}")
        sys.exit(1)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row

    rows = list(conn.execute(
        "SELECT * FROM detections WHERE id = ? OR id LIKE ? ORDER BY ts",
        (detection_id, detection_id + "%"),
    ))
    if not rows:
        console.print(f"[red]no detection matching {detection_id!r}[/red] in {p}")
        sys.exit(1)
    event_ids = sorted({r["id"] for r in rows})
    if len(event_ids) > 1:
        console.print(f"[yellow]ambiguous prefix[/yellow] — {len(event_ids)} matches:")
        for eid in event_ids:
            console.print(f"  - {eid}")
        sys.exit(1)
    # An event has one row per appearance/disappearance; show the
    # (first) appearance's measurements, then the event's history.
    d = next((r for r in rows if r["type"] == "appearance"), rows[0])
    console.print(f"[bold]{d['id']}[/bold]  ({d['type']})")
    console.print(f"  when:       {_fmt_ts(d['ts'])}")
    console.print(f"  range:      {d['range_name']}")
    console.print(f"  device:     {d['device_serial']}")
    console.print(f"  center:     {d['center_hz']/1e6:.6f} MHz")
    console.print(f"  bw:         {d['bw_hz']/1e3:.2f} kHz")
    console.print(f"  power:      {d['power_dbfs']:.1f} dBFS")
    console.print(f"  snr:        {d['snr_db']:.1f} dB")
    if d["iq_path"]:
        console.print(f"  iq:         {d['iq_path']}")
    if len(rows) > 1:
        console.print("  history:")
        for r in rows:
            console.print(f"    {_fmt_ts(r['ts'])}  {r['type']}")

    ids = list(conn.execute(
        "SELECT * FROM identifications WHERE detection_id = ? ORDER BY ts",
        (d["id"],),
    ))
    if ids:
        console.print("\n[bold]identifications[/bold]")
        for i in ids:
            cls = i["device_class"] or "[dim](no match)[/dim]"
            console.print(
                f"  - {i['source']:8s}  {cls}  "
                f"conf={i['confidence']:.2f}  ts={_fmt_ts(i['ts'])}"
            )
            decoded = _json.loads(i["decoded_json"]) if i["decoded_json"] else {}
            if i["source"] == "urh" and decoded.get("messages"):
                # URH stuffs an array of {bits, hex, len} under "messages";
                # render the metadata then a small table of the first few.
                mod = decoded.get("modulation") or "?"
                sps = decoded.get("samples_per_symbol") or "?"
                center_v = decoded.get("center")
                nt = decoded.get("noise_threshold")
                tail = ""
                if center_v is not None:
                    tail += f" center={center_v:.3f}"
                if nt is not None:
                    tail += f" noise={nt:.4f}"
                console.print(
                    f"      mod={mod}  sps={sps}  n_messages="
                    f"{decoded.get('n_messages', len(decoded['messages']))}{tail}"
                )
                msgs = decoded["messages"]
                mt = Table(show_header=True, header_style="dim", padding=(0, 1))
                mt.add_column("#")
                mt.add_column("len")
                mt.add_column("hex (head)")
                mt.add_column("bits (head)")
                for j, m in enumerate(msgs[:8]):
                    mt.add_row(
                        str(j), str(m.get("len", "?")),
                        (m.get("hex") or "")[:32]
                        + ("…" if len(m.get("hex") or "") > 32 else ""),
                        (m.get("bits") or "")[:48]
                        + ("…" if len(m.get("bits") or "") > 48 else ""),
                    )
                console.print(mt)
                if len(msgs) > 8:
                    console.print(f"      [dim]+ {len(msgs) - 8} more messages[/dim]")
            else:
                # Default rendering: first few key=value pairs.
                for k, v in list(decoded.items())[:6]:
                    if k == "_capture":
                        continue
                    console.print(f"      {k}={v}")

    ars = list(conn.execute(
        "SELECT * FROM analysis_reports WHERE detection_id = ? ORDER BY ts",
        (d["id"],),
    ))
    if ars:
        console.print("\n[bold]analysis reports[/bold]")
        for a in ars:
            console.print(
                f"  - mod={a['modulation']}  bw_3dB={a['bw_3db_hz']}  "
                f"sym_rate={a['symbol_rate_hz']}  ts={_fmt_ts(a['ts'])}"
            )
            if a["notes"]:
                console.print(f"      notes: {a['notes']}")


@main.group()
def library() -> None:
    """Inspect the user-curated fingerprint library."""


def _resolve_library_path(ctx: click.Context, explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    cfg_path = ctx.obj.get("config_path") if ctx.obj else None
    try:
        cfg = _resolve_config(cfg_path) if cfg_path else None
    except Exception:
        cfg = None
    if cfg is not None:
        return Path(cfg.library.path)
    return Path("library.yaml")


@library.command("list")
@click.option("--path", default=None, help="Library YAML; default from config.")
@click.pass_context
def library_list(ctx: click.Context, path: str | None) -> None:
    """List entries with a one-line summary each."""
    from riotduck.library import Library
    p = _resolve_library_path(ctx, path)
    lib = Library.load(p)
    if len(lib) == 0:
        console.print(f"[yellow]library is empty[/yellow] ({p})")
        return
    t = Table(title=f"fingerprint library — {p}")
    t.add_column("id")
    t.add_column("name")
    t.add_column("center (MHz)")
    t.add_column("mod")
    t.add_column("BW (kHz)")
    t.add_column("sym (Hz)")
    t.add_column("tags")
    for e in lib.entries:
        m = e.match
        t.add_row(
            e.id,
            e.name or "[dim]—[/dim]",
            f"{m.center_hz/1e6:.4f}",
            m.modulation or "-",
            f"{m.bw_3db_hz/1e3:.2f}" if m.bw_3db_hz else "-",
            f"{m.symbol_rate_hz:.0f}" if m.symbol_rate_hz else "-",
            ", ".join(e.tags) or "-",
        )
    console.print(t)


@library.command("add")
@click.option("--id", "entry_id", required=True, help="Stable identifier (e.g. 'garage-remote').")
@click.option("--name", default="", help="Human-readable name.")
@click.option("--notes", default="", help="Free-form notes.")
@click.option("--tag", "tags", multiple=True, help="Tag (repeatable).")
@click.option("--from-capture", "from_capture", type=click.Path(exists=True),
              default=None, help="Pre-fill match fields by analyzing an I/Q capture.")
@click.option("--samp-rate", "samp_rate", type=float, default=None,
              help="Sample rate for --from-capture; defaults to sidecar.")
@click.option("--center", "center_hz", type=float, default=None,
              help="Tune center for --from-capture; defaults to sidecar.")
@click.option("--modulation", default=None,
              help="OOK / FSK / etc. Override analyzer or set manually.")
@click.option("--bw-hz", "bw_3db_hz", type=float, default=None,
              help="-3 dB bandwidth in Hz.")
@click.option("--bw-tolerance-hz", type=float, default=None)
@click.option("--center-tolerance-hz", type=float, default=None)
@click.option("--symbol-rate-hz", type=float, default=None)
@click.option("--symbol-rate-tolerance-hz", type=float, default=None)
@click.option("--replace", is_flag=True,
              help="Allow overwriting an existing entry with the same id.")
@click.option("--path", default=None, help="Library YAML; default from config.")
@click.pass_context
def library_add(  # noqa: PLR0913 — CLI surface mirrors the schema
    ctx: click.Context, entry_id: str, name: str, notes: str,
    tags: tuple[str, ...], from_capture: str | None,
    samp_rate: float | None, center_hz: float | None,
    modulation: str | None, bw_3db_hz: float | None,
    bw_tolerance_hz: float | None, center_tolerance_hz: float | None,
    symbol_rate_hz: float | None, symbol_rate_tolerance_hz: float | None,
    replace: bool, path: str | None,
) -> None:
    """Add an entry to the library.

    Two complementary modes:

    \b
      # From a capture file (analyzer fills in modulation/bw/symbol rate):
      riotduck library add --from-capture captures/.../abc.cf32 --id remote --name "Garage"

      # Explicit fields only:
      riotduck library add --id remote --center 433.92e6 --modulation OOK --bw-hz 8000
    """
    from riotduck.analysis.classifier import analyze as analyze_iq
    from riotduck.library import Library, LibraryEntry, LibraryMatch
    from riotduck.storage.files import read_capture_meta, read_iq_cf32

    if from_capture:
        if samp_rate is None or center_hz is None:
            meta = read_capture_meta(from_capture)
            if meta is not None:
                if samp_rate is None and meta.get("samp_rate"):
                    samp_rate = float(meta["samp_rate"])
                if center_hz is None and meta.get("capture_center_hz"):
                    center_hz = float(meta["capture_center_hz"])
        if samp_rate is None:
            console.print("[red]no sample rate[/red]: provide --samp-rate or a sidecar.")
            sys.exit(2)
        if center_hz is None:
            console.print("[red]no center freq[/red]: provide --center or a sidecar.")
            sys.exit(2)
        iq = read_iq_cf32(from_capture)
        result = analyze_iq(iq, samp_rate)
        console.print(
            f"[cyan]analyzer:[/cyan] mod={result.modulation} "
            f"bw_3db={result.bw_3db_hz} sym={result.symbol_rate_hz}"
        )
        # CLI overrides take precedence over analyzer guesses.
        if modulation is None and result.modulation not in ("unknown", "noise"):
            modulation = result.modulation
        if bw_3db_hz is None:
            bw_3db_hz = result.bw_3db_hz
        if symbol_rate_hz is None:
            symbol_rate_hz = result.symbol_rate_hz

    if center_hz is None:
        console.print("[red]center frequency required[/red] (--center or --from-capture).")
        sys.exit(2)

    match_kwargs: dict = {"center_hz": center_hz}
    if center_tolerance_hz is not None:
        match_kwargs["center_tolerance_hz"] = center_tolerance_hz
    if modulation:
        match_kwargs["modulation"] = modulation
    if bw_3db_hz is not None:
        match_kwargs["bw_3db_hz"] = bw_3db_hz
    if bw_tolerance_hz is not None:
        match_kwargs["bw_3db_tolerance_hz"] = bw_tolerance_hz
    if symbol_rate_hz is not None:
        match_kwargs["symbol_rate_hz"] = symbol_rate_hz
    if symbol_rate_tolerance_hz is not None:
        match_kwargs["symbol_rate_tolerance_hz"] = symbol_rate_tolerance_hz

    entry = LibraryEntry(
        id=entry_id, name=name, notes=notes, tags=list(tags),
        match=LibraryMatch(**match_kwargs),
    )

    p = _resolve_library_path(ctx, path)
    lib = Library.load(p)
    if lib.get(entry_id) is not None:
        if not replace:
            console.print(
                f"[red]entry {entry_id!r} already exists[/red] in {p}. "
                "Use --replace to overwrite."
            )
            sys.exit(1)
        lib.entries = [e for e in lib.entries if e.id != entry_id]
    lib.entries.append(entry)
    lib._by_id[entry_id] = entry
    lib.save(p)

    console.print(f"[green]added[/green] [bold]{entry_id}[/bold] → {p}")
    m = entry.match
    console.print(f"  center={m.center_hz/1e6:.6f} MHz  mod={m.modulation or '-'}  "
                  f"bw={m.bw_3db_hz}  sym={m.symbol_rate_hz}")


@library.command("remove")
@click.argument("entry_id")
@click.option("--path", default=None, help="Library YAML; default from config.")
@click.pass_context
def library_remove(ctx: click.Context, entry_id: str, path: str | None) -> None:
    """Remove an entry by id."""
    from riotduck.library import Library
    p = _resolve_library_path(ctx, path)
    lib = Library.load(p)
    if lib.get(entry_id) is None:
        console.print(f"[red]no entry with id {entry_id!r}[/red] in {p}")
        sys.exit(1)
    lib.entries = [e for e in lib.entries if e.id != entry_id]
    lib._by_id.pop(entry_id, None)
    lib.save(p)
    console.print(f"[yellow]removed[/yellow] {entry_id} from {p}")


@library.command("show")
@click.argument("entry_id")
@click.option("--path", default=None, help="Library YAML; default from config.")
@click.pass_context
def library_show(ctx: click.Context, entry_id: str, path: str | None) -> None:
    """Show full detail for one entry."""
    from riotduck.library import Library
    p = _resolve_library_path(ctx, path)
    lib = Library.load(p)
    entry = lib.get(entry_id)
    if entry is None:
        console.print(f"[red]no entry with id {entry_id!r}[/red] in {p}")
        sys.exit(1)
    m = entry.match
    console.print(f"[bold]{entry.id}[/bold]" + (f"  — {entry.name}" if entry.name else ""))
    if entry.notes:
        console.print(f"  notes: {entry.notes}")
    if entry.tags:
        console.print(f"  tags:  {', '.join(entry.tags)}")
    console.print(f"  center_hz:   {m.center_hz/1e6:.6f} MHz  (± {m.center_tolerance_hz/1e3:.1f} kHz)")
    if m.modulation:
        console.print(f"  modulation:  {m.modulation}")
    if m.bw_3db_hz is not None:
        console.print(f"  bw_3db:      {m.bw_3db_hz/1e3:.2f} kHz  (± {m.bw_3db_tolerance_hz/1e3:.2f} kHz)")
    if m.symbol_rate_hz is not None:
        console.print(f"  sym_rate:    {m.symbol_rate_hz:.0f} Hz  (± {m.symbol_rate_tolerance_hz:.0f} Hz)")


@library.command("import")
@click.argument("src_path", type=click.Path(exists=True))
@click.option("--mode", type=click.Choice(["merge", "replace", "strict"]),
              default="merge", show_default=True,
              help="merge=skip duplicates, replace=overwrite, strict=fail on conflict.")
@click.option("--prefix", default="",
              help="Prepend this string to imported ids (e.g. 'lab-').")
@click.option("--tag", "extra_tags", multiple=True,
              help="Tag to add to every imported entry (repeatable).")
@click.option("--dry-run", is_flag=True, help="Show what would change, don't write.")
@click.option("--path", default=None, help="Destination library YAML; default from config.")
@click.pass_context
def library_import(  # noqa: PLR0913
    ctx: click.Context, src_path: str, mode: str, prefix: str,
    extra_tags: tuple[str, ...], dry_run: bool, path: str | None,
) -> None:
    """Merge entries from another library YAML into this one.

    Conflict resolution:

    \b
      --mode=merge   (default) keep existing entry, skip the import
      --mode=replace overwrite existing entry with the import
      --mode=strict  fail with exit-1 if any id conflicts
    """
    from riotduck.library import Library, LibraryEntry
    dst_path = _resolve_library_path(ctx, path)
    src = Library.load(src_path)
    dst = Library.load(dst_path)

    if len(src) == 0:
        console.print(f"[yellow]source library has no entries[/yellow] ({src_path})")
        return

    added: list[str] = []
    replaced: list[str] = []
    skipped: list[str] = []

    if mode == "strict":
        conflicts = [
            (prefix + e.id) for e in src.entries
            if dst.get(prefix + e.id) is not None
        ]
        if conflicts:
            console.print(
                f"[red]id conflict[/red] in --mode=strict: "
                f"{', '.join(conflicts[:5])}"
                + (f" (+{len(conflicts)-5} more)" if len(conflicts) > 5 else "")
            )
            sys.exit(1)

    for entry in src.entries:
        new_id = prefix + entry.id
        merged_tags = list(dict.fromkeys([*entry.tags, *extra_tags]))
        new_entry = LibraryEntry(
            id=new_id, name=entry.name, notes=entry.notes,
            tags=merged_tags, match=entry.match,
        )
        if dst.get(new_id) is not None:
            if mode == "replace":
                dst.entries = [e for e in dst.entries if e.id != new_id]
                dst._by_id.pop(new_id, None)
                dst.entries.append(new_entry)
                dst._by_id[new_id] = new_entry
                replaced.append(new_id)
            else:  # merge — skip
                skipped.append(new_id)
                continue
        else:
            dst.entries.append(new_entry)
            dst._by_id[new_id] = new_entry
            added.append(new_id)

    summary = (
        f"added={len(added)} replaced={len(replaced)} skipped={len(skipped)}"
    )
    if dry_run:
        console.print(f"[dim]would import:[/dim] {summary}")
        for kind, items in (("add", added), ("replace", replaced),
                            ("skip", skipped)):
            for i in items[:10]:
                console.print(f"  [{kind}] {i}")
            if len(items) > 10:
                console.print(f"  ... (+{len(items)-10} more {kind})")
        return

    dst.save(dst_path)
    console.print(f"[green]imported[/green] from {src_path} → {dst_path}: {summary}")


@library.command("export")
@click.argument("dst_path", type=click.Path())
@click.option("--tag", "tag_filter", multiple=True,
              help="Only export entries with this tag (repeatable, OR-matched).")
@click.option("--id", "id_filter", multiple=True,
              help="Only export these specific entry ids.")
@click.option("--path", default=None, help="Source library YAML; default from config.")
@click.pass_context
def library_export(
    ctx: click.Context, dst_path: str, tag_filter: tuple[str, ...],
    id_filter: tuple[str, ...], path: str | None,
) -> None:
    """Dump the library (or a filtered subset) to another YAML file."""
    from riotduck.library import Library
    src_path = _resolve_library_path(ctx, path)
    src = Library.load(src_path)
    selected = src.entries
    if id_filter:
        wanted = set(id_filter)
        selected = [e for e in selected if e.id in wanted]
    if tag_filter:
        wanted_tags = set(tag_filter)
        selected = [e for e in selected if wanted_tags.intersection(e.tags)]
    if not selected:
        console.print("[yellow]no entries match the filter[/yellow]")
        sys.exit(1)
    out = Library(entries=selected)
    out.save(dst_path)
    console.print(
        f"[green]exported[/green] {len(selected)} entr"
        f"{'y' if len(selected) == 1 else 'ies'} → {dst_path}"
    )


if __name__ == "__main__":
    main()
