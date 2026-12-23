"""Discover uv or install a verified standalone binary under the provider lock."""

import hashlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

from packaging.tags import platform_tags
from packaging.version import InvalidVersion, Version

_MINIMUM_VERSION = Version("0.14.0")
_VERSION = "0.14.0"
# Published URLs and SHA-256 digests from https://pypi.org/pypi/uv/0.14.0/json.
_WHEELS = {
    "linux_armv6l": (
        "https://files.pythonhosted.org/packages/3a/39/6866b30554dfaf79561a31f57bb9fd6e2ecae03a846fe2fe6a804cc9504a/uv-0.14.0-py3-none-linux_armv6l.whl",
        "f995ddfbe13d7d9bd46ca922fba0166a983c322fba0b3ff3bdcf6e638eded0ac",
    ),
    "macosx_10_12_x86_64": (
        "https://files.pythonhosted.org/packages/cc/44/25800c67dc2bfc113b878c51d46efb9de2db785315106197530caa393fdf/uv-0.14.0-py3-none-macosx_10_12_x86_64.whl",
        "278b26679b8213678e50c675d44fe374086ae4451c10503021fba1745af1317f",
    ),
    "macosx_11_0_arm64": (
        "https://files.pythonhosted.org/packages/4f/b6/53273f03693939d28b735d44d37dadd578187efefab8f91e1b3fdfb5dbfe/uv-0.14.0-py3-none-macosx_11_0_arm64.whl",
        "facb765f1064d5831935155ff350e181a691aeb57671edac3df03e4fc19c43ee",
    ),
    "manylinux2014_aarch64.manylinux_2_17_aarch64.musllinux_1_1_aarch64": (
        "https://files.pythonhosted.org/packages/c3/9c/539451da25a0501c0512317f41678d73a97601e29693ea0737a4b3967c24/uv-0.14.0-py3-none-manylinux2014_aarch64.manylinux_2_17_aarch64.musllinux_1_1_aarch64.whl",
        "8e0f49f43a6b8dffa1101e53543e751f8ef2b89e2554b820dfd556bc4a4ae3c3",
    ),
    "manylinux2014_armv7l.manylinux_2_17_armv7l.musllinux_1_1_armv7l": (
        "https://files.pythonhosted.org/packages/16/40/246d27892a59ea9e39367fe7cb54e96e99134290c3bb2d1564d6def2c993/uv-0.14.0-py3-none-manylinux2014_armv7l.manylinux_2_17_armv7l.musllinux_1_1_armv7l.whl",
        "6e5b5b5e8672d29d7f1671354c8261093f797dabb6953ee16cd99c68f5048356",
    ),
    "manylinux2014_armv7l.manylinux_2_17_armv7l": (
        "https://files.pythonhosted.org/packages/86/7c/8290af9a3efa1ca80c8a9054883dd7a08349ca3fc2b473469b354ff73bbd/uv-0.14.0-py3-none-manylinux2014_armv7l.manylinux_2_17_armv7l.whl",
        "adc18cc234df422e60094df19a0600bc53c62d212b37c63feef59b13fce75bf7",
    ),
    "manylinux2014_i686.manylinux_2_17_i686": (
        "https://files.pythonhosted.org/packages/63/9c/3d69db8391ea56342ccc6623cd2cd58528c568b2104853371194227a7ac7/uv-0.14.0-py3-none-manylinux2014_i686.manylinux_2_17_i686.whl",
        "b7d4195bfbeb7c2024b12009654e2a7636deba35f876c79ce6edc1ae3100178c",
    ),
    "manylinux2014_ppc64le.manylinux_2_17_ppc64le": (
        "https://files.pythonhosted.org/packages/78/6e/02001259f6091e8b761e104b18d810800d094e2086f5537afa6caf7f17c8/uv-0.14.0-py3-none-manylinux2014_ppc64le.manylinux_2_17_ppc64le.whl",
        "f76bae0a3001c6e7ca7c123ee31f6c52038ede3ff49a65208c46c5ba30c0530b",
    ),
    "manylinux2014_s390x.manylinux_2_17_s390x": (
        "https://files.pythonhosted.org/packages/97/8e/e8451fbf6cf3cb6dcd7ffe5c83c4e5aeaabddc6014837bfcd32e07d1c51e/uv-0.14.0-py3-none-manylinux2014_s390x.manylinux_2_17_s390x.whl",
        "7f01a31d838fed17163de07fde05953ce0d24ecf435346973f7864a1905bfd25",
    ),
    "manylinux2014_x86_64.manylinux_2_17_x86_64": (
        "https://files.pythonhosted.org/packages/82/2e/71128f4d8235d7d82560f0c9ab305f26880a2122e4402f464dff7aae14f1/uv-0.14.0-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
        "db600d1278ae358b79cad74f956e1e147a9d234303dbf67c2749bb9f0446bb66",
    ),
    "manylinux_2_28_aarch64": (
        "https://files.pythonhosted.org/packages/c0/6d/7b67b9def9b7f3fa40141c2fba461f33e88d3c55f0be90e55c77386b201d/uv-0.14.0-py3-none-manylinux_2_28_aarch64.whl",
        "48006965143d897c13ea391911db5611305bddbfb87cd3703ee5ffe72515a471",
    ),
    "manylinux_2_31_riscv64.musllinux_1_1_riscv64": (
        "https://files.pythonhosted.org/packages/91/45/5e80173f95df4f19570208b6a66a1a5029803db63ccaca195b4a60696b17/uv-0.14.0-py3-none-manylinux_2_31_riscv64.musllinux_1_1_riscv64.whl",
        "6b062f795f4355ef7dd4a0591e59c1ec67d08ac040c5969af2e4c76459f13506",
    ),
    "manylinux_2_31_riscv64": (
        "https://files.pythonhosted.org/packages/f1/c0/1247807f7f0513d2c80978d048d2e3d9ffdbb943760b0f7c7702c54c9f37/uv-0.14.0-py3-none-manylinux_2_31_riscv64.whl",
        "5e0746cacd821e052f5563aaee7388d574cf8fa8668ba7af77982ec188e08570",
    ),
    "musllinux_1_1_i686": (
        "https://files.pythonhosted.org/packages/a5/96/7ce91b22fef9d0a88fc0dab57278ae34a192d6722e3af54bf255929021e3/uv-0.14.0-py3-none-musllinux_1_1_i686.whl",
        "db8a184f9fce0f7934cdf2878230404cb089ea97661d2b61a7796e6bb6a94ba7",
    ),
    "musllinux_1_1_x86_64": (
        "https://files.pythonhosted.org/packages/68/ba/1a01887e40acfd13ac021213936e7d120ff6c3bc938b61a1a6bec2159a3a/uv-0.14.0-py3-none-musllinux_1_1_x86_64.whl",
        "f8931a38a233d76dcd5ce36056d53d5e9cd3d68b0eecbd8a4efdf059abdd731c",
    ),
    "win32": (
        "https://files.pythonhosted.org/packages/64/f0/b254ce0bc88d76e319cc04e8c0f89ae3289e82c9dd4285e2a6872fff15f3/uv-0.14.0-py3-none-win32.whl",
        "e6d4a62a6cde056f2cdafd725935f6891782578e28ae3779db1ad0bd37a70432",
    ),
    "win_amd64": (
        "https://files.pythonhosted.org/packages/bf/58/06a44d31faa6c149eb8ff52b5f8788a1a7ab49a99600d648c49c96d0f53d/uv-0.14.0-py3-none-win_amd64.whl",
        "bf2aa77b0798ddc74520593c4a89f37deca603761eec08a792587a934f42ecb3",
    ),
    "win_arm64": (
        "https://files.pythonhosted.org/packages/e6/65/a1ecdbc0a69e69aaa5774e78c91db1574936e6a0c28de130b3e23f28ca23/uv-0.14.0-py3-none-win_arm64.whl",
        "f16a8c333b11056609b5827f2ea7fe863fd73b6110cc8626bcb4ff1e848f34c5",
    ),
}


