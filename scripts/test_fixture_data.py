import io
from pathlib import Path
import tarfile
import tempfile
import unittest

from fixture_data import BoundedReader, install


class Fixtures(unittest.TestCase):
    def unpack(self, entries):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        assets = Path(root.name) / "assets"
        assets.mkdir()
        with tarfile.open(assets / "test-data.tar.gz", "w:gz") as tar:
            for name, kind in entries:
                member = tarfile.TarInfo(name)
                member.type = kind
                member.size = 3
                tar.addfile(member, io.BytesIO(b"abc"))
        output = Path(root.name) / "test"
        install(assets, output)
        return output

    def test_bound_uncompressed_data_including_headers(self):
        reader = BoundedReader(io.BytesIO(b"12345"))
        reader.remaining = 4
        self.assertEqual(reader.read(3), b"123")
        with self.assertRaises(ValueError):
            reader.read(1024)

    def test_distribution_font_tests_use_the_sibling_pdf_corpus(self):
        target = self.unpack([("test-abc/unittestcases/xr01.pdf", tarfile.REGTYPE),
                              ("test-abc/tests/type3.pdf", tarfile.REGTYPE),
                              ("test-abc/tests/fonts.pdf", tarfile.REGTYPE),
                              ("test-abc/tests/sub/foo.pdf", tarfile.REGTYPE),
                              ("test-abc/tests/gen.py", tarfile.REGTYPE)])
        for name in ("type3.pdf", "fonts.pdf"):
            self.assertEqual((target / "tests" / name).read_bytes(), b"abc")
        self.assertFalse((target / "tests/gen.py").exists())
        self.assertFalse((target / "tests/sub/foo.pdf").exists())

    def test_extract_only_data(self):
        target = self.unpack([("test-abc/tool.c", tarfile.REGTYPE),
                              ("test-abc/unittestcases/sub/foo.pdf", tarfile.REGTYPE)])
        self.assertEqual((target / "unittestcases/sub/foo.pdf").read_bytes(), b"abc")
        self.assertFalse((target / "tool.c").exists())

    def test_reject_unsafe_and_empty_data(self):
        for entries in [[("test/unittestcases/../foo", tarfile.REGTYPE)],
                        [("test/unittestcases/foo", tarfile.SYMTYPE)],
                        [("test/unittestcases/foo", tarfile.LNKTYPE)],
                        [("test/unittestcases/foo", tarfile.REGTYPE)] * 2,
                        [("test/tests/fonts.pdf", tarfile.REGTYPE)],
                        [("test/foo", tarfile.REGTYPE)]]:
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                self.unpack(entries)

    def test_fixture_order(self):
        script = Path(__file__).with_name("build.sh").read_text()
        self.assertLess(script.index("/fixture_data.py"), script.index("dpkg-buildpackage"))
        self.assertLess(script.index('export USER='), script.index("dpkg-buildpackage"))
