"""Media preflight: reject corrupt or too-short audio before any Superwhisper call.

LAG-914. On 2026-11-01 JPR left ``00-57-09.m4a`` (143,554,311 B) with no
``moov`` atom — a capture-time truncation. ``ffprobe`` said "moov atom not
found" and ``afinfo`` failed; handing it off could only produce stubs and
retries, and recovery quarantined it by hand with state surgery.

This module parses top-level MP4 atoms in pure Python, without ``ffprobe`` or
any new binary dependency. The parser reads box headers only - it seeks over
payloads - so a 143 MB file costs a handful of 8-16 byte reads and a multi-
gigabyte file cannot be slurped into memory. Both 32-bit and 64-bit box sizes
are handled (``size == 1`` means a 64-bit largesize follows the type; ``size
== 0`` means the box extends to end of file).

The pipeline calls :func:`preflight_media` at the top of an attempt, before
the mode switch, the idle wait and the handoff. Outcomes:

- missing or unreadable file -> :class:`SourceMissingError`
- no ``moov`` atom, truncated atom table, invalid box size ->
  :class:`SourceCorruptError`
- known duration below ``min_duration_s`` -> :class:`MediaTooShortError`
  (recorded as status ``ignored``, see STB-10 / LAG-916)
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

# Outcome classes persisted in the state record. The pipeline imports these so
# media_preflight.py stays dependency-free of pipeline.py (no import cycle).
OUTCOME_SOURCE_MISSING = "source_missing"
OUTCOME_SOURCE_CORRUPT = "source_corrupt"
OUTCOME_IGNORED = "ignored"

# Suffixes whose bytes are ISO base media files. Other audio (wav, mp3) has no
# atom table and is left to the existing afinfo-based duration path.
PARSEABLE_SUFFIXES = frozenset({".m4a", ".mp4", ".m4b", ".mov"})

MIN_HEADER_SIZE = 8
LARGE_SIZE_MARKER = 1
TO_EOF_SIZE_MARKER = 0
UINT32_MAX = 0xFFFFFFFF
UINT64_MAX = 0xFFFFFFFFFFFFFFFF

# mvhd payload offsets, counted from the box payload start (version + flags = 4
# bytes, then creation/modification times, timescale, duration).
MVHD_V0_TIMESCALE_OFFSET = 12
MVHD_V0_DURATION_OFFSET = 16
MVHD_V0_DURATION_SIZE = 4
MVHD_V1_TIMESCALE_OFFSET = 20
MVHD_V1_DURATION_OFFSET = 24
MVHD_V1_DURATION_SIZE = 8
MVHD_MAX_READ = 32


class MediaPreflightError(Exception):
    """Base for preflight refusals. ``outcome`` names the state outcome class."""

    outcome = "media_preflight"


class SourceMissingError(MediaPreflightError):
    """The source file is absent or unreadable; retrying cannot help."""

    outcome = OUTCOME_SOURCE_MISSING


class SourceCorruptError(MediaPreflightError):
    """The source is not a usable media file (no moov, truncated, bad sizes)."""

    outcome = OUTCOME_SOURCE_CORRUPT


class MediaTooShortError(MediaPreflightError):
    """The source duration is known and below the configured minimum."""

    outcome = OUTCOME_IGNORED

    def __init__(self, duration_ms: int, minimum_s: float, name: str = "") -> None:
        self.duration_ms = duration_ms
        self.minimum_s = minimum_s
        prefix = f"{name}: " if name else ""
        super().__init__(f"{prefix}{duration_ms} ms is below the {minimum_s:g} s minimum audio duration")


@dataclass(frozen=True)
class Atom:
    """One MP4 box header. ``offset``/``size`` describe the whole box."""

    type: str
    offset: int
    size: int
    header_size: int

    @property
    def payload_offset(self) -> int:
        return self.offset + self.header_size

    @property
    def end(self) -> int:
        return self.offset + self.size


@dataclass(frozen=True)
class MediaInfo:
    """What the preflight learned about a source file."""

    duration_ms: int | None
    has_moov: bool
    parsed: bool = True  # False for non-ISO-BMFF suffixes


def iter_atoms(stream: BinaryIO, start: int, end: int) -> Iterator[Atom]:
    """Yield box headers in ``[start, end)``, reading headers only.

    The stream is seeked past every payload, so memory use is constant. A box
    whose declared size runs past ``end`` (the file size, or the parent box)
    is a truncated capture and raises :class:`SourceCorruptError`.

    Raises:
        SourceCorruptError: on a truncated or malformed atom table.
    """
    position = start
    while position + MIN_HEADER_SIZE <= end:
        stream.seek(position)
        header = stream.read(MIN_HEADER_SIZE)
        if len(header) < MIN_HEADER_SIZE:
            raise SourceCorruptError(f"truncated atom header at byte {position}")
        size = struct.unpack(">I", header[:4])[0]
        atom_type = header[4:8].decode("latin-1")
        header_size = MIN_HEADER_SIZE
        if size == LARGE_SIZE_MARKER:
            large = stream.read(8)
            if len(large) < 8:
                raise SourceCorruptError(f"truncated 64-bit size for atom {atom_type!r} at byte {position}")
            size = struct.unpack(">Q", large)[0]
            header_size = 16
        elif size == TO_EOF_SIZE_MARKER:
            size = end - position
        if size < header_size:
            raise SourceCorruptError(f"atom {atom_type!r} at byte {position} declares invalid size {size}")
        if position + size > end:
            raise SourceCorruptError(
                f"atom {atom_type!r} at byte {position} overruns the file "
                f"({size} B declared, {end - position} B available) — truncated capture"
            )
        yield Atom(atom_type, position, size, header_size)
        position += size
    if position != end:
        raise SourceCorruptError(f"{end - position} trailing byte(s) after the last atom at byte {position}")


def _duration_from_mvhd(stream: BinaryIO, mvhd: Atom) -> int | None:
    """Duration in milliseconds from an mvhd box, or None when unknown.

    Reads at most ``MVHD_MAX_READ`` payload bytes - the fields sit at fixed
    offsets - never the whole box.
    """
    available = mvhd.size - mvhd.header_size
    stream.seek(mvhd.payload_offset)
    raw = stream.read(min(MVHD_MAX_READ, available))
    if len(raw) < 4:
        return None
    version = raw[0]
    if version == 0:
        timescale_offset = MVHD_V0_TIMESCALE_OFFSET
        duration_offset = MVHD_V0_DURATION_OFFSET
        duration_size = MVHD_V0_DURATION_SIZE
        unknown = UINT32_MAX
    elif version == 1:
        timescale_offset = MVHD_V1_TIMESCALE_OFFSET
        duration_offset = MVHD_V1_DURATION_OFFSET
        duration_size = MVHD_V1_DURATION_SIZE
        unknown = UINT64_MAX
    else:
        return None
    if len(raw) < duration_offset + duration_size:
        return None
    timescale = struct.unpack(">I", raw[timescale_offset : timescale_offset + 4])[0]
    duration_bytes = raw[duration_offset : duration_offset + duration_size]
    duration = struct.unpack(">Q" if duration_size == 8 else ">I", duration_bytes)[0]
    if timescale == 0 or duration == unknown:
        return None
    return int(duration * 1000 / timescale)


def _moov_duration_ms(stream: BinaryIO, moov: Atom) -> int | None:
    """Scan moov's children for mvhd; return its duration or None."""
    for child in iter_atoms(stream, moov.payload_offset, moov.end):
        if child.type == "mvhd":
            return _duration_from_mvhd(stream, child)
    return None


