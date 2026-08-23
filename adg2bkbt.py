#!/usr/bin/env python3
"""
adg2bkbt — convert an Ableton Live Drum Rack (.adg) into a Breakbeat v4 kit
(manifest.json + samples/).

An .adg is a gzip-compressed XML preset. A Drum Rack preset holds one
DrumBranchPreset per pad; each pad carries a receiving MIDI note and a
Simpler/Sampler device whose MultiSampleMap references one or more sample
files, optionally split into velocity zones. This tool walks that tree,
maps each pad name to a canonical Breakbeat articulation, resolves the
sample files on disk, and emits a kit directory the Breakbeat C engine
loader (bb_loader.c) reads directly.

Usage:
    # Inspect what's inside a rack without writing anything
    python adg2bkbt.py inspect MyKit.adg

    # Convert to a v4 kit directory (embeds samples into <out>/<kit>/samples/)
    python adg2bkbt.py convert MyKit.adg -o kits/

    # Give a search root for samples whose stored absolute path is stale
    python adg2bkbt.py convert MyKit.adg -o kits/ --samples-dir ~/Music/Samples

    # Reference samples in place instead of copying them
    python adg2bkbt.py convert MyKit.adg -o kits/ --reference

Notes on sample resolution — Live stores paths several ways depending on
version. We try, in order: the absolute <Path Value=.../> inside the
FileRef, a path rebuilt from <RelativePath> elements, and finally a
recursive basename search under --samples-dir. Pads whose samples can't be
found are reported and skipped (or emitted with an absolute sourcePath via
--reference so the manifest points at the original file in place).
"""

from __future__ import annotations

import argparse
import datetime
import gzip
import json
import os
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Optional

# Canonical articulation names — vendored alongside this script so the tool
# is self-contained. Kept in sync with breakbeat's engine/canonical_names.json.
_HERE = os.path.dirname(os.path.abspath(__file__))
_CANONICAL_PATH = os.path.join(_HERE, "canonical_names.json")

# Keep the standalone converter on the same hostile-input contract as the
# maintained Breakbeat Ripper ADG reader.  These are intentionally generous
# for legitimate Ableton racks while preventing compressed/XML input from
# consuming unbounded memory.
MAX_ADG_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
MAX_ADG_EXPANSION_RATIO = 1000
MIN_ADG_UNCOMPRESSED_ALLOWANCE = 64 * 1024
MAX_ADG_XML_DEPTH = 200
MAX_ADG_XML_NODES = 2_000_000
_READ_CHUNK_BYTES = 1024 * 1024


# ---------------------------------------------------------------------------
# Articulation classification
#
# Ported from BreakbeatApp/.../ArticulationClassifier.swift so a rack pad
# named "Kick", "OH", "Snr Rim" etc. lands on the same canonical id the
# Swift app would choose. Order matters — specific anchors before broad
# family anchors.
# ---------------------------------------------------------------------------

