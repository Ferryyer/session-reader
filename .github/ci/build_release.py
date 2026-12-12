"""Build only committed source and publish no local ownership metadata."""

import argparse
import gzip
import hashlib
import io
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def repack(source: Path, destination: Path, epoch: int) -> None:
    """Copy the sdist payload without build-machine names, IDs or wall-clock times."""
    with (
        tarfile.open(source, "r:gz") as raw,
        destination.open("xb") as output,
        gzip.GzipFile(filename="", fileobj=output, mode="wb", mtime=epoch) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        for entry in sorted(raw.getmembers(), key=lambda item: item.name):
            if not (entry.isfile() or entry.isdir()):
                raise ValueError("Expected regular files and directories in the sdist")
            clean = tarfile.TarInfo(entry.name)
            clean.type = entry.type
            clean.size = entry.size
            clean.mtime = epoch
            clean.mode = 0o755 if entry.isdir() or entry.mode & 0o111 else 0o644
            archive.addfile(clean, raw.extractfile(entry) if entry.isfile() else None)


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def build_release(no_isolation: bool = False) -> None:
    commit = git("rev-parse", "HEAD").decode().strip()
    timestamp = git("show", "-s", "--format=%ct", commit).decode().strip()
    env = dict(os.environ, SOURCE_DATE_EPOCH=timestamp)
    build = [sys.executable, "-m", "build"]
    if no_isolation:
        build.append("--no-isolation")
    print(f"Building session-reader from {commit}", flush=True)
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        checkout = work / "checkout"
        raw = work / "raw"
        packages = work / "packages"
        packages.mkdir()
        # A local helper under scripts/ would otherwise become an installed module.
        tree = git("archive", "--format=tar", commit)
        with tarfile.open(fileobj=io.BytesIO(tree), mode="r:") as source:
            source.extractall(checkout, filter="data")
        subprocess.run(
            [*build, "--sdist", "--outdir", raw, checkout], cwd=work, env=env, check=True
        )
        (original,) = raw.glob("*.tar.gz")
        source_package = packages / original.name
        repack(original, source_package, int(timestamp))
        subprocess.run(
            [*build, "--wheel", "--outdir", packages, source_package],
            cwd=work,
            env=env,
            check=True,
        )
        (wheel,) = packages.glob("*.whl")
        files = {p.name: p.read_bytes() for p in (wheel, source_package)}
        files["SHA256SUMS"] = "".join(
            f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items()
        ).encode("ascii")
        destination = ROOT / "dist"
        destination.mkdir(exist_ok=True)
        if any((destination / name).exists() for name in files):
            raise FileExistsError("Release files already exist in dist/")
        for name, data in files.items():
            with (destination / name).open("xb") as output:
                output.write(data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-isolation", action="store_true", help="Use installed build tools")
    build_release(parser.parse_args().no_isolation)
