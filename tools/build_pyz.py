"""Builds hashlinks.pyz: one file that runs with any Python 3.10+, nothing to install.

python3 tools/build_pyz.py      # writes dist/hashlinks.pyz
python3 dist/hashlinks.pyz --help
"""

import os
import shutil
import sys
import tempfile
import zipapp

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main():
    out = os.path.join(ROOT, "dist", "hashlinks.pyz")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copytree(
            os.path.join(ROOT, "hashlinks"),
            os.path.join(tmp, "hashlinks"),
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        zipapp.create_archive(tmp, out, interpreter="/usr/bin/env python3", main="hashlinks:main", compressed=True)
    print(out)


if __name__ == "__main__":
    sys.exit(main())
