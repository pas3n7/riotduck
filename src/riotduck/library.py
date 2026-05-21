"""User-defined fingerprint library.

When rtl_433 has no decoder for a signal, the analyzer extracts a
small set of robust features — center frequency, modulation, -3 dB
bandwidth, symbol rate. The Library compares those features against
a user-curated YAML file. A hit becomes an `Identification` event
with `source="library"`, indistinguishable to downstream consumers
from an rtl_433 hit except by the source field.

Schema (kept deliberately small so it's easy to hand-edit):

```yaml
entries:
  - id: my-mystery-433
    name: "Mystery 433 MHz OOK device"
    notes: "First observed 2026-05-14 in the lab"
    tags: [lab, unknown]
    match:
      center_hz: 433.928e+6
      center_tolerance_hz: 50_000
      modulation: OOK              # optional; exact match
      bw_3db_hz: 2200              # optional
      bw_3db_tolerance_hz: 1500
      symbol_rate_hz: 5900         # optional
      symbol_rate_tolerance_hz: 300
```

Match scoring: every criterion the user supplied must pass its
tolerance check. Confidence is `1 - mean(d_i)` where `d_i` is the
distance from target normalized by tolerance (so a perfect hit
scores 1.0 and a just-barely-pass scores ~0).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Literal

import yaml
from loguru import logger
from pydantic import BaseModel, Field, field_validator

from riotduck.config import _coerce_numerics


ModulationLabel = Literal["CW", "OOK", "ASK", "FSK", "FM", "PSK", "AM"]


class LibraryMatch(BaseModel):
    """Criteria for matching an analysis report to a library entry.

    `center_hz` is mandatory. The others are optional — leave a field
    out to skip that criterion entirely. Tolerances default to
    reasonable values but can be overridden per-entry.
    """

    center_hz: float
    center_tolerance_hz: float = 50_000.0

    modulation: str | None = None
    bw_3db_hz: float | None = None
    bw_3db_tolerance_hz: float = 1500.0
    symbol_rate_hz: float | None = None
    symbol_rate_tolerance_hz: float = 300.0

    @field_validator("modulation")
    @classmethod
    def _upper(cls, v: str | None) -> str | None:
        return v.upper() if v else v


class LibraryEntry(BaseModel):
    id: str
    name: str = ""
    notes: str = ""
    tags: list[str] = Field(default_factory=list)
    match: LibraryMatch


class LibraryFile(BaseModel):
    """Top-level YAML schema."""

    entries: list[LibraryEntry] = Field(default_factory=list)


@dataclass
class MatchResult:
    """Outcome of scoring an analysis report against one entry."""

    entry: LibraryEntry
    confidence: float       # 0..1; 1 = perfect hit, 0 = at-tolerance boundary
    distances: dict[str, float]  # per-criterion normalized distances


# ---------- scoring ----------

def score_entry(
    entry: LibraryEntry,
    *,
    center_hz: float,
    modulation: str | None,
    bw_3db_hz: float | None,
    symbol_rate_hz: float | None,
) -> MatchResult | None:
    """Return a MatchResult if every defined criterion passes, else None."""
    m = entry.match
    dists: dict[str, float] = {}

    # center frequency — always required
    d_center = abs(center_hz - m.center_hz)
    if d_center > m.center_tolerance_hz:
        return None
    dists["center_hz"] = d_center / m.center_tolerance_hz if m.center_tolerance_hz > 0 else 0.0

    if m.modulation:
        if modulation is None or modulation.upper() != m.modulation.upper():
            return None
        dists["modulation"] = 0.0

    if m.bw_3db_hz is not None:
        if bw_3db_hz is None:
            return None
        d = abs(bw_3db_hz - m.bw_3db_hz)
        if d > m.bw_3db_tolerance_hz:
            return None
        dists["bw_3db_hz"] = d / m.bw_3db_tolerance_hz if m.bw_3db_tolerance_hz > 0 else 0.0

    if m.symbol_rate_hz is not None:
        if symbol_rate_hz is None:
            return None
        d = abs(symbol_rate_hz - m.symbol_rate_hz)
        if d > m.symbol_rate_tolerance_hz:
            return None
        dists["symbol_rate_hz"] = (
            d / m.symbol_rate_tolerance_hz if m.symbol_rate_tolerance_hz > 0 else 0.0
        )

    confidence = 1.0 - (sum(dists.values()) / len(dists)) if dists else 1.0
    confidence = max(0.0, min(1.0, confidence))
    return MatchResult(entry=entry, confidence=confidence, distances=dists)


# ---------- library ----------

class Library:
    """Loaded fingerprint library. Holds entries in memory; matches in O(N)."""

    def __init__(self, entries: Iterable[LibraryEntry] = ()) -> None:
        self.entries: list[LibraryEntry] = list(entries)
        self._by_id: dict[str, LibraryEntry] = {e.id: e for e in self.entries}

    @classmethod
    def empty(cls) -> "Library":
        return cls()

    @classmethod
    def load(cls, path: Path | str) -> "Library":
        p = Path(path)
        if not p.exists():
            logger.debug("library file not found: {} (empty library)", p)
            return cls.empty()
        with p.open() as f:
            raw = yaml.safe_load(f) or {}
        normalized_entries: list[dict] = []
        for e in raw.get("entries", []) or []:
            e = dict(e)
            if "match" in e and isinstance(e["match"], dict):
                e["match"] = _coerce_numerics(e["match"])
            normalized_entries.append(e)
        raw["entries"] = normalized_entries
        parsed = LibraryFile.model_validate(raw)
        return cls(parsed.entries)

    def save(self, path: Path | str) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        data = LibraryFile(entries=self.entries).model_dump(mode="json")
        with p.open("w") as f:
            yaml.safe_dump(data, f, sort_keys=False, default_flow_style=False)

    def get(self, entry_id: str) -> LibraryEntry | None:
        return self._by_id.get(entry_id)

    def best_match(
        self,
        *,
        center_hz: float,
        modulation: str | None,
        bw_3db_hz: float | None,
        symbol_rate_hz: float | None,
    ) -> MatchResult | None:
        """Score every entry; return the highest-confidence match (if any)."""
        best: MatchResult | None = None
        for e in self.entries:
            r = score_entry(
                e,
                center_hz=center_hz,
                modulation=modulation,
                bw_3db_hz=bw_3db_hz,
                symbol_rate_hz=symbol_rate_hz,
            )
            if r is None:
                continue
            if best is None or r.confidence > best.confidence:
                best = r
        return best

    def __len__(self) -> int:
        return len(self.entries)


# ---------- helpers ----------

def suggest_yaml(
    *,
    center_hz: float,
    modulation: str | None,
    bw_3db_hz: float | None,
    symbol_rate_hz: float | None,
    placeholder_id: str | None = None,
) -> str:
    """Build a YAML snippet the user can paste into their library.

    Used when the analyzer produces a useful classification but no
    existing library entry matches — gives the operator a one-step
    way to remember this signal next time.
    """
    pid = placeholder_id or _placeholder_id(center_hz, modulation, symbol_rate_hz)
    lines = [
        f"- id: {pid}",
        f"  name: ''",
        f"  match:",
        f"    center_hz: {center_hz/1e6:.6f}e+6",
        f"    center_tolerance_hz: 50_000",
    ]
    if modulation:
        lines.append(f"    modulation: {modulation}")
    if bw_3db_hz:
        lines.append(f"    bw_3db_hz: {bw_3db_hz:.0f}")
        lines.append(f"    bw_3db_tolerance_hz: {max(500.0, bw_3db_hz*0.5):.0f}")
    if symbol_rate_hz:
        lines.append(f"    symbol_rate_hz: {symbol_rate_hz:.0f}")
        lines.append(f"    symbol_rate_tolerance_hz: {max(200.0, symbol_rate_hz*0.05):.0f}")
    return "\n".join(lines)


def _placeholder_id(
    center_hz: float, modulation: str | None, symbol_rate_hz: float | None
) -> str:
    parts = [f"unknown-{center_hz/1e6:.3f}M"]
    if modulation:
        parts.append(modulation.lower())
    if symbol_rate_hz:
        parts.append(f"{symbol_rate_hz:.0f}hz")
    return "-".join(parts).replace(".", "p")


# ---------- auto-curation ----------

@dataclass
class _CandidateState:
    count: int = 0
    first_seen_ts: float = 0.0
    last_seen_ts: float = 0.0
    # Running average of features — gives more stable params on promotion.
    sum_center_hz: float = 0.0
    sum_bw_3db_hz: float = 0.0
    n_bw_3db: int = 0
    sum_symbol_rate_hz: float = 0.0
    n_symbol_rate: int = 0
    modulation: str | None = None
    promoted: bool = False

    @property
    def mean_center_hz(self) -> float:
        return self.sum_center_hz / max(self.count, 1)

    @property
    def mean_bw_3db_hz(self) -> float | None:
        return self.sum_bw_3db_hz / self.n_bw_3db if self.n_bw_3db else None

    @property
    def mean_symbol_rate_hz(self) -> float | None:
        return (
            self.sum_symbol_rate_hz / self.n_symbol_rate
            if self.n_symbol_rate else None
        )


class CandidateTracker:
    """Promote repeatedly-observed unknown signals to library candidates.

    The analyzer fires on every rtl_433/URH miss. With a real
    transmitter that's not in the library yet, the same signal will
    trigger the analyzer many times. After `min_observations` of the
    same (center_bucket, modulation, sps_bucket), we write a
    candidate entry to disk so the operator has a one-step import path.

    Buckets:
      center: round to nearest `center_bucket_hz` (default 50 kHz —
          matches the library's default center tolerance).
      modulation: exact match (case-insensitive).
      sps: relative bucket of `±sps_bucket_pct` — symbol-rate
          estimates jitter at ~5% even for clean signals.

    State is in-memory; the durable artifact is `candidate_path`. A
    restart resets counts but already-promoted entries on disk are not
    re-emitted (the writer appends a marker comment per bucket and
    refuses to add duplicate ids).
    """

    def __init__(
        self,
        candidate_path: Path | str,
        min_observations: int = 3,
        center_bucket_hz: float = 50_000.0,
        sps_bucket_pct: float = 0.10,
    ) -> None:
        self.candidate_path = Path(candidate_path)
        self.min_observations = min_observations
        self.center_bucket_hz = center_bucket_hz
        self.sps_bucket_pct = sps_bucket_pct
        self._state: dict[tuple, _CandidateState] = {}
        self._promoted_ids: set[str] = self._load_existing_ids()

    def _load_existing_ids(self) -> set[str]:
        """Pre-populate from candidate_path so we don't re-promote."""
        if not self.candidate_path.exists():
            return set()
        try:
            lib = Library.load(self.candidate_path)
        except Exception:
            return set()
        return {e.id for e in lib.entries}

    def _find_or_create_bucket(
        self, center_hz: float, modulation: str | None,
        symbol_rate_hz: float | None,
    ) -> tuple:
        """Nearest-neighbor clustering within `center_bucket_hz` and
        `±sps_bucket_pct`. If an existing bucket matches, return its
        key. Otherwise mint a new one keyed by the rounded center/sps
        so future identical observations land on the same key.

        Rounding the new-bucket key keeps the dict from growing
        unboundedly under fp noise, while the explicit tolerance check
        on each observation prevents the boundary-straddle problem
        plain rounding would have.
        """
        mod = (modulation or "").upper()
        # Match against existing buckets first.
        for key, st in self._state.items():
            existing_mod = key[1]
            if existing_mod != mod:
                continue
            existing_center = st.mean_center_hz if st.count > 0 else None
            if existing_center is None:
                continue
            if abs(center_hz - existing_center) > self.center_bucket_hz:
                continue
            existing_sps = st.mean_symbol_rate_hz
            if symbol_rate_hz is None and existing_sps is None:
                return key
            if symbol_rate_hz is not None and existing_sps is not None:
                ratio_high = max(symbol_rate_hz, existing_sps)
                ratio_low = min(symbol_rate_hz, existing_sps)
                if ratio_high <= ratio_low * (1.0 + self.sps_bucket_pct):
                    return key
                continue
            # One has sps, the other doesn't — not the same bucket.
        # Mint a new key. The integer rounding is just an identifier;
        # the cluster's center is tracked by the running mean.
        c_round = round(center_hz / self.center_bucket_hz)
        sps_round = round(symbol_rate_hz) if symbol_rate_hz else None
        return (c_round, mod, sps_round, id(self))

    def observe(
        self, *, center_hz: float, modulation: str | None,
        bw_3db_hz: float | None, symbol_rate_hz: float | None,
        ts: float,
    ) -> str | None:
        """Record an observation. Returns the promoted entry id if this
        observation tipped a bucket over the threshold; else None."""
        key = self._find_or_create_bucket(center_hz, modulation, symbol_rate_hz)
        st = self._state.setdefault(key, _CandidateState())
        st.count += 1
        if st.first_seen_ts == 0:
            st.first_seen_ts = ts
        st.last_seen_ts = ts
        st.sum_center_hz += center_hz
        if bw_3db_hz is not None:
            st.sum_bw_3db_hz += bw_3db_hz
            st.n_bw_3db += 1
        if symbol_rate_hz is not None:
            st.sum_symbol_rate_hz += symbol_rate_hz
            st.n_symbol_rate += 1
        st.modulation = modulation
        if st.promoted or st.count < self.min_observations:
            return None
        return self._promote(st)

    def _promote(self, st: _CandidateState) -> str | None:
        """Append the candidate to disk. Returns the entry id, or None
        if it would duplicate an already-promoted id."""
        from datetime import datetime, timezone

        entry_id = _placeholder_id(
            st.mean_center_hz, st.modulation, st.mean_symbol_rate_hz,
        )
        if entry_id in self._promoted_ids:
            st.promoted = True
            return None

        # Build a LibraryEntry the same shape as the user's library.
        match_kwargs: dict = {
            "center_hz": float(st.mean_center_hz),
        }
        if st.modulation:
            match_kwargs["modulation"] = st.modulation
        if st.mean_bw_3db_hz is not None:
            match_kwargs["bw_3db_hz"] = float(st.mean_bw_3db_hz)
            # Tolerance: 50% of the observed bandwidth, floored at 500 Hz.
            match_kwargs["bw_3db_tolerance_hz"] = max(
                500.0, st.mean_bw_3db_hz * 0.5,
            )
        if st.mean_symbol_rate_hz is not None:
            match_kwargs["symbol_rate_hz"] = float(st.mean_symbol_rate_hz)
            match_kwargs["symbol_rate_tolerance_hz"] = max(
                200.0, st.mean_symbol_rate_hz * 0.10,
            )

        first_iso = datetime.fromtimestamp(
            st.first_seen_ts, tz=timezone.utc
        ).isoformat(timespec="seconds")
        entry = LibraryEntry(
            id=entry_id,
            name="",
            notes=(
                f"auto-curated after {st.count} observations between "
                f"{first_iso} and "
                f"{datetime.fromtimestamp(st.last_seen_ts, tz=timezone.utc).isoformat(timespec='seconds')}"
            ),
            tags=["auto-curated"],
            match=LibraryMatch(**match_kwargs),
        )
        existing = Library.load(self.candidate_path)
        existing.entries.append(entry)
        existing._by_id[entry_id] = entry
        existing.save(self.candidate_path)
        self._promoted_ids.add(entry_id)
        st.promoted = True
        return entry_id
