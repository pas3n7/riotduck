"""URH (Universal Radio Hacker) integration — file-mode demodulator.

URH ships a private Python environment under
`<brew>/Cellar/urh/<version>/libexec/bin/python` with all its deps
(PyQt5, NumPy, etc.) installed. We run our small driver script
(`_urh_runner.py`) with that interpreter and parse the JSON it emits.

Why subprocess rather than `import urh`: URH pins a specific PyQt5
and a stack of native deps; pulling them into riotduck's venv is a
substantial install. Routing through URH's own Python keeps our
runtime lean and decouples our upgrades from URH's.

CLI shape (best-effort): we discover URH's Python by reading the
shebang of the user's `urh_cli` binary. If the binary's shebang is
broken (stale Homebrew leftover) or the file isn't on PATH, the
caller gets back an empty hit list with `notes` set so the operator
can act.

Interface mirrors `rtl_433.run_on_file` so the FingerprintAgent can
treat them symmetrically.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger


@dataclass
class UrhMessage:
    bits: str
    hex: str
    bit_count: int


@dataclass
class UrhHit:
    """One URH demod result for a capture file.

    URH itself emits multiple "messages" (bursts) per file; we keep
    them together as a single hit because they share the same
    modulation/sps inferred from the capture.
    """

    modulation: str | None
    samples_per_symbol: int | None
    center: float | None
    noise_threshold: float | None
    messages: list[UrhMessage] = field(default_factory=list)
    confidence: float = 0.0
    notes: str = ""


def _find_urh_python(binary: str = "urh_cli") -> Path | None:
    """Locate URH's bundled Python by reading urh_cli's shebang.

    Homebrew installs URH with a private libexec venv; the urh_cli
    wrapper has a `#!<libexec>/bin/python` shebang that's the most
    reliable handle on which interpreter to use, including across
    `brew upgrade urh`.
    """
    path = shutil.which(binary)
    if path is None:
        return None
    try:
        with open(path, "rb") as f:
            first = f.readline()
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    shebang = first[2:].strip().decode("utf-8", errors="replace")
    # Strip arg portion of a `/usr/bin/env -S python ...` style shebang.
    interp = shebang.split()[0] if shebang else ""
    interp_path = Path(interp)
    if not interp_path.exists():
        return None
    return interp_path


def _runner_script_path() -> Path:
    return Path(__file__).parent / "_urh_runner.py"


def run_on_file(
    iq_path: str | Path,
    samp_rate: float,
    *,
    binary: str = "urh_cli",
    modulation: str | None = None,
    samples_per_symbol: int | None = None,
    center: float | None = None,
    timeout_s: float = 30.0,
) -> list[UrhHit]:
    """Demodulate an I/Q file with URH. Returns a list with 0 or 1 hit.

    Empty list semantics: either URH wasn't reachable (binary not on
    PATH / broken shebang / install missing) or the demod produced no
    messages. The returned `UrhHit.notes` field carries the reason
    so the caller can surface it. When URH itself errored, an empty
    list is returned and the error is logged.
    """
    python = _find_urh_python(binary)
    if python is None:
        logger.debug(
            "URH not reachable (binary={}); skipping fallback decode", binary
        )
        return []

    # `-P` keeps Python from prepending the script's directory to
    # sys.path. Our runner lives next to a module also named `urh`
    # (this file), which would otherwise shadow the real URH package
    # and make `import urh.*` fail with a confusing chain — typically
    # "ModuleNotFoundError: No module named 'loguru'" because Python
    # finds this file first, evaluates its `from loguru import logger`,
    # and loguru isn't installed in URH's bundled Python.
    cmd = [
        str(python), "-P",
        str(_runner_script_path()),
        "--file", str(iq_path),
        "--samp-rate", str(samp_rate),
    ]
    if modulation:
        cmd += ["--modulation", modulation]
    if samples_per_symbol:
        cmd += ["--samples-per-symbol", str(samples_per_symbol)]
    if center is not None:
        cmd += ["--center", str(center)]

    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_s,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.warning("URH subprocess failed: {}", e)
        return []

    if not proc.stdout.strip():
        logger.warning("URH subprocess produced no output; stderr tail: {}",
                       proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "")
        return []

    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        logger.warning("URH output unparseable: {} (raw: {})", e, proc.stdout[:200])
        return []

    if not out.get("ok"):
        logger.info("URH demod error: {}", out.get("error"))
        return []

    msgs = [
        UrhMessage(bits=m["bits"], hex=m["hex"], bit_count=m["len"])
        for m in out.get("messages", [])
    ]
    # Confidence heuristic: 0.5 when we got any message, 0.0 otherwise.
    # URH's auto-detect doesn't quantify confidence, so we don't
    # pretend to. Downstream sinks display it but don't depend on it.
    confidence = 0.5 if msgs else 0.0
    notes = f"{len(msgs)} message(s)" if msgs else "no messages decoded"
    return [
        UrhHit(
            modulation=out.get("modulation"),
            samples_per_symbol=out.get("samples_per_symbol"),
            center=out.get("center"),
            noise_threshold=out.get("noise_threshold"),
            messages=msgs,
            confidence=confidence,
            notes=notes,
        )
    ]
