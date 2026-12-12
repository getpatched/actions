import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import build_ci


class SourceRepositoryTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.originals = self.root / "originals"
        self.originals.mkdir()
        self.repository = self.root / "repository"
        self.original = "fixture_1.0.orig.tar.gz"
        self.packaging = "fixture_1.0-1+getpatched1.debian.tar.xz"
        self.descriptor = "fixture_1.0-1+getpatched1.dsc"
        self.version = "4:1.0-1+getpatched1"
        content = b"original bytes"
        (self.originals / self.original).write_bytes(content)
        self.assets = [{"name": self.original, "bytes": len(content),
                        "sha256": hashlib.sha256(content).hexdigest()}]
        self.fields = [f"Source: fixture\nVersion: {self.version}\nChecksums-Sha256:"]
        self.fields.append(f" {self.assets[0]['sha256']} {len(content)} {self.original}")
        self.fields.append(f" {hashlib.sha256(b'packaging').hexdigest()} 9 {self.packaging}")

    def prepare(self):
        def export(container, remote, destination, limit):
            self.assertEqual(container, "builder")
            self.assertEqual(remote, f"/reports/source/{destination.name}")
            if destination.name == self.descriptor:
                destination.write_text("\n".join(self.fields) + "\n")
            else:
                self.assertEqual(destination.name, self.packaging)
                destination.write_bytes(b"packaging")
        with patch.object(build_ci, "export_file", side_effect=export):
            return build_ci.prepare_source_repository("builder", self.repository, self.originals,
                                                        self.assets, "fixture", self.version)

    def test_selects_descriptor_and_archives_for_epoch_version(self):
        directory = self.prepare()
        self.assertEqual({path.name for path in directory.iterdir()},
                         {self.descriptor, self.original, self.packaging})
        self.assertEqual((directory / self.original).read_bytes(), b"original bytes")

    def test_rejects_descriptor_that_changes_an_original_pin(self):
        self.fields[1] = self.fields[1].replace(self.assets[0]["sha256"], "b" * 64)
        with self.assertRaisesRegex(ValueError, "original pin"):
            self.prepare()

    def test_rejects_archives_outside_the_selected_package(self):
        self.fields[2] = self.fields[2].replace(self.packaging, "../foreign.tar.xz")
        with self.assertRaisesRegex(ValueError, "unexpected archive"):
            self.prepare()
