"""Jot, a short list in the terminal. README.md says what each command does."""

import json
import os
import sys

BUILD = "unbuilt"
HELP = "usage: jot add TEXT | remove N | undo | list | count | version"


def path():
    return os.environ.get("JOT_FILE", "list.json")


def check(data):
    """Raise ValueError unless this is a list that jot saved."""
    if set(data) != {"entries", "removed"}:
        raise ValueError("the file holds something else")
    texts, removed = data["entries"], data["removed"]
    if not isinstance(texts, list) or not all(isinstance(text, str) for text in texts):
        raise ValueError("the entries are not a list of texts")
    if removed is None:
        return
    if not (isinstance(removed["text"], str) and type(removed["at"]) is int and 0 <= removed["at"] <= len(texts)):
        raise ValueError("the last removal is not a text and its place")


def load():
    try:
        with open(path(), encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        return {"entries": [], "removed": None}
    if isinstance(data, list):  # Saved by version 1.
        data = {"entries": data, "removed": None}
    try:
        check(data)
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("not a saved list") from error
    return data


def save(data):
    with open(path(), "w", encoding="utf-8") as file:
        json.dump(data, file)


def add(data, text):
    text = " ".join(text.split())
    if not text:
        return "nothing to add", 1
    data["entries"].append(text)
    return f"added: {text}", 0


def remove(data, number):
    if number not in map(str, range(1, len(data["entries"]) + 1)):
        return f"no entry {number}", 1
    at = int(number) - 1
    data["removed"] = {"text": data["entries"].pop(at), "at": at}
    return f"removed: {data['removed']['text']}", 0


def undo(data):
    removed = data["removed"]
    if removed is None:
        return "nothing to undo", 1
    data["entries"].insert(removed["at"], removed["text"])
    data["removed"] = None
    return f"restored: {removed['text']}", 0


def show(data):
    lines = [f"{number}. {text}" for number, text in enumerate(data["entries"], 1)]
    return "\n".join(lines) or "the list is empty", 0


def count(data):
    return str(len(data["entries"])), 0


COMMANDS = {"add": (add, 1), "remove": (remove, 1), "undo": (undo, 0), "list": (show, 0), "count": (count, 0)}


def main(args):
    if args == ["version"]:
        print(BUILD)
        return 0
    command, wanted = COMMANDS.get(args[0] if args else "", (None, 0))
    if not command or len(args) != wanted + 1:
        print(HELP)
        return 2
    try:
        data = load()
    except (ValueError, RecursionError):
        print("can't read the list")
        return 1
    message, code = command(data, *args[1:])
    if command in (add, remove, undo) and code == 0:
        save(data)
    print(message)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
