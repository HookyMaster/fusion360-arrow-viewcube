"""Package ArrowViewCube for installation in Fusion."""
import argparse
import json
from pathlib import Path
import re
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[1]
NAME = "ArrowViewCube"
FILES = (f"{NAME}.manifest", f"{NAME}.py", "settings.json", "README.md", "LICENSE")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="Require a release tag matching the manifest version.")
    args = parser.parse_args()
    manifest = json.loads((ROOT / FILES[0]).read_text(encoding="utf-8"))
    UUID(manifest["id"])
    version = manifest["version"]
    if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) is None:
        parser.error(f"Expected a numeric manifest version, got {version!r}")
    if args.tag and args.tag != f"v{version}":
        parser.error(f"Tag {args.tag!r} does not match manifest version {version!r}")

    output = ROOT / "dist"
    output.mkdir(exist_ok=True)
    package = output / f"{NAME}-v{version}.zip"
    with ZipFile(package, "w", ZIP_DEFLATED) as archive:
        for filename in FILES:
            archive.write(ROOT / filename, f"{NAME}/{filename}")
    print(package)


if __name__ == "__main__":
    main()
