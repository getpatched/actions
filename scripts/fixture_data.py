"""Stage pinned upstream unit-test data in the offline container only."""
from pathlib import Path
import gzip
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


if __name__ == "__main__":
    install(Path("/test-assets"), Path("/build/test"))