# (canonical_id, [anchors]) — first rule whose anchor is a substring of the
# normalized pad name wins.
_RULES: list[tuple[str, list[str]]] = [
    ("hh_pedal",       ["hh_pedal", "pedal_hi", "hihat_chick", "hihat_pedal", "hh_foot", "hat_pedal"]),
    ("hh_foot_splash", ["hh_foot_splash", "hh_splash"]),
    ("hh_open",        ["hh_open", "open_hi", "hihat_bow_open", "hihat_open", "hat_op", "openhat", "oh"]),
    ("hh_closed",      ["hh_closed", "closed_hi", "hihat_bow", "hihat_closed", "hat_cl", "closedhat", "ch", "hh", "hihat", "hat"]),
    ("snare_rimclick", ["snare_sidestick", "snare_rimclick", "side_stick", "sidestick", "cross_stick", "rimclick", "rim_click", "sidestick"]),
    ("snare_rimshot",  ["snare_rimshot", "rimshot", "rim_shot", "snare_rim", "snr_rim"]),
    ("snare",          ["snare", "snr", "sd", "sn"]),
    ("kick",           ["kick", "bass_drum", "bassdrum", "bd", "kik"]),
    ("tom_1",          ["tom_1", "tom_high", "high_tom", "hi_tom", "rack_tom_1", "tom1", "hitom"]),
    ("tom_2",          ["tom_2", "tom_mid", "mid_tom", "rack_tom_2", "tom2", "midtom"]),
    ("tom_3",          ["tom_3", "tom_low", "low_tom", "tom3", "lowtom"]),
    ("tom_4",          ["tom_4", "floor_tom", "floortom", "tom4", "ft"]),
    ("tom_1",          ["tom", "rack_tom"]),  # bare "tom" → tom_1
    ("ride_bell",      ["ride_bell", "ridebell"]),
    ("ride",           ["ride", "ride_ping", "ride_bow", "rd"]),
    ("crash_1",        ["crash_1", "crash1", "crash"]),
    ("crash_2",        ["crash_2", "crash2"]),
    ("crash_3",        ["crash_3", "crash3"]),
    ("splash",         ["splash"]),
    ("china",          ["china"]),
    ("clap",           ["clap", "handclap", "hand_clap", "clp"]),
    ("tambourine",     ["tambourine", "tamb"]),
    ("cowbell",        ["cowbell", "cow_bell", "cwbll"]),
    ("shaker",         ["shaker", "shkr"]),
    ("sticks",         ["sticks", "stick"]),
    ("stack",          ["stack"]),
    ("cowbell",        ["bell"]),
]


def _load_canonical(path: str = _CANONICAL_PATH) -> set[str]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"cannot load canonical articulation names: {exc}") from exc
    values = data.get("canonical") if isinstance(data, dict) else None
    if (
        not isinstance(values, list)
        or not values
        or any(not isinstance(value, str) or not value for value in values)
    ):
        raise RuntimeError("canonical_names.json has no valid canonical name list")
    return set(values)


_CANONICAL = _load_canonical()


def _normalize(name: str) -> str:
    n = name.strip().lower()
    n = n.replace("-", "_").replace(" ", "_")
    n = re.sub(r"[^a-z0-9_]", "", n)
    n = re.sub(r"_+", "_", n).strip("_")
    if n.startswith("x_"):
        n = n[2:]
    return n


def _anchor_matches(anchor: str, norm: str, tokens: set[str]) -> bool:
    """Short anchors (≤3 chars, e.g. 'oh', 'ch', 'rd', 'bd') are abbreviations
    and must match a whole underscore-delimited token — otherwise 'rd' hits
    'weird', 'ch' hits 'china', etc. Longer anchors match as substrings."""
    if len(anchor) <= 3:
        return anchor in tokens
    return anchor in norm


def classify(pad_name: str) -> Optional[str]:
    """Map a raw Drum Rack pad name to a canonical articulation id.

    Returns the canonical id, or None if nothing matched (caller keeps a
    sanitized fallback id in that case)."""
    norm = _normalize(pad_name)
    if not norm:
        return None
    # Exact canonical hit wins outright (e.g. pad literally named "hh_open").
    if norm in _CANONICAL:
        return norm
    tokens = set(norm.split("_"))
    for canonical_id, anchors in _RULES:
        for anchor in anchors:
            if anchor and _anchor_matches(anchor, norm, tokens):
                return canonical_id
    return None


# ---------------------------------------------------------------------------
# ADG parsing
# ---------------------------------------------------------------------------

@dataclass
class SampleZone:
    """One MultiSamplePart — a sample file plus its velocity window."""
    name: str
    path: Optional[str]                 # best-guess absolute path from the .adg
    rel_elements: list[str] = field(default_factory=list)  # RelativePath dir chain
    vel_min: int = 1
    vel_max: int = 127


@dataclass
class Pad:
    name: str
    receiving_note: int                 # decoded MIDI note 0-127
    zones: list[SampleZone] = field(default_factory=list)


