"""Stage pinned upstream unit-test data in the offline container only."""
from pathlib import Path
import gzip
import hashlib
import json
import sys
import shutil
import tarfile


class BoundedReader:
    # Bound headers and padding too, before tarfile allocates extended records.
    def __init__(self, stream):
        self.stream = stream
        self.remaining = 64 * 1024 * 1024

    def read(self, size):
        data = self.stream.read(min(size, self.remaining + 1))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise ValueError("Test data exceeds unpacked limit")
        return data


def install(assets, destination):
    archive = assets / "test-data.tar.gz"
    destination.mkdir()
    used = 0
    paths = set()
    with gzip.open(archive, "rb") as stream, tarfile.open(fileobj=BoundedReader(stream), mode="r|") as source:
        for index, member in enumerate(source):
            if index >= 4096 or len(member.name) > 1024:
                raise ValueError("Too many test data entries or oversized path")
            parts = member.name.split("/")
            if any(part in ("", ".", "..") for part in parts) or not (member.isdir() or member.isreg()):
                raise ValueError("Unsafe test data member")
            used += member.size
            if member.size < 0 or used > 64 * 1024 * 1024:
                raise ValueError("Test data exceeds unpacked limit")
            if member.isdir() or len(parts) < 3:
                continue
            # Poppler's font tests read sibling PDFs outside unittestcases.
            font_data = parts[1] == "tests" and len(parts) == 3 and parts[2].endswith(".pdf")
            if parts[1] != "unittestcases" and not font_data:
                continue
            path = destination.joinpath(*parts[1:])
            if path in paths:
                raise ValueError("Duplicate test data member")
            paths.add(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with source.extractfile(member) as reader, path.open("xb") as writer:
                shutil.copyfileobj(reader, writer)
    if not any(path.relative_to(destination).parts[0] == "unittestcases" for path in paths):
        raise ValueError("Missing upstream unit-test data")


def replace_padding(pdf, start):
    # The detached RSA signature ends before a private packet (tag 61).
    # PDF hex strings ignore whitespace. Preserve length and both signed ranges.
    padding = b"fdff000024d4" + b"00" * 9428
    end = start + len(padding)
    if pdf[start:end + 1] != padding + b">":
        raise ValueError("Unexpected OpenPGP padding")
    return pdf[:start] + b" " * len(padding) + pdf[end:]


def adjust(destination, target, assets):
    for asset in assets:
        if "fixtureAdjustment" not in asset:
            continue
        if (target != "debian-trixie-amd64" or asset["name"] != "test-data.tar.gz"
                or asset["fixtureAdjustment"] != "poppler-pgp-padding-v1"):
            raise ValueError("Unsupported test fixture adjustment")
        path = destination / "unittestcases/some-text-pgp_signed.pdf"
        original = path.read_bytes()
        before = hashlib.sha256(original).hexdigest()
        if before != "086c4a90f8a5e15c0ac0e327565eee7c0b771c742d37a14a6e4adc28eaa3adf6":
            raise ValueError("Unexpected Poppler test PDF")
        # Offset 82991 opens the hex string, followed by 566 signature bytes.
        updated = replace_padding(original, 82992 + 2 * 566)
        after = hashlib.sha256(updated).hexdigest()
        if after != "562ca68a5284efc252ddf1fa594e1312f36923c20a4c2b6e33b272c667e73775":
            raise ValueError("Unexpected adjusted PDF digest")
        path.write_bytes(updated)
        print(f"Test fixture poppler-pgp-padding-v1 SHA256 {before} -> {after}", flush=True)


if __name__ == "__main__":
    target, = sys.argv[1:]
    destination = Path("/build/test")
    install(Path("/test-assets"), destination)
    config = json.loads((Path("/recipe/ci") / target / "test-assets.json").read_text())
    adjust(destination, target, config["assets"])
