"""Download the pinned k6 build and refuse any other bytes."""
import hashlib
import io
import platform
import sys
import tarfile
import urllib.request
from pathlib import Path

VERSION = "2.4.0"
SHA256 = {
    "amd64": "5a5ecf23529ccf93135bc7e5b0c1cd5126ecf5f2672e22eed1556a0ab74abb87",
    "arm64": "7bb415f59d81ad649a86f6da6b3e1bd2e4e64e84909deef13e9bca70608abccb",
}


def main(target: str) -> None:
    arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
    name = f"k6-v{VERSION}-linux-{arch}"
    with urllib.request.urlopen(f"https://github.com/grafana/k6/releases/download/v{VERSION}/{name}.tar.gz", timeout=120) as response:  # noqa: S310
        archive = response.read()
    if hashlib.sha256(archive).hexdigest() != SHA256[arch]:
        sys.exit("The k6 archive does not match its pinned checksum.")
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        binary = bundle.extractfile(f"{name}/k6")
        assert binary is not None
        Path(target).write_bytes(binary.read())
    Path(target).chmod(0o755)


if __name__ == "__main__":
    main(sys.argv[1])