def _first(elem, tag: str):
    """First descendant with the given tag name, or None."""
    return elem.find(f".//{tag}")


def _val(elem, tag: str, default=None):
    """Value attribute of the first descendant <tag Value="..."/>."""
    node = elem.find(f".//{tag}")
    if node is None:
        return default
    return node.get("Value", default)


def _decode_receiving_note(raw: Optional[str]) -> int:
    """Ableton Drum Rack pads store ReceivingNote inverted: the on-disk
    value counts down from 127, so MIDI note = 127 - value. A C1 kick pad
    (note 36) is stored as 91. Clamp defensively."""
    if raw is None:
        return 60
    try:
        v = int(raw)
    except ValueError:
        return 60
    note = 127 - v
    return max(0, min(127, note))


def _read_adg_xml(
    path: str,
    *,
    max_uncompressed_bytes: int = MAX_ADG_UNCOMPRESSED_BYTES,
    max_expansion_ratio: int = MAX_ADG_EXPANSION_RATIO,
    min_uncompressed_allowance: int = MIN_ADG_UNCOMPRESSED_ALLOWANCE,
    max_depth: int = MAX_ADG_XML_DEPTH,
    max_nodes: int = MAX_ADG_XML_NODES,
) -> ET.Element:
    """Parse gzip-compressed or plain ADG XML through bounded streaming."""
    with open(path, "rb") as f:
        head = f.read(2)
    is_gzip = head == b"\x1f\x8b"
    source_bytes = os.path.getsize(path)
    parser = ET.XMLPullParser(events=("start", "end"))
    root: Optional[ET.Element] = None
    depth = 0
    node_count = 0
    uncompressed_bytes = 0
    opener = gzip.open if is_gzip else open

    try:
        with opener(path, "rb") as source:
            while chunk := source.read(_READ_CHUNK_BYTES):
                uncompressed_bytes += len(chunk)
                if uncompressed_bytes > max_uncompressed_bytes:
                    raise ValueError(
                        f"ADG expands past {max_uncompressed_bytes} bytes"
                    )
                if is_gzip:
                    ratio_ceiling = max(
                        source_bytes * max_expansion_ratio,
                        min_uncompressed_allowance,
                    )
                    if uncompressed_bytes > ratio_ceiling:
                        raise ValueError(
                            f"ADG expansion exceeds {max_expansion_ratio}x compressed size"
                        )

                parser.feed(chunk)
                for event, element in parser.read_events():
                    if event == "start":
                        depth += 1
                        node_count += 1
                        if root is None:
                            root = element
                        if depth > max_depth:
                            raise ValueError(
                                f"ADG XML nesting exceeds depth {max_depth}"
                            )
                        if node_count > max_nodes:
                            raise ValueError(f"ADG XML exceeds {max_nodes} nodes")
                    else:
                        depth -= 1
        parser.close()
    except (gzip.BadGzipFile, EOFError) as exc:
        raise ValueError("ADG gzip stream is invalid or truncated") from exc

    if root is None:
        raise ValueError("ADG XML is empty")
    return root


def _velocity_range(part) -> tuple[int, int]:
    vr = part.find("VelocityRange")
    if vr is None:
        return (1, 127)
    vmin = _val(vr, "Min", "1")
    vmax = _val(vr, "Max", "127")
    try:
        lo, hi = int(float(vmin)), int(float(vmax))
    except (TypeError, ValueError):
        return (1, 127)
    lo = max(1, min(127, lo))
    hi = max(1, min(127, hi))
    if lo > hi:
        lo, hi = hi, lo
    return (lo, hi)


