"""Run each list of commands on every version of jot in the current folder, and print what the last command did."""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
from pathlib import Path


def last(main, saved, commands):
    """[what it printed, its exit code] for the last command. What it printed is None when it crashed."""
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder, "list.json")
        os.environ["JOT_FILE"] = str(file)
        if saved is not None:
            file.write_bytes(saved.encode("utf-8", "surrogatepass"))
        for command in commands:
            # Encodes like a real terminal would, so that text it can't print fails here too.
            out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline="\n", write_through=True)
            with contextlib.redirect_stdout(out):
                try:
                    done = [out, main(command)]
                except Exception:
                    done = [None, 1]
        return [done[0] and done[0].buffer.getvalue().decode(), done[1]]


runs, answers = json.loads(Path(sys.argv[1], "runs.json").read_text(encoding="utf-8")), {}
for path in Path(sys.argv[1]).glob("*.py"):
    spec = importlib.util.spec_from_file_location("jot", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    answers[path.stem] = [last(module.main, *run) for run in runs]
print(json.dumps(answers))
