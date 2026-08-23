# adg2bkbt

Convert an **Ableton Live Drum Rack** (`.adg`) into a **Breakbeat v4 kit**
(`manifest.json` + `samples/`) that the Breakbeat C engine loads directly.

Standalone, stdlib-only (Python 3.9+), no third-party dependencies.

## What it does

An `.adg` is a gzip-compressed XML preset. A Drum Rack holds one
`DrumBranchPreset` per pad; each pad carries a receiving MIDI note and a
Simpler/Sampler device whose sample map references one or more `.wav` files,
optionally split into velocity zones. `adg2bkbt`:

- walks every pad, decoding the (inverted) `ReceivingNote` → MIDI note,
- maps each pad name to a **canonical Breakbeat articulation**
  (`kick`, `snare`, `hh_open`, `tom_1`, …) — unmapped pads keep an
  `x_`-prefixed id so they're still playable,
- turns velocity zones into velocity layers,
- resolves each sample file on disk, and
- writes a v4 kit directory (`manifest.json` + `samples/`) through a staged
  replacement so a failed copy does not corrupt an existing kit.

## Usage

```bash
# Inspect a rack — pads, decoded notes, articulation mapping, sample refs
python adg2bkbt.py inspect MyKit.adg

# Convert to a kit directory (embeds samples into <out>/<kit>/samples/)
python adg2bkbt.py convert MyKit.adg -o kits/

# Recover samples whose stored path is stale (moved off the original machine)
python adg2bkbt.py convert MyKit.adg -o kits/ --samples-dir ~/Music/Samples

# Reference samples in place (absolute sourcePath) instead of copying
python adg2bkbt.py convert MyKit.adg -o kits/ --reference

# Custom kit name
python adg2bkbt.py convert MyKit.adg -o kits/ -n "Studio Rock"
```

## Sample resolution

Live stores sample paths differently across versions. Each zone is resolved,
in order, by:

1. the absolute `<Path Value="…">` recorded in the `FileRef`, if it still exists;
2. a path rebuilt from the `<RelativePath>` element chain, relative to the
   `.adg` and to `--samples-dir`;
3. a recursive **basename search** under `--samples-dir`;
4. a sibling of the `.adg`.

Zones that can't be resolved are reported and skipped. Note collisions
(two pads on the same MIDI note) are warned about, not silently merged.

## Safety limits

ADG input is streamed instead of decompressed into memory in one step. The
converter rejects presets that expand beyond 512 MiB, exceed a 1000:1 gzip
expansion ratio (with a 64 KiB allowance for small valid files), nest XML more
than 200 levels, or contain more than 2,000,000 XML nodes. A custom kit name
must be a single folder name and cannot escape the selected output directory.

Run the maintained stdlib test gate with:

```bash
python -m unittest discover -v
```

## Kit format

The output matches the Breakbeat `.bkbt` **v4** manifest — flat JSON, no SFZ:

```
MyKit/
├── manifest.json      articulations{ id → { midiNote, group, layers[] } }
└── samples/*.wav
```

Each `layers[]` entry is `{ velocityMin, velocityMax, samples[] }`, ascending
by velocity — the layout `bb_loader.c` reads directly.

## Notes / caveats

- **ReceivingNote inversion.** Drum Rack pads store the receiving note
  inverted; `adg2bkbt` decodes `midiNote = 127 - value`. If `inspect` shows a
  kick on the wrong note for your rack, that's the assumption to check.
- `canonical_names.json` is vendored from the breakbeat repo
  (`engine/canonical_names.json`); keep it in sync if that list changes.
- Only Drum Racks are supported — Instrument Racks / audio-effect racks have
  no pad/note structure to convert.

## Origin

Extracted from the `breakbeat` repo's `ableton_adg_import.py` into a
standalone tool.