def _fileref_path(sample_ref) -> tuple[Optional[str], list[str], str]:
    """Extract (absolute_path, relative_path_elements, name) from a
    <SampleRef>. Handles Live 10 (<Path>), Live 11/12 (<RelativePath>
    element chain + <Path>/<PathHint>) and bare <Name>."""
    file_ref = sample_ref.find(".//FileRef")
    if file_ref is None:
        file_ref = sample_ref

    name = _val(file_ref, "Name", "") or ""

    abs_path = None
    path_node = file_ref.find("Path")
    if path_node is not None and path_node.get("Value"):
        abs_path = path_node.get("Value")
    if not abs_path:
        # Live 12 search hint
        hint = file_ref.find(".//PathHint")
        # PathHint is itself a chain of elements in some versions; also try Value
        if hint is not None and hint.get("Value"):
            abs_path = hint.get("Value")

    rel_elements: list[str] = []
    rel = file_ref.find("RelativePath")
    if rel is not None:
        # Live 11/12: <RelativePathElement Dir="Samples"/> chain
        for el in rel.findall(".//RelativePathElement"):
            d = el.get("Dir")
            if d:
                rel_elements.append(d)
        # Older single-value form
        if not rel_elements and rel.get("Value"):
            rel_elements = [p for p in rel.get("Value").split("/") if p]

    return abs_path, rel_elements, name


def parse_drum_rack(root: ET.Element) -> list[Pad]:
    """Walk every DrumBranchPreset and pull out pad name, receiving note,
    and sample zones. Defensive against Live-version tag drift: we locate
    pads by tag name anywhere in the tree rather than a fixed path."""
    pads: list[Pad] = []

    branches = root.findall(".//DrumBranchPreset")
    if not branches:
        # Some exports use <BranchPresets><DrumBranchPreset> or nest under
        # KeyMidiBranchPreset; fall back to any *BranchPreset with a note.
        branches = [b for b in root.iter() if b.tag.endswith("BranchPreset")]

    for br in branches:
        # Pad name: <Name Value=".."/> or <UserName Value=".."/>
        name = _val(br, "UserName") or _val(br, "Name") or ""
        name = name.strip()

        note_raw = _val(br, "ReceivingNote")
        note = _decode_receiving_note(note_raw)

        zones: list[SampleZone] = []
        for part in br.findall(".//MultiSamplePart"):
            sample_ref = part.find(".//SampleRef")
            if sample_ref is None:
                continue
            abs_path, rel_elements, sample_name = _fileref_path(sample_ref)
            part_name = _val(part, "Name") or sample_name or "sample"
            vmin, vmax = _velocity_range(part)
            zones.append(SampleZone(
                name=part_name,
                path=abs_path,
                rel_elements=rel_elements,
                vel_min=vmin,
                vel_max=vmax,
            ))

        # Simpler with no MultiSampleMap: a single top-level SampleRef.
        if not zones:
            for sample_ref in br.findall(".//SampleRef"):
                abs_path, rel_elements, sample_name = _fileref_path(sample_ref)
                if abs_path or rel_elements or sample_name:
                    zones.append(SampleZone(
                        name=sample_name or "sample",
                        path=abs_path,
                        rel_elements=rel_elements,
                    ))
                    break

        if not name:
            name = zones[0].name if zones else f"pad_{note}"

        pads.append(Pad(name=name, receiving_note=note, zones=zones))

    return pads


# ---------------------------------------------------------------------------
# Sample resolution
# ---------------------------------------------------------------------------

