#!/usr/bin/env python3
"""Stdlib regression suite for the standalone ADG converter."""

import contextlib
import gzip
import io
import json
import os
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import adg2bkbt


def _wav(path):
    with wave.open(path, "w") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(44100)
        output.writeframes(struct.pack("<h", 0) * 64)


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


class Adg2BkbtTests(unittest.TestCase):
    def _write_rack(self, root: Path, *, compressed: bool = True) -> tuple[Path, Path]:
        sample_dir = root / "Samples"
        sample_dir.mkdir()
        for filename in ("kick.wav", "snr_lo.wav", "snr_hi.wav", "oh.wav"):
            _wav(str(sample_dir / filename))

        xml = (
            "<Ableton><Branches>"
            + _branch("Kick", 36, [_part("kick", str(sample_dir / "kick.wav"))])
            + _branch(
                "Snare",
                38,
                [
                    _part("snr_lo", str(sample_dir / "snr_lo.wav"), 1, 80),
                    _part("snr_hi", str(sample_dir / "snr_hi.wav"), 81, 127),
                ],
            )
            + _branch("OH", 46, [_part("oh", str(sample_dir / "oh.wav"))])
            + _branch("Weird Perc", 60, [_part("gone", str(sample_dir / "gone.wav"))])
            + "</Branches></Ableton>"
        ).encode()
        adg = root / "TestKit.adg"
        adg.write_bytes(gzip.compress(xml) if compressed else xml)
        return adg, sample_dir

    def test_convert_builds_v4_kit_and_replaces_stale_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adg, _sample_dir = self._write_rack(root)

            parsed = adg2bkbt._read_adg_xml(str(adg))
            pads = adg2bkbt.parse_drum_rack(parsed)
            self.assertEqual(len(pads), 4)
            self.assertEqual(adg2bkbt.classify("Kick"), "kick")
            self.assertEqual(adg2bkbt.classify("OH"), "hh_open")
            self.assertIsNone(adg2bkbt.classify("Weird Perc"))

            output = root / "out"
            old_kit = output / "TestKit"
            old_kit.mkdir(parents=True)
            (old_kit / "stale.txt").write_text("old")
            args = adg2bkbt.build_parser().parse_args(
                ["convert", str(adg), "-o", str(output)]
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(adg2bkbt.cmd_convert(args), 0)

            kit = output / "TestKit"
            manifest = json.loads((kit / "manifest.json").read_text())
            self.assertEqual(manifest["format"], "breakbeat")
            self.assertEqual(manifest["version"], 4)
            articulations = manifest["articulations"]
            self.assertEqual(set(articulations), {"kick", "snare", "hh_open"})
            self.assertEqual(articulations["kick"]["midiNote"], 36)
            self.assertEqual(len(articulations["snare"]["layers"]), 2)
            self.assertEqual(articulations["snare"]["layers"][0]["velocityMax"], 80)
            self.assertFalse((kit / "stale.txt").exists())
            for articulation in articulations.values():
                for layer in articulation["layers"]:
                    for sample in layer["samples"]:
                        self.assertTrue((kit / "samples" / sample).is_file(), sample)

    def test_plain_xml_still_parses(self):
        with tempfile.TemporaryDirectory() as directory:
            adg, _sample_dir = self._write_rack(Path(directory), compressed=False)
            self.assertEqual(adg2bkbt._read_adg_xml(str(adg)).tag, "Ableton")

    def test_invalid_canonical_name_file_fails_loudly(self):
        with tempfile.TemporaryDirectory() as directory:
            invalid = Path(directory) / "canonical_names.json"
            invalid.write_text('{"canonical": []}')
            with self.assertRaisesRegex(RuntimeError, "no valid canonical name list"):
                adg2bkbt._load_canonical(str(invalid))

    def test_reference_manifest_matches_engine_path_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adg, _sample_dir = self._write_rack(root)
            pads = adg2bkbt.parse_drum_rack(adg2bkbt._read_adg_xml(str(adg)))
            manifest, copy_plan, _warnings = adg2bkbt.build_kit(
                pads,
                adg2bkbt.SampleResolver(str(adg), None),
                "Reference",
                True,
            )

            self.assertEqual(copy_plan, [])
            for articulation in manifest["articulations"].values():
                source_path = articulation["sourcePath"]
                for layer in articulation["layers"]:
                    for sample in layer["samples"]:
                        self.assertFalse(os.path.isabs(sample))
                        # Mirrors bb_loader.c: sourcePath + "/" + sample.
                        self.assertTrue(os.path.isfile(source_path + "/" + sample))

    def test_ambiguous_basename_search_does_not_guess(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adg = root / "rack.adg"
            adg.write_text("<Ableton />")
            search = root / "search"
            for folder in (search / "a", search / "b"):
                folder.mkdir(parents=True)
                _wav(str(folder / "same.wav"))
            zone = adg2bkbt.SampleZone("same.wav", "/missing/same.wav")
            resolver = adg2bkbt.SampleResolver(str(adg), str(search))

            self.assertIsNone(resolver.resolve(zone))
            self.assertIn("matches multiple files", resolver.failure_reason(zone))

    def test_uncompressed_byte_ceiling_stops_expansion(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.adg"
            path.write_bytes(gzip.compress(b"<Ableton>" + b"A" * 8192 + b"</Ableton>"))
            with self.assertRaisesRegex(ValueError, "expands past"):
                adg2bkbt._read_adg_xml(str(path), max_uncompressed_bytes=1024)

    def test_expansion_ratio_ceiling_stops_compressible_input(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ratio.adg"
            path.write_bytes(gzip.compress(b"<Ableton>" + b"A" * 8192 + b"</Ableton>"))
            with self.assertRaisesRegex(ValueError, "expansion exceeds"):
                adg2bkbt._read_adg_xml(
                    str(path),
                    max_uncompressed_bytes=16384,
                    max_expansion_ratio=2,
                    min_uncompressed_allowance=0,
                )

    def test_xml_depth_and_node_ceilings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            deep = root / "deep.adg"
            deep.write_bytes(gzip.compress(b"<a><b><c><d /></c></b></a>"))
            with self.assertRaisesRegex(ValueError, "nesting exceeds depth 3"):
                adg2bkbt._read_adg_xml(str(deep), max_depth=3)

            wide = root / "wide.adg"
            wide.write_bytes(gzip.compress(b"<a><b /><c /><d /></a>"))
            with self.assertRaisesRegex(ValueError, "exceeds 3 nodes"):
                adg2bkbt._read_adg_xml(str(wide), max_nodes=3)

    def test_truncated_gzip_is_reported_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "truncated.adg"
            path.write_bytes(gzip.compress(b"<Ableton />")[:-4])
            with self.assertRaisesRegex(ValueError, "invalid or truncated"):
                adg2bkbt._read_adg_xml(str(path))

    def test_custom_name_cannot_escape_output_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adg, _sample_dir = self._write_rack(root)
            output = root / "chosen"
            args = adg2bkbt.build_parser().parse_args(
                ["convert", str(adg), "-o", str(output), "-n", os.path.join("..", "outside")]
            )
            with self.assertRaisesRegex(ValueError, "one non-empty folder name"):
                adg2bkbt.cmd_convert(args)
            self.assertFalse((root / "outside").exists())

    def test_copy_failure_preserves_previous_kit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adg, _sample_dir = self._write_rack(root)
            output = root / "out"
            kit = output / "TestKit"
            kit.mkdir(parents=True)
            old_manifest = '{"name":"previous"}'
            (kit / "manifest.json").write_text(old_manifest)
            args = adg2bkbt.build_parser().parse_args(
                ["convert", str(adg), "-o", str(output)]
            )

            with mock.patch("adg2bkbt.shutil.copy2", side_effect=OSError("copy failed")):
                with self.assertRaisesRegex(OSError, "copy failed"):
                    adg2bkbt.cmd_convert(args)

            self.assertEqual((kit / "manifest.json").read_text(), old_manifest)
            self.assertEqual(list(output.glob(".*.stage-*")), [])

    def test_publish_failure_restores_previous_kit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adg, _sample_dir = self._write_rack(root)
            output = root / "out"
            kit = output / "TestKit"
            kit.mkdir(parents=True)
            old_manifest = '{"name":"previous"}'
            (kit / "manifest.json").write_text(old_manifest)
            args = adg2bkbt.build_parser().parse_args(
                ["convert", str(adg), "-o", str(output)]
            )
            real_replace = os.replace
            replace_count = 0

            def fail_second_replace(source, destination):
                nonlocal replace_count
                replace_count += 1
                if replace_count == 2:
                    raise OSError("publish failed")
                return real_replace(source, destination)

            with mock.patch("adg2bkbt.os.replace", side_effect=fail_second_replace):
                with self.assertRaisesRegex(OSError, "publish failed"):
                    adg2bkbt.cmd_convert(args)

            self.assertEqual((kit / "manifest.json").read_text(), old_manifest)
            self.assertEqual(list(output.glob(".*.stage-*")), [])


if __name__ == "__main__":
    unittest.main()
