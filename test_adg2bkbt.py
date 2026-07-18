#!/usr/bin/env python3
"""Smoke test: build a synthetic Drum Rack .adg, convert it, assert the
resulting v4 kit is well-formed. Stdlib only — run with `python test_adg2bkbt.py`."""

import gzip
import json
import os
import struct
import tempfile
import wave

import adg2bkbt


def _wav(path):
    with wave.open(path, "w") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(struct.pack("<h", 0) * 64)


def _part(name, path, vmin=1, vmax=127):
    return (
        f'<MultiSamplePart><Name Value="{name}"/>'
        f'<VelocityRange><Min Value="{vmin}"/><Max Value="{vmax}"/></VelocityRange>'
        f'<SampleRef><FileRef><Path Value="{path}"/>'
        f'<Name Value="{os.path.basename(path)}"/></FileRef></SampleRef></MultiSamplePart>'
    )


def _branch(name, recv, parts):
    return (
        f'<DrumBranchPreset><Name Value="{name}"/>'
        f'<BranchInfo><ReceivingNote Value="{127 - recv}"/></BranchInfo>'
        f'<MultiSampleMap><SampleParts>{"".join(parts)}</SampleParts></MultiSampleMap>'
        f'</DrumBranchPreset>'
    )


def test_convert():
    with tempfile.TemporaryDirectory() as d:
        sdir = os.path.join(d, "Samples")
        os.makedirs(sdir)
        for fn in ("kick.wav", "snr_lo.wav", "snr_hi.wav", "oh.wav"):
            _wav(os.path.join(sdir, fn))

        xml = (
            "<Ableton><Branches>"
            + _branch("Kick", 36, [_part("kick", f"{sdir}/kick.wav")])
            + _branch("Snare", 38, [
                _part("snr_lo", f"{sdir}/snr_lo.wav", 1, 80),
                _part("snr_hi", f"{sdir}/snr_hi.wav", 81, 127)])
            + _branch("OH", 46, [_part("oh", f"{sdir}/oh.wav")])
            + _branch("Weird Perc", 60, [_part("gone", f"{sdir}/gone.wav")])
            + "</Branches></Ableton>"
        )
        adg = os.path.join(d, "TestKit.adg")
        with gzip.open(adg, "wb") as f:
            f.write(xml.encode())

        # parse + classify
        root = adg2bkbt._read_adg_xml(adg)
        pads = adg2bkbt.parse_drum_rack(root)
        assert len(pads) == 4
        assert adg2bkbt.classify("Kick") == "kick"
        assert adg2bkbt.classify("OH") == "hh_open"
        assert adg2bkbt.classify("Weird Perc") is None  # short-anchor greed guarded

        # convert
        out = os.path.join(d, "out")
        rc = adg2bkbt.cmd_convert(adg2bkbt.build_parser().parse_args(
            ["convert", adg, "-o", out]))
        assert rc == 0

        kit = os.path.join(out, "TestKit")
        m = json.load(open(os.path.join(kit, "manifest.json")))
        assert m["format"] == "breakbeat" and m["version"] == 4
        arts = m["articulations"]
        # Weird Perc's sample is missing → skipped, leaving 3 articulations
        assert set(arts) == {"kick", "snare", "hh_open"}, arts
        assert arts["kick"]["midiNote"] == 36
        assert len(arts["snare"]["layers"]) == 2
        assert arts["snare"]["layers"][0]["velocityMax"] == 80
        # all referenced samples exist on disk
        for a in arts.values():
            for layer in a["layers"]:
                for s in layer["samples"]:
                    assert os.path.isfile(os.path.join(kit, "samples", s)), s

    print("ok")


if __name__ == "__main__":
    test_convert()