class SampleResolver:
    """Resolves a SampleZone to a real file on disk using several
    strategies, memoizing a basename index of --samples-dir."""

    def __init__(self, adg_path: str, samples_dir: Optional[str]):
        self.adg_dir = os.path.dirname(os.path.abspath(adg_path))
        self.samples_dir = os.path.expanduser(samples_dir) if samples_dir else None
        self._index: Optional[dict[str, str]] = None
        self._ambiguous_basenames: set[str] = set()

    def _basename_index(self) -> dict[str, str]:
        if self._index is not None:
            return self._index
        idx: dict[str, str] = {}
        if self.samples_dir and os.path.isdir(self.samples_dir):
            for dirpath, dirs, files in os.walk(self.samples_dir):
                dirs.sort()
                for filename in sorted(files):
                    key = filename.lower()
                    candidate = os.path.join(dirpath, filename)
                    if key in idx:
                        idx.pop(key)
                        self._ambiguous_basenames.add(key)
                    elif key not in self._ambiguous_basenames:
                        idx[key] = candidate
        self._index = idx
        return idx

    def failure_reason(self, zone: SampleZone) -> str:
        basename = os.path.basename(zone.path) if zone.path else zone.name
        self._basename_index()
        if basename and basename.lower() in self._ambiguous_basenames:
            return f"sample '{zone.name}' matches multiple files under --samples-dir"
        return f"sample '{zone.name}' not found on disk"

    def resolve(self, zone: SampleZone) -> Optional[str]:
        # 1. Absolute path recorded by Live, if it still exists.
        if zone.path and os.path.isfile(zone.path):
            return zone.path

        # 2. Rebuild from the relative-path element chain, tried relative to
        #    the .adg location and to --samples-dir.
        if zone.rel_elements:
            rel = os.path.join(*zone.rel_elements, zone.name) if zone.name else os.path.join(*zone.rel_elements)
            for base in (self.adg_dir, self.samples_dir):
                if not base:
                    continue
                cand = os.path.normpath(os.path.join(base, rel))
                if os.path.isfile(cand):
                    return cand

        # 3. Basename search under --samples-dir.
        basename = os.path.basename(zone.path) if zone.path else zone.name
        if basename:
            hit = self._basename_index().get(basename.lower())
            if hit:
                return hit

        # 4. Last resort: sibling of the .adg.
        if zone.name:
            cand = os.path.join(self.adg_dir, zone.name)
            if os.path.isfile(cand):
                return cand
        return None


# ---------------------------------------------------------------------------
# Kit building
# ---------------------------------------------------------------------------

def _safe_id(name: str) -> str:
    s = _normalize(name)
    return s or "pad"


def _validated_kit_name(name: str) -> str:
    """Return a display/directory name that cannot escape the output root."""
    value = name.strip()
    if (
        not value
        or value in {".", ".."}
        or os.path.isabs(value)
        or "/" in value
        or "\\" in value
        or any(ord(char) < 32 for char in value)
    ):
        raise ValueError("kit name must be one non-empty folder name")
    return value


def _dedupe_id(base: str, used: set[str]) -> str:
    if base not in used:
        used.add(base)
        return base
    i = 2
    while f"{base}_{i}" in used:
        i += 1
    final = f"{base}_{i}"
    used.add(final)
    return final


def _group_for(canonical: Optional[str]) -> str:
    if not canonical:
        return "percussion"
    if canonical.startswith(("kick",)):
        return "kick"
    if canonical.startswith("snare") or canonical == "side_snare":
        return "snare"
    if canonical.startswith("hh"):
        return "hihat"
    if canonical.startswith("tom"):
        return "toms"
    if canonical.startswith(("crash", "ride", "splash", "china")):
        return "cymbals"
    return "percussion"


