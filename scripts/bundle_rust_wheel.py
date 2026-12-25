# /// script
# requires-python = ">=3.14"
# dependencies = ["wheel==0.48.0"]
# ///
"""Bundle Anvil's Rust front end and engine in a platform wheel."""

from __future__ import annotations

import argparse
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def main() -> None:
    """Build a platform wheel using the two executables from one Cargo build."""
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
    frontend = args.executable.with_name(
        "anvil.exe" if args.platform == "win_amd64" else "anvil"
    )
    if not frontend.is_file():
        parser.error(f"expected a built {frontend.name} alongside {executable_name}")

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

        # Native wheels install the actual executables in the scripts scheme.
        # Leave all other entry points (including third-party extension groups) intact.
        entries = metadata.with_name("entry_points.txt")
        text = entries.read_text(encoding="utf-8")
        launcher = "anvil = anvil._cli_launcher:main"
        if text.splitlines().count(launcher) != 1:
            parser.error("expected the portable Anvil console entry point")
        entries.write_text(text.replace(launcher, ""), encoding="utf-8", newline="\n")
        binary_directory = unpacked / f"{unpacked.name}.data" / "scripts"
        binary_directory.mkdir(parents=True)
        for executable, name in (
            (args.executable, executable_name),
            (frontend, frontend.name),
        ):
            destination = binary_directory / name
            shutil.copyfile(executable, destination)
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
