"""URH driver — runs under URH's bundled Python, NOT riotduck's venv.

URH ships a private Python environment under
`<brew>/Cellar/urh/<version>/libexec/bin/python` with all its
deps (PyQt5, etc.) installed. We invoke this file with that
interpreter and parse the stdout JSON. The parent process must
not import this module directly.

Output format (single JSON object on stdout):

    {
      "ok": true|false,
      "modulation": "ASK"|"FSK"|"PSK"|"QAM"|null,
      "samples_per_symbol": int|null,
      "center": float|null,
      "noise_threshold": float|null,
      "tolerance": int|null,
      "messages": [
        {"bits": "0101...", "hex": "0a...", "len": int},
        ...
      ],
      "error": "..."     # only when ok=false
    }
"""
from __future__ import annotations

import argparse
import json
import sys


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True, help="IQ file (cf32/complex/wav).")
    ap.add_argument("--samp-rate", type=float, required=True)
    ap.add_argument("--modulation", default=None,
                    help="ASK/FSK/PSK/QAM. Override URH's auto-detect.")
    ap.add_argument("--samples-per-symbol", type=int, default=None)
    ap.add_argument("--center", type=float, default=None)
    ap.add_argument("--noise-threshold", type=float, default=None)
    ap.add_argument("--bits-per-symbol", type=int, default=None)
    ap.add_argument("--max-messages", type=int, default=32,
                    help="Cap message count in output (long captures can produce hundreds).")
    args = ap.parse_args()

    try:
        from urh.signalprocessing.ProtocolAnalyzer import ProtocolAnalyzer
        from urh.signalprocessing.Signal import Signal
    except Exception as e:  # pragma: no cover — env-dependent
        json.dump({"ok": False, "error": f"urh import failed: {e}"}, sys.stdout)
        return 2

    try:
        sig = Signal(filename=args.file, name="riotduck")
        sig.sample_rate = float(args.samp_rate)

        # auto_detect fills in modulation, sps, center, tolerance, noise.
        # CLI args (when set) override afterwards.
        sig.auto_detect()
        if args.modulation:
            sig.silent_set_modulation_type(args.modulation.upper())
        if args.samples_per_symbol is not None and args.samples_per_symbol > 0:
            sig.samples_per_symbol = args.samples_per_symbol
        if args.center is not None:
            sig.center = float(args.center)
        if args.noise_threshold is not None:
            sig.noise_threshold = float(args.noise_threshold)
        if args.bits_per_symbol is not None and args.bits_per_symbol > 0:
            sig.bits_per_symbol = args.bits_per_symbol

        pa = ProtocolAnalyzer(signal=sig)
        pa.get_protocol_from_signal()

        messages = []
        for m in pa.messages[: args.max_messages]:
            bits = m.plain_bits_str
            hex_ = m.plain_hex_str
            messages.append({"bits": bits, "hex": hex_, "len": len(bits)})

        json.dump({
            "ok": True,
            "modulation": str(sig.modulation_type) if sig.modulation_type else None,
            "samples_per_symbol": int(sig.samples_per_symbol)
                if sig.samples_per_symbol else None,
            "center": float(sig.center) if sig.center is not None else None,
            "noise_threshold": float(sig.noise_threshold)
                if sig.noise_threshold is not None else None,
            "tolerance": int(sig.tolerance) if sig.tolerance is not None else None,
            "messages": messages,
        }, sys.stdout)
        return 0
    except Exception as e:
        json.dump({"ok": False, "error": f"{type(e).__name__}: {e}"}, sys.stdout)
        return 1


if __name__ == "__main__":
    sys.exit(main())