def build_kit(pads: list[Pad], resolver: SampleResolver, kit_name: str,
              reference: bool) -> tuple[dict, list[tuple[str, str]], list[str]]:
    """Return (manifest, [(src_path, dest_filename)], warnings).

    When reference=False, samples are copied into samples/ and referenced
    by filename. When reference=True, each articulation gets an absolute
    sourcePath and no files are copied (the engine reads them in place)."""
    used_ids: set[str] = set()
    used_notes: dict[int, str] = {}
    v4_artics: dict = {}
    copy_plan: list[tuple[str, str]] = []
    warnings: list[str] = []
    used_filenames: set[str] = set()

    for pad in pads:
        if not pad.zones:
            warnings.append(f"pad '{pad.name}' (note {pad.receiving_note}) has no samples — skipped")
            continue

        canonical = classify(pad.name)
        base_id = canonical or _safe_id(pad.name)
        if canonical is None:
            base_id = "x_" + base_id  # mark non-canonical, matches toolchain convention
        art_id = _dedupe_id(base_id, used_ids)

        # Group zones into velocity layers, low → high (engine expects
        # ascending order; it keeps the loudest N when filtering).
        zones = sorted(pad.zones, key=lambda z: (z.vel_min, z.vel_max))
        resolved_zones: list[tuple[SampleZone, str]] = []
        for zone in zones:
            source = resolver.resolve(zone)
            if source:
                resolved_zones.append((zone, os.path.abspath(source)))
            else:
                warnings.append(
                    f"pad '{pad.name}': {resolver.failure_reason(zone)} — zone skipped"
                )

        if not resolved_zones:
            warnings.append(f"pad '{pad.name}' (note {pad.receiving_note}): no resolvable samples — skipped")
            continue

        reference_root: Optional[str] = None
        if reference:
            try:
                reference_root = os.path.commonpath(
                    [os.path.dirname(source) for _zone, source in resolved_zones]
                )
            except ValueError as exc:
                raise ValueError(
                    f"pad '{pad.name}' references samples on incompatible volumes"
                ) from exc

        layers: list[dict] = []
        for zone, source in resolved_zones:
            if reference:
                assert reference_root is not None
                sample_ref = os.path.relpath(source, reference_root).replace(os.sep, "/")
            else:
                fn = os.path.basename(source)
                # Namespace by articulation to avoid cross-pad collisions.
                safe_fn = f"{art_id}__{fn}"
                if safe_fn in used_filenames:
                    stem, ext = os.path.splitext(safe_fn)
                    k = 2
                    while f"{stem}_{k}{ext}" in used_filenames:
                        k += 1
                    safe_fn = f"{stem}_{k}{ext}"
                used_filenames.add(safe_fn)
                copy_plan.append((source, safe_fn))
                sample_ref = safe_fn

            layers.append({
                "velocityMin": zone.vel_min,
                "velocityMax": zone.vel_max,
                "samples": [sample_ref],
            })

        if pad.receiving_note in used_notes:
            warnings.append(
                f"note collision: {art_id} and {used_notes[pad.receiving_note]} "
                f"both on MIDI note {pad.receiving_note}")
        else:
            used_notes[pad.receiving_note] = art_id

        art = {
            "name": pad.name or art_id,
            "group": _group_for(canonical),
            "midiNote": pad.receiving_note,
        }
        if reference:
            # Breakbeat joins sourcePath + each layer sample.  Store relative
            # names here; an absolute layer value would be concatenated and
            # produce an invalid path in the C loader.
            art["sourcePath"] = reference_root
        art["layers"] = layers
        v4_artics[art_id] = art

    manifest = {
        "format": "breakbeat",
        "version": 4,
        "name": kit_name,
        "articulations": v4_artics,
        "createdAt": datetime.datetime.now().isoformat(),
        "createdBy": "adg2bkbt",
        "source": "ableton_drum_rack",
    }
    return manifest, copy_plan, warnings


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_inspect(args) -> int:
    root = _read_adg_xml(args.adg)
    pads = parse_drum_rack(root)
    if not pads:
        print("No Drum Rack pads found. Is this an Instrument Rack or an "
              "audio-effect rack rather than a Drum Rack?", file=sys.stderr)
        return 1
    print(f"Drum Rack: {os.path.basename(args.adg)}  ({len(pads)} pads)\n")
    for pad in pads:
        canonical = classify(pad.name)
        tag = canonical or f"(unmapped → x_{_safe_id(pad.name)})"
        print(f"  note {pad.receiving_note:3d}  {pad.name!r:24s} → {tag}")
        for z in pad.zones:
            loc = z.path or (("/".join(z.rel_elements) + "/" + z.name) if z.rel_elements else z.name)
            print(f"        vel {z.vel_min:3d}-{z.vel_max:3d}  {loc}")
    return 0