def _compatible(executable: Path, *, pinned: bool = False) -> bool:
    try:
        output = subprocess.check_output(
            [executable, "--version"], stderr=subprocess.DEVNULL, text=True, timeout=10
        ).split()
        if len(output) < 2 or output[0] != "uv":
            return False
        return (
            output[1] == _VERSION if pinned else Version(output[1]) >= _MINIMUM_VERSION
        )
    except OSError, subprocess.SubprocessError, InvalidVersion, UnicodeError:
        return False


def _download(binary: Path, update: Callable[[str], None]) -> None:
    platforms = {
        tag: wheel for tags, wheel in _WHEELS.items() for tag in tags.split(".")
    }
    wheel = next((platforms[tag] for tag in platform_tags() if tag in platforms), None)
    if not wheel:
        raise RuntimeError("No pinned uv wheel for this platform. Install uv on PATH.")
    url, expected = wheel
    binary.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    update(f"Downloading uv {_VERSION}")
    with tempfile.TemporaryDirectory(dir=binary.parent) as temp:
        archive = Path(temp) / "uv.whl"
        candidate = Path(temp) / binary.name
        try:
            with urlopen(url, timeout=30) as response, archive.open("xb") as output:
                shutil.copyfileobj(response, output)
            with archive.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != expected:
                    raise RuntimeError("Downloaded uv checksum mismatch")
            update("Installing uv")
            with ZipFile(archive) as package, candidate.open("xb") as output:
                with package.open(
                    f"uv-{_VERSION}.data/scripts/{binary.name}"
                ) as source:
                    shutil.copyfileobj(source, output)
            candidate.chmod(0o700)
            if not _compatible(candidate, pinned=True):
                raise RuntimeError("Downloaded uv failed version verification")
            candidate.replace(binary)
        except (OSError, BadZipFile, KeyError, HTTPException) as error:
            raise RuntimeError(
                "Could not install verified uv. Install uv on PATH or check network access."
            ) from error


def resolve(root: Path, update: Callable[[str], None]) -> Path:
    """Prefer a compatible existing uv and respect offline and download policies."""
    existing = shutil.which("uv")
    if existing and _compatible(Path(existing)):
        return Path(existing)
    binary = root / ".tools" / _VERSION / ("uv.exe" if os.name == "nt" else "uv")
    if binary.is_file() and _compatible(binary, pinned=True):
        return binary
    policy = os.getenv("ANVIL_UV_DOWNLOADS", "auto").strip().lower()
    if policy not in {"auto", "never"}:
        raise ValueError("ANVIL_UV_DOWNLOADS must be auto or never")
    if policy == "never" or any(
        os.getenv(flag, "").lower() in {"1", "true", "yes", "on"}
        for flag in ("UV_OFFLINE", "UV_NO_INDEX")
    ):
        raise RuntimeError(
            f"Provider setup requires uv on PATH (>={_MINIMUM_VERSION}). Automatic uv downloads are disabled."
        )
    _download(binary, update)
    return binary
