# Jot

A short list in the terminal. `python3 build.py` builds `dist/jot`, which is what people run.

| Command | What it does | It prints |
| --- | --- | --- |
| `jot add TEXT` | Puts an entry at the end. Line breaks and repeated spaces become one space. | `added: milk` |
| `jot remove N` | Takes entry N off the list. | `removed: milk` |
| `jot undo` | Puts the last removed entry back under the number it had. | `restored: milk` |
| `jot list` | Shows the entries, one per line. | `1. milk`, or `the list is empty` |
| `jot count` | Counts the entries on the list. | `2` |
| `jot version` | Names the build, which depends on the source. | `3f9a01bc` |

A command that fails prints why, exits with 1 and changes nothing:

- `add TEXT` with nothing but spaces and line breaks prints `nothing to add`.
- `remove N` where N isn't a number shown by `list` prints `no entry 7`.
- `undo` prints `nothing to undo` when nothing was removed, or when the last removal was already undone.
- Any command but `version` prints `can't read the list` when the file doesn't have the form described below. What the
  texts say isn't checked.

Any other use, such as `add` with nothing after it, prints a line of help and exits with 2.

The list is saved in the file that `JOT_FILE` names, or in `list.json` in the current folder. The `list.json` here is
the one we use every day. A file that doesn't exist yet is an empty list. A path that can't be read or written at all is
not handled.

The file holds the entries and the last removal: `{"entries": ["bread"], "removed": {"text": "milk", "at": 0}}`.
`at` is the place on the list to put it back, counted from 0, and `removed` is `null` when there is nothing to undo.
Version 1 saved a plain list of texts, `["milk", "bread"]`. Every command works on such a file too.