def preflight_media(path: str | Path, *, min_duration_s: float = 2.0) -> MediaInfo:
    """Validate an audio source before it reaches Superwhisper (LAG-914).

    Args:
        path: The audio file to inspect.
        min_duration_s: Clips with a known duration below this are refused as
            too short. ``0`` disables the duration gate.

    Returns:
        ``MediaInfo`` with the duration the atom table reported (None when it
        could not be read, in which case the caller may fall back to afinfo).

    Raises:
        SourceMissingError: the file is absent or cannot be opened/stat'ed.
        SourceCorruptError: no ``moov`` atom, truncated atom table, or invalid
            box size.
        MediaTooShortError: known duration below ``min_duration_s``.
    """
    source = Path(path)
    try:
        size = source.stat().st_size
    except FileNotFoundError as exc:
        raise SourceMissingError(f"Audio file not found: {source}") from exc
    except OSError as exc:
        raise SourceMissingError(f"Audio file unreadable: {source}: {exc}") from exc

    if source.suffix.lower() not in PARSEABLE_SUFFIXES:
        # wav/mp3 and friends have no atom table; leave them to afinfo.
        return MediaInfo(duration_ms=None, has_moov=False, parsed=False)

    if size < MIN_HEADER_SIZE:
        raise SourceCorruptError(f"{source.name} is {size} B — no MP4 atom table")

    try:
        with source.open("rb") as stream:
            moov = next((atom for atom in iter_atoms(stream, 0, size) if atom.type == "moov"), None)
            if moov is None:
                raise SourceCorruptError(f"{source.name}: moov atom not found (truncated capture?)")
            duration_ms = _moov_duration_ms(stream, moov)
    except OSError as exc:
        raise SourceMissingError(f"Audio file unreadable: {source}: {exc}") from exc

    if duration_ms is not None and min_duration_s > 0 and duration_ms < min_duration_s * 1000:
        raise MediaTooShortError(duration_ms, min_duration_s, name=source.name)

    return MediaInfo(duration_ms=duration_ms, has_moov=True)