def cmd_convert(args) -> int:
    adg_path = args.adg
    root = _read_adg_xml(adg_path)
    pads = parse_drum_rack(root)
    if not pads:
        print("No Drum Rack pads found — nothing to convert.", file=sys.stderr)
        return 1

    kit_name = _validated_kit_name(
        args.name or os.path.splitext(os.path.basename(adg_path))[0]
    )
    resolver = SampleResolver(adg_path, args.samples_dir)
    manifest, copy_plan, warnings = build_kit(pads, resolver, kit_name, args.reference)

    if not manifest["articulations"]:
        print("No articulations could be built (no samples resolved). "
              "Pass --samples-dir pointing at where the .wav files live.",
              file=sys.stderr)
        for w in warnings:
            print(f"  ! {w}", file=sys.stderr)
        return 1

    out_root = os.path.abspath(args.output)
    kit_dir = os.path.join(out_root, kit_name)
    os.makedirs(out_root, exist_ok=True)
    stage_dir = tempfile.mkdtemp(prefix=f".{_safe_id(kit_name)}.stage-", dir=out_root)
    backup_path = stage_dir + ".previous"
    copied = 0
    published = False

    try:
        samples_dir = os.path.join(stage_dir, "samples")
        os.makedirs(samples_dir)
        for src, dest_fn in copy_plan:
            shutil.copy2(src, os.path.join(samples_dir, dest_fn))
            copied += 1

        manifest_path = os.path.join(stage_dir, "manifest.json")
        with open(manifest_path, "w") as f:
            json.dump(manifest, f, indent=2)
            f.flush()
            os.fsync(f.fileno())

        had_previous = os.path.lexists(kit_dir)
        if had_previous:
            os.replace(kit_dir, backup_path)
        try:
            os.replace(stage_dir, kit_dir)
            published = True
        except Exception:
            if had_previous and os.path.lexists(backup_path):
                os.replace(backup_path, kit_dir)
            raise

        if had_previous:
            if os.path.isdir(backup_path) and not os.path.islink(backup_path):
                shutil.rmtree(backup_path)
            else:
                os.unlink(backup_path)
    finally:
        if not published and os.path.isdir(stage_dir):
            shutil.rmtree(stage_dir)

    print(f"Kit written: {kit_dir}")
    print(f"  articulations : {len(manifest['articulations'])}")
    print(f"  samples       : {copied} copied"
          + ("  (referenced in place)" if args.reference else ""))
    for art_id, art in manifest["articulations"].items():
        n_layers = len(art["layers"])
        print(f"    {art_id:22s} note={art['midiNote']:3d}  {n_layers} vel layer(s)")
    if warnings:
        print(f"\n  {len(warnings)} warning(s):")
        for w in warnings:
            print(f"    ! {w}")

    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Convert an Ableton Live Drum Rack (.adg) into a Breakbeat v4 kit.")
    sub = p.add_subparsers(dest="command", required=True)

    pi = sub.add_parser("inspect", help="list pads, notes, and sample refs without writing")
    pi.add_argument("adg", help="path to the .adg Drum Rack preset")
    pi.set_defaults(func=cmd_inspect)

    pc = sub.add_parser("convert", help="convert to a v4 kit directory")
    pc.add_argument("adg", help="path to the .adg Drum Rack preset")
    pc.add_argument("-o", "--output", default=".", help="output directory (kit dir created inside)")
    pc.add_argument("-n", "--name", help="kit name (default: .adg filename)")
    pc.add_argument("--samples-dir", help="search root for samples with stale/missing paths")
    pc.add_argument("--reference", action="store_true",
                    help="reference samples by absolute path instead of copying them")
    pc.set_defaults(func=cmd_convert)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ET.ParseError as e:
        print(f"Failed to parse .adg XML: {e}", file=sys.stderr)
        return 2
    except FileNotFoundError as e:
        print(f"File not found: {e}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as e:
        print(f"Conversion failed: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
