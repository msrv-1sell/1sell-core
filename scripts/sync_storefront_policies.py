"""Verify the bundled policy files or restore them from the pinned 1sell Registry commit."""

import argparse
import json
import re
import subprocess
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PIN = ROOT / "scripts/storefront-policy-source.json"
DATA = ROOT / "src/core/data"
FILES = ("storefront-policies.json", "storefront-policies.schema.json")


class SnapshotError(ValueError):
    pass


def synchronize(registry: Path | None, pin: Path, data: Path) -> str:
    source = json.loads(pin.read_bytes())
    revision = source["revision"]
    digests = source["sha256"]
    if not re.fullmatch(r"[a-f0-9]{40}", revision) or set(digests) != set(FILES):
        raise SnapshotError("Invalid storefront policy source pin")

    contents = {}
    for name in FILES:
        if registry is None:
            contents[name] = (data / name).read_bytes()
        else:
            contents[name] = subprocess.check_output(
                ["git", "-C", str(registry), "show", f"{revision}:{name}"],
                stderr=subprocess.DEVNULL,
            )
        if sha256(contents[name]).hexdigest() != digests[name]:
            raise SnapshotError(f"{name} does not match the pinned registry digest")

    if registry is not None:
        for name, blob in contents.items():
            path = data / name
            if not path.exists() or path.read_bytes() != blob:
                path.write_bytes(blob)
    return revision


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, help="restore the files from this local 1sell-registry checkout")
    args = parser.parse_args()
    try:
        revision = synchronize(args.registry, PIN, DATA)
    except SnapshotError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError):
        parser.exit(1, "Cannot verify the pinned storefront policy files.\n")
    print(f"Storefront policies match registry commit {revision}.")


if __name__ == "__main__":
    main()
