import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jot


class Jot(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        place = patch.dict(os.environ, JOT_FILE=str(Path(folder.name, "list.json")))
        place.start()
        self.addCleanup(place.stop)

    def run_jot(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = jot.main(list(args))
        return code, out.getvalue().rstrip("\n")

    def test_adds_lists_and_counts(self):
        self.assertEqual(self.run_jot("add", "milk"), (0, "added: milk"))
        self.run_jot("add", "bread")
        self.assertEqual(self.run_jot("list"), (0, "1. milk\n2. bread"))
        self.assertEqual(self.run_jot("count"), (0, "2"))

    def test_removes(self):
        self.run_jot("add", "milk")
        self.assertEqual(self.run_jot("remove", "7"), (1, "no entry 7"))
        self.assertEqual(self.run_jot("remove", "1"), (0, "removed: milk"))
        self.assertEqual(self.run_jot("list"), (0, "the list is empty"))

    def test_undoes_a_removal(self):
        self.assertEqual(self.run_jot("undo"), (1, "nothing to undo"))
        for text in ("milk", "bread", "tea"):
            self.run_jot("add", text)
        self.run_jot("remove", "2")
        self.assertEqual(self.run_jot("undo"), (0, "restored: bread"))
        self.assertEqual(self.run_jot("list"), (0, "1. milk\n2. bread\n3. tea"))
