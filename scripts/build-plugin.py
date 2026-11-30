"""Build plugin/dist/<id>-<version>.zip, the package WorkSwarm imports.

    python build-plugin.py <plugin/exhibit> <plugin/dist>

The same zip plugin/package.ps1 builds on Windows: every file under the package
folder inside a top-level <id>/ folder, without caches. Prints the zip's path.
"""

import json
import sys
import zipfile
from pathlib import Path

SKIP_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache"}


def main() -> int:
    package, dist = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
    manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    dist.mkdir(parents=True, exist_ok=True)
    zip_path = dist / f"{manifest['id']}-{manifest['version']}.zip"
    zip_path.unlink(missing_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(package.rglob("*")):
            rel = path.relative_to(package)
            if not path.is_file() or path.suffix == ".pyc" or SKIP_DIRS & set(rel.parts):
                continue
            zf.write(path, f"{manifest['id']}/{rel.as_posix()}")
    print(zip_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
