# /// script
# requires-python = ">=3.14"
# dependencies = ["wheel==0.48.0"]
# ///
"""Add the Rust engine to a staged Anvil wheel without changing package metadata."""

from __future__ import annotations

import argparse
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def main() -> None:
    """Build a platform wheel from a universal wheel and a native executable."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("executable", type=Path)
    parser.add_argument(
        "platform",
        choices=(
            "win_amd64",
            "linux_x86_64",
            "linux_aarch64",
            "macosx_13_0_arm64",
            "macosx_13_0_x86_64",
        ),
    )
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    if not args.wheel.name.endswith("-py3-none-any.whl"):
        parser.error("expected a universal py3-none-any base wheel")
    executable_name = (
        "anvil-rust-engine.exe" if args.platform == "win_amd64" else "anvil-rust-engine"
    )
    if args.executable.name != executable_name or not args.executable.is_file():
        parser.error(f"expected a built {executable_name} executable")

    args.out_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as directory:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "wheel",
                "unpack",
                str(args.wheel),
                "--dest",
                directory,
            ],
            check=True,
        )
        (unpacked,) = Path(directory).iterdir()
        (metadata,) = unpacked.glob("*.dist-info/WHEEL")
        wheel_metadata = metadata.read_text(encoding="utf-8")
        if (
            "Tag: py3-none-any\n" not in wheel_metadata
            or "Root-Is-Purelib: true\n" not in wheel_metadata
        ):
            parser.error("the base wheel metadata must describe a pure Python wheel")
        metadata.write_text(
            wheel_metadata.replace(
                "Tag: py3-none-any\n", f"Tag: py3-none-{args.platform}\n"
            ).replace("Root-Is-Purelib: true\n", "Root-Is-Purelib: false\n"),
            encoding="utf-8",
            newline="\n",
        )

        destination = unpacked / "anvil" / "_bin" / executable_name
        destination.parent.mkdir()
        shutil.copyfile(args.executable, destination)
        destination.chmod(
            stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "wheel",
                "pack",
                str(unpacked),
                "--dest-dir",
                str(args.out_dir),
            ],
            check=True,
        )


if __name__ == "__main__":
    main()
