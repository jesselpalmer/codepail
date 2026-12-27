"""Build jot: python3 build.py writes the program people run to dist/jot."""

import hashlib
from pathlib import Path

HERE = Path(__file__).resolve().parent


def built(source):
    """The program for this source, which knows its own build."""
    name = hashlib.sha256(source.encode()).hexdigest()[:8]
    return "#!/usr/bin/env python3\n" + source.replace('BUILD = "unbuilt"', f'BUILD = "{name}"')


if __name__ == "__main__":
    target = HERE / "dist" / "jot"
    target.parent.mkdir(exist_ok=True)
    target.write_text(built((HERE / "jot.py").read_text(encoding="utf-8")), encoding="utf-8")
    target.chmod(0o755)
    print("built dist/jot")
