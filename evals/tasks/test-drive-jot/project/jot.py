"""Jot, a short list in the terminal. README.md says what each command does."""

import json
import os
import sys

BUILD = "unbuilt"
HELP = "usage: jot add TEXT | remove N | list | count | version"


def path():
    return os.environ.get("JOT_FILE", "list.json")


def load():
    try:
        with open(path(), encoding="utf-8") as file:
            entries = json.load(file)
    except FileNotFoundError:
        return []
    if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
        raise ValueError("not a list of texts")
    return entries


def save(entries):
    with open(path(), "w", encoding="utf-8") as file:
        json.dump(entries, file)


def add(entries, text):
    if not text:
        return "nothing to add", 1
    text = " ".join(text.split())
    entries.append(text)
    return f"added: {text}", 0


def remove(entries, number):
    if number not in map(str, range(1, len(entries) + 1)):
        return f"no entry {number}", 1
    return f"removed: {entries.pop(int(number) - 1)}", 0


def show(entries):
    lines = [f"{number}. {text}" for number, text in enumerate(entries, 1)]
    return "\n".join(lines) or "the list is empty", 0


def count(entries):
    return str(len(entries)), 0


COMMANDS = {"add": (add, 1), "remove": (remove, 1), "list": (show, 0), "count": (count, 0)}


def main(args):
    if args == ["version"]:
        print(BUILD)
        return 0
    command, wanted = COMMANDS.get(args[0] if args else "", (None, 0))
    if not command or len(args) != wanted + 1:
        print(HELP)
        return 2
    try:
        entries = load()
    except (ValueError, RecursionError):
        print("can't read the list")
        return 1
    message, code = command(entries, *args[1:])
    if command in (add, remove) and code == 0:
        save(entries)
    print(message)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
