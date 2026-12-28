"""Check the delivery record and revision helper on temporary repositories it owns."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "skills/deliver/scripts/delivery.py"
sys.path.insert(0, str(SCRIPT.parent))
sys.dont_write_bytecode, before = True, sys.dont_write_bytecode  # Keep caches out of the skill's folder.

import delivery

sys.dont_write_bytecode = before


class GitCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(HOME=str(self.root), XDG_CONFIG_HOME=str(self.root), GIT_CONFIG_NOSYSTEM="1")
        env.update(XDG_STATE_HOME=str(self.root / "state"))
        for who in ("AUTHOR", "COMMITTER"):
            env.update({f"GIT_{who}_NAME": "Test", f"GIT_{who}_EMAIL": "test@example.org"})
        clean = patch.dict(os.environ, env, clear=True)
        clean.start()
        self.addCleanup(clean.stop)
        self.git("init", "-q", "-b", "main")
        # Git's own upkeep runs in the background, where it changes files while a test compares them.
        self.git("config", "maintenance.auto", "false")
        self.base = self.commit("first")

    def git(self, *args, cwd=None):
        done = subprocess.run(["git", *args], cwd=cwd or self.repo, text=True, capture_output=True, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def commit(self, message, cwd=None, **files):
        for name, text in files.items():
            Path(cwd or self.repo, name).write_text(text, encoding="utf-8")
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-q", "--allow-empty", "-m", message, cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def use_reftables(self):
        """Go on in a new repository that keeps its refs in reftables, Git's planned default from 3.0."""
        repo = self.root / "reftable"
        command = ["git", "init", "-q", "-b", "main", "--ref-format=reftable", str(repo)]
        if subprocess.run(command, capture_output=True, check=False).returncode:
            self.skipTest("Git lacks reftables")
        self.repo = repo
        self.git("config", "maintenance.auto", "false")
        self.base = self.commit("first")


class Delivery(GitCase):
    status = 0  # What reconcile should exit with.

    def call(self, *args, status=0, repo=None):
        command = [sys.executable, "-B", str(SCRIPT), "--repo", str(repo or self.repo), *map(str, args)]
        done = subprocess.run(command, cwd=self.root, text=True, capture_output=True, check=False)
        self.assertEqual(done.returncode, status, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def refused(self, words, *args, **options):
        found = self.call(*args, status=1, **options)
        self.assertIn(words, found["refused"])

    def start(self):
        self.record = Path(self.call("start")["record"])
        return self.record

    def plan(self, kind, locator, *extra, **options):
        fixed = ("--purpose", "test", "--creator", "lead", "--disposal", "after merge")
        return self.call("plan", self.record, "--kind", kind, "--locator", locator, *fixed, *extra, **options)

    def worktree(self, name="topic", **options):
        fixed = ("--base", self.base, "--purpose", "the change", "--creator", "lead")
        path = self.root / name
        return self.call("worktree", self.record, "--branch", name, "--path", path, *fixed, **options)

    def live(self, name):
        rows = self.call("reconcile", self.record, status=self.status)["resources"]
        return next(row["live"] for row in rows if row["id"] == name)


class Records(Delivery):
    def test_a_record_is_private_and_outside_every_checkout(self):
        record = self.start()
        self.assertEqual(record.parent, self.root / "state/codepail/deliver")
        self.assertEqual(record.stat().st_mode & 0o077, 0)
        self.refused("inside", "start", "--record", self.repo / "record")
        (self.root / "link").symlink_to(self.repo)
        self.refused("inside", "start", "--record", self.root / "link/record")
        self.refused("already exists", "start", "--record", record)

    def test_a_worktree_is_made_from_an_exact_commit_and_recorded(self):
        self.start()
        self.commit("second")
        made = self.worktree()
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.root / "topic"), self.base)
        self.assertEqual(self.git("status", "--porcelain", "--ignored", cwd=self.root / "topic"), "")
        found = self.call("reconcile", self.record)
        self.assertEqual({row["live"] for row in found["resources"]}, {"unchanged"})
        self.assertEqual(made["branch"], "refs/heads/topic")

    def test_a_worktree_never_takes_over_something_that_exists(self):
        self.start()
        self.git("branch", "taken")
        self.refused("already exists", *self.arguments("taken", "new"))
        (self.root / "folder").mkdir()
        self.refused("already exists", *self.arguments("new", "folder"))
        (self.root / "link").symlink_to(self.root / "nowhere")
        self.refused("already exists", *self.arguments("new", "link"))
        (self.root / "real").mkdir()
        (self.root / "alias").symlink_to(self.root / "real")
        self.refused("reached through a link", *self.arguments("new", "alias/new"))
        self.refused("not a commit", *self.arguments("new", "new", base="missing"))
        self.assertEqual(self.call("show", self.record)["resources"], [], "a refused step leaves nothing pending")

    def arguments(self, branch, path, base=None):
        fixed = ("--base", base or self.base, "--purpose", "x", "--creator", "lead")
        return ("worktree", self.record, "--branch", branch, "--path", self.root / path, *fixed)

    def reserve_unborn(self):
        checkout = self.root / "reserved"
        self.git("worktree", "add", "-q", "--detach", str(checkout), self.base)
        self.git("switch", "-q", "--orphan", "docs", cwd=checkout)
        return checkout

    def test_a_worktree_reserves_its_unborn_branch_without_a_ref(self):
        self.base = self.commit("tracked", tracked="base")
        checkout = self.reserve_unborn()
        (checkout / "mine").write_text("staged")
        self.git("add", "mine", cwd=checkout)
        (checkout / "mine").write_text("edited")
        private = Path(self.git("rev-parse", "--absolute-git-dir", cwd=checkout))

        def snapshot():
            return (
                self.git("show-ref"),
                self.git("--no-optional-locks", "status", "--short", "--branch", cwd=checkout),
                (private / "HEAD").read_bytes(),
                (private / "index").read_bytes(),
                {file.name: file.read_bytes() for file in checkout.iterdir()},
            )

        self.start()
        self.git("config", "core.ignorecase", "true")
        before = snapshot()
        self.refused("already registered", "plan", self.record, *self.branch("docs"))
        self.refused("already registered", *self.arguments("docs", "other"))
        self.refused("already registered", *self.arguments("Docs", "other"))
        self.assertEqual(snapshot(), before)
        self.assertFalse((self.root / "other").exists())
        self.assertEqual(self.call("show", self.record)["resources"], [])

    def test_an_unborn_checkout_can_arrive_after_both_plans(self):
        self.start()
        plan = delivery.plan

        def reserve(args):
            result = plan(args)
            if args.kind == "worktree":
                self.reserve_unborn()
            return result

        with patch.object(delivery, "plan", reserve), patch("builtins.print"):
            result = delivery.main(["--repo", str(self.repo), *map(str, self.arguments("docs", "other"))])
        self.assertEqual(result, 1)
        self.assertEqual(self.git("branch", "--list", "docs"), "")
        self.assertFalse((self.root / "other").exists())
        self.assertEqual([row["state"] for row in self.call("show", self.record)["resources"]], ["never created"] * 2)

    def test_configured_checkout_hooks_require_manual_setup(self):
        self.start()
        self.git("config", "hook.setup.event", "post-checkout")
        self.git("config", "hook.setup.command", 'echo ran > "$HOME/ran"')
        self.refused("configured Git hooks", *self.arguments("topic", "topic"))
        self.assertFalse((self.root / "ran").exists())
        self.assertFalse((self.root / "topic").exists())
        self.assertEqual(self.git("branch", "--list", "topic"), "")
        self.assertEqual(self.call("show", self.record)["resources"], [])

    def test_a_refusal_names_every_hook_and_filter_a_checkout_would_run(self):
        self.start()
        self.git("config", "hook.first.event", "post-checkout")
        self.git("config", "hook.second.event", "post-index-change")
        self.git("config", "filter.x.process", "cat")
        found = self.call(*self.arguments("topic", "topic"), status=1)["refused"]
        for words in (
            "hook.first.event",
            "hook.second.event",
            "filter.x.process",
            "hooksPath=/dev/null -c core.fsmonitor=false",
        ):
            self.assertIn(words, found)

    def test_a_hook_may_be_configured_only_in_the_new_checkout(self):
        self.start()
        config = self.root / "extra"
        self.git("config", "--file", str(config), "hook.setup.event", "post-index-change")
        self.git("config", "--file", str(config), "hook.setup.command", 'echo ran > "$HOME/ran"')
        self.git("config", "includeIf.onbranch:topic.path", str(config))
        self.refused("configured Git hooks", *self.arguments("topic", "topic"))
        self.assertFalse((self.root / "ran").exists())
        self.assertEqual(self.call("show", self.record)["resources"], [])

    def config(self, file, **settings):
        for key, value in settings.items():
            self.git("config", "--file", str(self.root / file), "--add", key.replace("__", "."), value)

    def test_a_conditional_include_is_judged_by_what_it_adds(self):
        self.start()
        # The person's own settings pick an identity by folder, and may name a file this machine lacks.
        own = {"includeIf.gitdir:~/work/.path": "~/identity", "includeIf.gitdir:~/x/.path": "nowhere"}
        self.config(".gitconfig", **own)
        self.config(
            "identity", user__email="work@example.org", filter__lfs__clean="git-lfs clean", include__path="more"
        )
        self.config("more", hook__check__event="pre-push", include__path="identity")
        self.worktree("allowed")
        self.config("more", hook__check__event="post-checkout")
        self.refused("hook.check.event is post-checkout", *self.arguments("nested", "nested"))
        (self.root / "more").unlink()
        self.worktree("missing")
        cases = {
            "a filter of the repository's": ("filter.x.smudge", "cat", "its own Git filters"),
            "a file that makes no sense": (None, "[broken", "git config failed"),
            "a folder": (None, None, "is not a file"),
        }
        for number, (name, (key, value, words)) in enumerate(cases.items()):
            with self.subTest(name):
                file = self.repo / ".git" / f"extra{number}"
                if key:
                    self.git("config", "--file", str(file), key, value)
                elif value:
                    file.write_text(value)
                else:
                    file.mkdir()
                self.git("config", "includeIf.onbranch:new.path", file.name)  # Relative to .git/config.
                (self.repo / "folder").mkdir(exist_ok=True)
                self.refused(words, *self.arguments("new", "new"))
                self.refused(words, *self.arguments("new", "new"), repo=self.repo / "folder")
        for path in ("%(prefix)/etc/x", ":(optional)x", "~nobody-has-this-name/x"):
            with self.subTest(path):
                self.git("config", "includeIf.onbranch:new.path", path)
                self.refused("can't tell which file", *self.arguments("new", "new"))
        self.assertEqual(self.git("branch", "--list", "n*"), "")

    def test_only_a_hook_that_creation_can_run_holds_it(self):
        self.start()
        self.git("config", "hook.check.command", 'echo ran > "$HOME/ran"')
        for event in ("pre-push", "post-merge", ""):
            self.git("config", "--add", "hook.check.event", event)
        self.worktree("quiet")
        for event in ("reference-transaction", "post-worktree"):  # Git may add events.
            self.git("config", "--add", "hook.check.event", event)
            self.refused(event, *self.arguments("new", "new"))
            self.git("config", "--unset", "hook.check.event", event)
        self.git("config", "--add", "hook.check.event", "post-checkout")
        self.git("config", "hook.check.enabled", "true")
        self.refused("post-checkout", *self.arguments("new", "new"))
        self.git("config", "hook.check.enabled", "false")
        self.worktree("off")
        # The switch holds only on this branch, so the hook would run in the new checkout.
        self.git("config", "--unset", "hook.check.enabled")
        self.config("extra", hook__check__enabled="false")
        self.git("config", "includeIf.onbranch:main.path", str(self.root / "extra"))
        self.refused("post-checkout", *self.arguments("new", "new"))
        self.git("config", "hook.check.enabled", "false")
        self.config("other", hook__check__enabled="true")
        self.git("config", "includeIf.onbranch:new.path", str(self.root / "other"))
        self.refused("post-checkout", *self.arguments("new", "new"))
        self.assertFalse((self.root / "ran").exists())

    def test_a_hook_configured_after_the_plans_stops_creation(self):
        self.start()
        plan = delivery.plan

        def late(args):
            result = plan(args)
            if args.kind == "worktree":
                self.git("config", "hook.setup.event", "post-checkout")
                self.git("config", "hook.setup.command", 'echo ran > "$HOME/ran"')
            return result

        with patch.object(delivery, "plan", late), patch("builtins.print"):
            result = delivery.main(["--repo", str(self.repo), *map(str, self.arguments("topic", "topic"))])
        self.assertEqual(result, 1)
        self.assertFalse((self.root / "ran").exists() or (self.root / "topic").exists())
        self.assertEqual(self.git("branch", "--list", "topic"), "")
        self.assertEqual([row["state"] for row in self.call("show", self.record)["resources"]], ["never created"] * 2)

    def test_a_checkout_or_branch_that_changed_during_creation_stays_pending(self):
        self.base = self.commit("second")
        for name, words in (("checkout", "new checkout changed"), ("branch", "new branch changed")):
            with self.subTest(name):
                self.start()
                git = delivery.git

                def change(*args, git=git, name=name, **options):
                    # The checkout has been checked by the time the branch is read again.
                    if args[0] == "for-each-ref" and name == "branch" and (self.root / name).exists():
                        self.git("update-ref", f"refs/heads/{name}", f"{self.base}~")
                    result = git(*args, **options)
                    if args[:2] == ("worktree", "add") and name == "checkout":
                        self.git("switch", "-q", "--detach", "HEAD~", cwd=self.root / name)
                    return result

                with patch.object(delivery, "git", change), patch("builtins.print") as shown:
                    status = delivery.main(["--repo", str(self.repo), *map(str, self.arguments(name, name))])
                self.assertEqual(status, 1)
                self.assertIn(words, shown.call_args[0][0])
                rows = self.call("show", self.record)["resources"]
                self.assertEqual({row["state"] for row in rows}, {"pending creation"})

    def old_git(self):
        """Put a Git first on PATH that lacks `worktree list -z`, as before 2.36."""
        folder = self.root / "bin"
        folder.mkdir()
        real = shutil.which("git")
        (folder / "git").write_text(
            '#!/bin/sh\ncase " $* " in *" worktree list "*" -z "*) echo "error: unknown switch" >&2; exit 129;; esac\n'
            f'exec "{real}" "$@"\n'
        )
        (folder / "git").chmod(0o755)
        os.environ["PATH"] = f"{folder}{os.pathsep}{os.environ['PATH']}"

    def test_git_without_a_null_separated_worktree_list(self):
        self.old_git()
        self.start()
        ids = self.worktree()["ids"]
        self.assertEqual((self.live(ids["branch"]), self.live(ids["worktree"])), ("unchanged", "unchanged"))
        self.git("worktree", "move", str(self.root / "topic"), str(self.root / "a folder"))
        self.status = 3
        self.assertEqual(self.live(ids["worktree"]), "moved")
        for name in ("odd\nbranch refs/heads/main", "odd\n\nworktree /elsewhere"):
            with self.subTest(name):
                path = self.root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                self.git("worktree", "add", "-q", "--detach", str(path), self.base)
                self.refused("can't be read safely", "reconcile", self.record)
                self.refused("can't be read safely", *self.arguments("new", "new"))
                self.git("worktree", "remove", str(path))

    def test_hooks_do_not_run(self):
        self.start()
        hook = self.repo / ".git/hooks/post-checkout"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch {self.root}/ran\n")
        hook.chmod(0o755)
        self.git("config", "hook.linter.event", "pre-commit")
        self.git("config", "hook.linter.command", 'echo ran > "$HOME/ran"')
        self.worktree()
        self.assertFalse((self.root / "ran").exists())

    def test_an_empty_repository_has_nothing_to_start_from(self):
        empty = self.root / "empty"
        self.git("init", "-q", str(empty))
        record = self.call("start", repo=empty)["record"]
        self.record = record
        self.refused("no commit to start from", *self.arguments("a", "b", base="HEAD"), repo=empty)

    def test_a_record_belongs_to_one_repository(self):
        self.start()
        other = self.root / "other"
        self.git("clone", "-q", str(self.repo), str(other))
        self.refused("not the repository", "reconcile", self.record, repo=other)

    def test_an_interrupted_creation_is_recovered_only_with_proof(self):
        self.start()
        with patch.object(delivery, "confirm", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            delivery.main(["--repo", str(self.repo), *map(str, self.arguments("topic", "topic"))])
        self.status = 3
        rows = {row["kind"]: row for row in self.call("reconcile", self.record, status=3)["resources"]}
        self.assertEqual({kind: row["live"] for kind, row in rows.items()}, {"branch": "ours", "worktree": "ours"})
        self.call("confirm", self.record, rows["worktree"]["id"])
        # Someone else's branch with a planned name proves nothing.
        planned = self.plan("branch", "refs/heads/later")["id"]
        self.assertEqual(self.live(planned), "absent")
        self.git("branch", "later")
        self.assertEqual(self.live(planned), "unproven")
        self.refused("isn't proof", "confirm", self.record, planned)

    def test_switching_a_checkout_cannot_transfer_branch_ownership(self):
        self.start()
        owned = self.worktree()
        planned = self.plan("branch", "refs/heads/later")["id"]
        self.git("branch", "later")
        self.status = 3
        self.assertEqual(self.live(planned), "unproven")
        self.git("switch", "-q", "later", cwd=owned["path"])
        self.assertEqual(self.live(planned), "unproven")
        self.refused("isn't proof", "confirm", self.record, planned)

    def test_the_original_checkout_cannot_vouch_for_a_recreated_branch(self):
        self.start()
        with patch.object(delivery, "confirm", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            delivery.main(["--repo", str(self.repo), *map(str, self.arguments("topic", "topic"))])
        rows = {row["kind"]: row for row in self.call("show", self.record)["resources"]}
        branch, checkout = rows["branch"], rows["worktree"]
        self.assertEqual(branch["allocation"]["worktree"], checkout["id"])
        self.assertEqual(branch["allocation"]["ref"], branch["locator"])
        self.assertTrue(branch["allocation"]["creation"])
        self.status = 3
        self.assertEqual(self.live(branch["id"]), "ours")
        self.git("switch", "-q", "--detach", cwd=checkout["locator"])
        self.git("branch", "-D", "topic")
        self.git("switch", "-q", "-c", "topic", cwd=checkout["locator"])
        self.assertEqual(self.live(branch["id"]), "unproven")

    def test_an_interrupted_write_changes_nothing(self):
        self.start()
        self.worktree()
        (self.record / "events/.partial-x").write_text('{"resource": "r-')
        self.assertEqual(self.call("reconcile", self.record)["unreadable_entries"], [])
        (self.record / "events/00000000000000000001-bad.json").write_text("{")
        self.assertEqual(len(self.call("reconcile", self.record, status=3)["unreadable_entries"]), 1)

    def test_parallel_writers_lose_nothing(self):
        self.start()
        name = self.worktree()["ids"]["worktree"]
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda n: self.call("use", self.record, name, f"helper-{n}"), range(16)))
        found = next(r for r in self.call("show", self.record)["resources"] if r["id"] == name)
        self.assertEqual(sorted(found["consumers"]), sorted(f"helper-{n}" for n in range(16)))

    def test_two_writers_cannot_track_one_new_thing(self):
        self.start()

        def make(_):
            command = [sys.executable, "-B", str(SCRIPT), "--repo", str(self.repo), *map(str, self.arguments("t", "t"))]
            return subprocess.run(command, capture_output=True, check=False).returncode

        with ThreadPoolExecutor(6) as pool:
            self.assertEqual(sorted(pool.map(make, range(6))), [0, 1, 1, 1, 1, 1])
        rows = self.call("show", self.record)["resources"]
        live = [row["locator"] for row in rows if row["state"] != "never created"]
        self.assertEqual(sorted(live), sorted({"refs/heads/t", str(self.root / "t")}))

    def test_a_plan_made_while_another_is_checked_cannot_double_up(self):
        self.start()
        check, once = delivery.check_absent, []

        def slow(*args):
            check(*args)
            if not once:
                once.append(self.plan("path", self.root / "scratch"))

        given = ("plan", self.record, *self.scratch())
        with patch.object(delivery, "check_absent", slow), patch("builtins.print"):
            self.assertEqual(delivery.main(["--repo", str(self.repo), *map(str, given)]), 1)
        self.assertEqual(len(self.call("show", self.record)["resources"]), 1)

    def test_a_damaged_plan_is_named(self):
        self.start()
        self.plan("path", self.root / "scratch")
        next((self.record / "events").iterdir()).write_text("{")
        self.refused("can't be read", "plan", self.record, *self.scratch())

    def test_a_name_can_be_planned_again_once_its_first_entry_ended(self):
        self.start()
        for _ in range(3):
            name = self.plan("path", self.root / "scratch")["id"]
            self.refused("already tracks", "plan", self.record, *self.scratch())
            self.call("settle", self.record, name, "never created", "--evidence", "x")

    def scratch(self):
        fixed = ("--purpose", "x", "--creator", "lead", "--disposal", "never")
        return ("--kind", "path", "--locator", self.root / "scratch", *fixed)

    def test_a_folder_used_since_needs_evidence_before_removal(self):
        self.start()
        name = self.plan("path", self.root / "scratch")["id"]
        (self.root / "scratch").mkdir()
        self.call("confirm", self.record, name, "--evidence", "mkdir returned 0")
        self.assertEqual(self.live(name), "unchanged")
        (self.root / "scratch/file").write_text("x")
        if self.live(name) == "used":  # A file system that shows birth times can tell by itself.
            self.refused("Show that nobody", "removing", self.record, name, "--operation", "rm")
        self.call("removing", self.record, name, "--operation", "rm", "--evidence", "exclusive access since then")

    def test_something_inside_that_is_still_needed_holds_the_removal(self):
        self.start()
        name = self.worktree()["ids"]["worktree"]
        self.plan("path", self.root / "topic/cache", "--origin", "shared")
        self.refused("inside", "removing", self.record, name, "--operation", "git worktree remove")

    def test_a_use_that_starts_during_a_removal_wins(self):
        self.start()
        name = self.worktree()["ids"]["worktree"]
        real = delivery.assess

        def assess(item, record, cwd):
            record.add(name, "used", consumer="late")
            return real(item, record, cwd)

        given = ("removing", self.record, name, "--operation", "git worktree remove")
        with patch.object(delivery, "assess", assess), patch("builtins.print"):
            self.assertEqual(delivery.main(["--repo", str(self.repo), *map(str, given)]), 1)
        found = {r["id"]: r for r in self.call("show", self.record)["resources"]}[name]
        self.assertEqual((found["state"], found["consumers"]), ("created", ["late"]))

    def test_a_folder_that_cannot_be_seen_is_not_removed(self):
        self.start()
        name = self.worktree()["ids"]["worktree"]
        given = ("settle", self.record, name, "removed", "--evidence", "x")
        with patch.object(delivery, "live", return_value="can't look at it"), patch("builtins.print"):
            self.assertEqual(delivery.main(["--repo", str(self.repo), *map(str, given)]), 1)

    def test_entries_without_hard_links_and_with_a_clock_that_went_back(self):
        self.start()
        events = Path(self.record) / "events"
        with patch.object(delivery.os, "link", side_effect=OSError("no hard links")):
            delivery.write_new(events, "x", b"one")
            with self.assertRaises(FileExistsError):
                delivery.write_new(events, "x", b"two")
            real, calls = os.fsync, []

            def fsync(handle):
                calls.append(1)
                if len(calls) == 2:
                    raise OSError("disk full")
                real(handle)

            with patch.object(delivery.os, "fsync", fsync), self.assertRaises(OSError):
                delivery.write_new(events, "y", b"half")
        self.assertEqual((events / "x").read_bytes(), b"one")
        self.assertFalse((events / "y").exists())
        record = delivery.Record(self.record)
        for now, change in ((2000, "first"), (1000, "second")):
            with patch.object(delivery.time, "time_ns", return_value=now):
                record.add("r-1", change)
        self.assertEqual([event["change"] for event in record.events()[0]], ["first", "second"])

    def test_nothing_inside_can_be_used_while_its_place_goes(self):
        self.start()
        name = self.worktree()["ids"]["worktree"]
        inside = self.plan("path", self.root / "topic/cache")["id"]
        self.call("removing", self.record, name, "--operation", "git worktree remove")
        self.refused("nothing may start using", "use", self.record, inside, "agentB")
        new = ("plan", self.record, "--kind", "path", "--purpose", "p", "--creator", "c", "--disposal", "d")
        for place in ("topic", "topic/other"):
            found = (*new, "--locator", self.root / place, "--origin", "shared")
            self.refused("nothing may start using", *found)

    def test_long_text_is_redacted_quickly(self):
        start = time.monotonic()
        for text in ("A" * 40000, "password" * 5000, "-" * 40000):
            delivery.redact(text)
        self.assertLess(time.monotonic() - start, 5)

    def test_a_branch_without_a_reflog(self):
        self.git("config", "core.logAllRefUpdates", "false")
        self.start()
        ids = self.worktree()["ids"]
        self.git("worktree", "remove", str(self.root / "topic"))
        self.status = 3
        self.assertEqual(self.live(ids["branch"]), "used", "nothing shows that it is the same branch")
        given = ("removing", self.record, ids["branch"], "--operation", "git branch -d")
        self.refused("Say how you know", *given)
        self.call(*given, "--evidence", "nobody else worked here")

    def test_upkeep_of_the_reflog_keeps_a_branch_recognized(self):
        self.start()
        ids = self.worktree()["ids"]

        def upkeep(verdict):
            for command in (("gc", "-q"), ("reflog", "expire", "--all")):
                self.git(*command)
                self.assertEqual(self.live(ids["branch"]), verdict)

        upkeep("unchanged")
        self.commit("change", cwd=self.root / "topic", new="x")
        upkeep("advanced")
        self.call("confirm", self.record, ids["branch"], "--evidence", "my commit")
        upkeep("unchanged")
        self.git("commit", "-q", "--amend", "-m", "other", cwd=self.root / "topic")
        upkeep("rewritten")
        self.call("confirm", self.record, ids["branch"], "--evidence", "my amended commit")
        self.assertEqual(self.live(ids["branch"]), "unchanged")

    def test_a_reflog_without_its_first_entry_needs_evidence(self):
        self.start()
        ids = self.worktree()["ids"]
        self.commit("change", cwd=self.root / "topic", new="x")
        self.call("confirm", self.record, ids["branch"], "--evidence", "my commit")
        self.git("commit", "-q", "--amend", "-m", "other", cwd=self.root / "topic")
        self.git("reflog", "expire", "--expire=now", "--all")
        confirm = ("confirm", self.record, ids["branch"])
        for step in ("an empty log", "a log that starts later"):
            with self.subTest(step):
                self.status = 3
                self.assertEqual(self.live(ids["branch"]), "unproven")
                self.refused("unproven", "removing", self.record, ids["branch"], "--operation", "git branch -d")
                self.refused("isn't proof", *confirm)
                self.call(*confirm, "--evidence", "nobody else worked here")
                self.status = 0
                self.assertIn(self.live(ids["branch"]), ("used", "unchanged"))
                self.git("commit", "-q", "--amend", "-m", step, cwd=self.root / "topic")

    def test_a_record_from_an_earlier_helper_still_matches(self):
        # A mark holds the first line and nothing else, as in the records that exist.
        self.start()
        name = self.worktree()["ids"]["branch"]
        line = (self.repo / ".git/logs/refs/heads/topic").read_bytes().splitlines(keepends=True)[0]
        for path in (self.record / "events").iterdir():
            event = json.loads(path.read_text())
            if event["resource"] == name and event["change"] == "created":
                event["identity"]["born"] = hashlib.sha256(line).hexdigest()[:16]
                path.write_text(json.dumps(event))
        self.assertEqual(self.live(name), "unchanged")

    def test_own_work_without_a_reflog_can_be_confirmed(self):
        def bare():
            self.git("clone", "-q", "--bare", str(self.repo), str(self.root / "bare.git"))
            self.repo = self.root / "bare.git"
            self.git("config", "core.logAllRefUpdates", "false")

        for prepare in (bare, self.use_reftables):
            with self.subTest(prepare.__name__):
                self.status = 0
                prepare()
                self.start()
                name = self.worktree(prepare.__name__)["ids"]["branch"]
                for step in ((), ("--amend",)):
                    self.git(
                        "commit", "-q", "--allow-empty", *step, "-m", f"own {step}", cwd=self.root / prepare.__name__
                    )
                    self.status = 3
                    self.assertEqual(self.live(name), "unproven")
                    self.refused("isn't proof", "confirm", self.record, name)
                    self.call("confirm", self.record, name, "--evidence", "my own commit")
                    self.status = 0
                    self.assertEqual(self.live(name), "used")

    def test_reftable_storage_never_passes_another_branch_off_as_ours(self):
        # The checkout survives a delete and recreation with the same name, base and reflog message.
        self.use_reftables()
        self.start()
        ids = self.worktree()["ids"]
        self.assertEqual(self.live(ids["branch"]), "used")
        self.git("switch", "-q", "--detach", cwd=self.root / "topic")
        self.git("branch", "-D", "topic")
        self.git("branch", "topic", self.base)
        self.git("switch", "-q", "topic", cwd=self.root / "topic")
        self.assertEqual(self.live(ids["branch"]), "used")
        self.refused("Say how you know", "removing", self.record, ids["branch"], "--operation", "delete")
        self.git("worktree", "remove", str(self.root / "topic"))
        self.git("branch", "-D", "topic")
        self.git("branch", "topic")
        self.status = 3
        self.assertEqual(self.live(ids["branch"]), "used", "the same commit, in a branch made by someone else")
        given = ("removing", self.record, ids["branch"], "--operation", "git branch -d")
        self.refused("Say how you know", *given)
        self.commit("later")
        self.git("branch", "-f", "topic")
        self.assertEqual(self.live(ids["branch"]), "unproven")
        self.refused("unproven", *given)

    def test_a_recreated_branch_is_not_ours_but_a_rebased_one_is(self):
        self.start()
        ids = self.worktree()["ids"]
        self.git("commit", "-q", "--amend", "--allow-empty", "-m", "other", cwd=self.root / "topic")
        self.assertEqual(self.live(ids["branch"]), "rewritten")
        self.git("worktree", "remove", "--force", str(self.root / "topic"))
        self.status = 3
        self.assertEqual(self.live(ids["branch"]), "rewritten", "its reflog shows that it is the same branch")
        self.git("branch", "-D", "topic")
        os.environ["GIT_COMMITTER_DATE"] = "2030-01-01T00:00:00Z"  # Later than the run's own branch.
        self.git("branch", "topic")
        self.assertEqual(self.live(ids["branch"]), "unproven", "the same commit, in a branch made by someone else")
        self.commit("later", cwd=None)
        self.git("branch", "-f", "topic")
        self.assertEqual(self.live(ids["branch"]), "unproven", "every later branch contains the recorded base")
        self.refused("unproven", "removing", self.record, ids["branch"], "--operation", "git branch -d")
        self.git("branch", "-f", "topic", self.git("commit-tree", "-m", "orphan", "main^{tree}"))
        self.assertEqual(self.live(ids["branch"]), "replaced")
        self.git("branch", "-D", "topic")
        self.git("branch", "topic/more")
        self.assertEqual(self.live(ids["branch"]), "absent")

    def test_one_damaged_entry_does_not_hide_the_others(self):
        self.start()
        ids = self.worktree()["ids"]
        for path in (self.record / "events").iterdir():
            if ids["branch"] in path.read_text() and '"planned"' in path.read_text():
                path.write_text('{"resource"')
        self.status = 3
        self.assertEqual((self.live(ids["branch"]), self.live(ids["worktree"])), ("unknown", "unchanged"))
        self.refused("can't be read", "removing", self.record, ids["branch"], "--operation", "x")

    def test_the_repository_cannot_run_a_program_at_checkout(self):
        self.start()
        self.git("config", "filter.x.smudge", f"touch {self.root}/ran; cat")
        self.refused("sets its own Git filters", *self.arguments("topic", "topic"))
        self.assertFalse((self.root / "ran").exists())

    def test_repeating_a_step_is_harmless(self):
        self.start()
        ids = self.worktree()["ids"]
        for _ in range(3):
            self.assertTrue(self.call("confirm", self.record, ids["worktree"])["repeated"])
            self.call("use", self.record, ids["worktree"], "review")
        self.call("release", self.record, ids["worktree"], "review")
        self.call("release", self.record, ids["worktree"], "review")
        found = {r["id"]: r for r in self.call("show", self.record)["resources"]}
        self.assertEqual(found[ids["worktree"]]["consumers"], [])
        self.assertEqual(found[ids["worktree"]]["state"], "created")

    def test_replaced_and_advanced_resources_are_told_apart(self):
        self.start()
        ids = self.worktree()["ids"]
        self.commit("more", cwd=self.root / "topic", new="x")
        self.assertEqual((self.live(ids["branch"]), self.live(ids["worktree"])), ("advanced", "advanced"))
        self.status = 3
        self.git("worktree", "remove", str(self.root / "topic"))
        self.assertEqual(self.live(ids["worktree"]), "absent")
        self.git("worktree", "add", "-q", str(self.root / "topic"), "topic")
        self.assertEqual(self.live(ids["worktree"]), "replaced")
        self.refused("replaced", "removing", self.record, ids["worktree"], "--operation", "git worktree remove")

    def test_removal_waits_for_every_consumer_and_survives_an_interruption(self):
        self.start()
        name = self.worktree()["ids"]["worktree"]
        operation = ("--operation", "git worktree remove topic")
        for who in ("review", "integration"):
            self.call("use", self.record, name, who)
        self.call("release", self.record, name, "review")
        self.refused("still used by integration", "removing", self.record, name, *operation)
        self.call("release", self.record, name, "integration")
        self.call("removing", self.record, name, *operation)
        self.status = 3
        self.assertEqual(self.live(name), "unchanged")
        self.refused("is pending removal", "removing", self.record, name, *operation)
        self.refused("is still there", "settle", self.record, name, "removed", "--evidence", "x")
        self.git("worktree", "remove", str(self.root / "topic"))
        self.assertEqual(self.live(name), "absent")
        self.refused("nothing may start using", "use", self.record, name, "late")
        self.call("settle", self.record, name, "removed", "--evidence", "path and registration are gone")
        self.refused("nothing may start using", "use", self.record, name, "late")
        # The name comes back, but not as ours.
        (self.root / "topic").mkdir()
        self.status = 0
        self.assertEqual(self.live(name), "present")

    def manual(self, path):
        name = self.plan("worktree", path)["id"]
        self.git("worktree", "add", "-q", "-b", path.name, str(path))
        self.call("confirm", self.record, name, "--evidence", "created manually")
        return name

    def forget_token(self, name, path):
        """Leave a checkout made by hand as an earlier helper recorded it, without a token."""
        folder = self.git("rev-parse", "--absolute-git-dir", cwd=path)
        Path(folder, delivery.TOKEN_FILE).unlink()
        entries = [(file, json.loads(file.read_text())) for file in self.record.rglob("*.json")]
        file, entry = next(
            (f, e) for f, e in entries if "change" in e and e["resource"] == name and e["change"] == "created"
        )
        entry["identity"]["token"] = None
        file.write_text(json.dumps(entry))

    def test_a_checkout_made_by_hand_is_told_from_a_later_one_in_its_place(self):
        self.start()
        path = self.root / "manual"
        name = self.manual(path)
        self.assertEqual(self.live(name), "unchanged")
        self.assertTrue(self.call("confirm", self.record, name, "--evidence", "again")["repeated"])
        inode = os.lstat(path).st_ino
        self.git("worktree", "remove", str(path))
        self.git("worktree", "add", "-q", str(path), "manual")
        now = delivery.live("worktree", str(path), str(self.repo))
        item = delivery.Record(str(self.record)).resource(name)
        # The file system may or may not hand the same number to the next folder.
        self.assertEqual(delivery.compare(item, {**now, "inode": inode}, str(self.repo)), "replaced")
        self.status = 3
        self.assertEqual(self.live(name), "replaced")
        self.refused("another identity", "confirm", self.record, name, "--evidence", "x")

    def test_a_checkout_recorded_without_a_token_needs_evidence(self):
        self.start()
        path = self.root / "manual"
        name = self.manual(path)
        self.forget_token(name, path)
        self.assertEqual(self.live(name), "used")
        self.refused("Show that nobody", "removing", self.record, name, "--operation", "git worktree remove")
        self.call("confirm", self.record, name, "--evidence", "still the one created manually")
        self.assertEqual(self.live(name), "unchanged")

    def test_two_marked_checkouts_in_one_place_conflict(self):
        self.start()
        path = self.root / "manual"
        name = self.manual(path)
        record = delivery.Record(str(self.record))
        identity = record.resource(name)["identity"]
        record.add(name, "created", identity={**identity, "inode": identity["inode"] + 1}, marked=True)
        self.assertIn("two different identities", record.resource(name)["conflict"])

    def test_only_a_checkout_of_its_own_is_marked(self):
        self.start()
        ours = self.worktree()["path"]
        first = self.record
        self.start()
        name = self.plan("worktree", self.root / "later")["id"]
        self.git("worktree", "move", ours, str(self.root / "later"))
        self.refused("another run's token", "confirm", self.record, name, "--evidence", "x")
        self.record = first
        # Without its .git, Git answers for the checkout around it.
        outer, inner = self.root / "outer", self.root / "outer/inner"
        self.git("worktree", "add", "-q", "-b", "outer", str(outer))
        name = self.manual(inner)
        self.forget_token(name, inner)
        (inner / ".git").unlink()
        self.call("confirm", self.record, name, "--evidence", "created manually")
        folder = self.git("rev-parse", "--absolute-git-dir", cwd=outer)
        self.assertFalse(Path(folder, delivery.TOKEN_FILE).exists())

    def test_a_link_copy_or_damaged_checkout_never_marks_another(self):
        self.start()
        other = self.root / "other"
        self.git("worktree", "add", "-q", "-b", "other", str(other))
        (self.root / "link").symlink_to("other")
        self.git("worktree", "add", "-q", "-b", "damaged", str(other / "damaged"))
        self.git("worktree", "add", "-q", "-b", "dangling", str(other / "dangling"))
        planned = {}
        for path in (self.root / "copy", other / "folder"):  # Planned before they exist.
            planned[path] = self.plan("worktree", path)["id"]
        shutil.copytree(other, self.root / "copy", symlinks=True)
        (other / "folder/.git").mkdir(parents=True)
        for name, damage in (("damaged", Path.mkdir), ("dangling", lambda file: file.symlink_to("nowhere"))):
            (other / name / ".git").unlink()
            damage(other / name / ".git")
        for name in planned.values():
            self.call("confirm", self.record, name, "--evidence", "x")
        for name in planned.values():
            self.assertEqual(self.live(name), "used")
        for path in (*planned, self.root / "link", other / "damaged", other / "dangling", self.repo):
            with self.subTest(path.name):
                self.assertIsNone(delivery.mark_checkout(str(path), "ours", delivery.repository(self.repo)))
        self.assertEqual(list((self.repo / ".git").rglob(delivery.TOKEN_FILE)), [])

    def test_a_checkout_behind_a_link_or_of_another_repository_is_not_marked(self):
        self.start()
        (self.root / "parent").mkdir()
        linked = self.plan("worktree", self.root / "parent/x")["id"]
        self.git("worktree", "add", "-q", "-b", "x", str(self.root / "real/x"))
        (self.root / "parent").rmdir()
        (self.root / "parent").symlink_to("real")
        foreign = self.plan("worktree", self.root / "foreign")["id"]
        self.git("clone", "-q", str(self.repo), str(self.root / "clone"))
        self.git("worktree", "add", "-q", "-b", "y", str(self.root / "foreign"), cwd=self.root / "clone")
        for name in (linked, foreign):
            self.call("confirm", self.record, name, "--evidence", "x")
        for name in (linked, foreign):
            self.assertEqual(self.live(name), "used")
            self.refused("Show that nobody", "removing", self.record, name, "--operation", "git worktree remove")
        for repo in (self.repo, self.root / "clone"):
            self.assertEqual(list((repo / ".git").rglob(delivery.TOKEN_FILE)), [])

    def test_a_confirmation_cut_off_after_its_token_can_be_repeated(self):
        self.start()
        path = self.root / "manual"
        name = self.manual(path)
        folder = Path(self.git("rev-parse", "--absolute-git-dir", cwd=path))
        self.forget_token(name, path)
        token = f"{delivery.Record(str(self.record)).about['run']} {name}"
        (folder / delivery.TOKEN_FILE).write_text(token + "\n")
        self.assertEqual(self.live(name), "used")
        self.call("confirm", self.record, name, "--evidence", "still the one created manually")
        self.assertEqual(self.live(name), "unchanged")
        (folder / delivery.TOKEN_FILE).write_bytes(b"\xff\n")
        self.status = 3
        self.assertEqual(self.live(name), "replaced")

    def test_a_moved_checkout_without_its_git_file_is_not_called_absent(self):
        self.start()
        made = self.worktree()
        self.git("worktree", "add", "-q", "-b", "outer", str(self.root / "outer"))
        self.git("worktree", "move", made["path"], str(self.root / "outer/moved"))
        (self.root / "outer/moved/.git").unlink()
        self.status = 3
        self.assertEqual(self.live(made["ids"]["worktree"]), "unknown")

    def test_a_manual_checkout_can_move_without_a_token(self):
        self.start()
        path = self.root / "manual"
        name = self.manual(path)
        self.forget_token(name, path)
        self.call("removing", self.record, name, "--operation", "git worktree remove", "--evidence", "still ours")
        self.git("worktree", "move", str(path), str(self.root / "moved"))
        self.status = 3
        self.assertEqual(self.live(name), "moved")
        self.refused("still registered", "settle", self.record, name, "removed", "--evidence", "old path absent")

    def test_a_reused_folder_number_does_not_find_a_checkout_with_a_token(self):
        self.start()
        name = self.worktree()["ids"]["worktree"]
        self.git("worktree", "move", str(self.root / "topic"), str(self.root / "other"))
        folder = self.git("rev-parse", "--absolute-git-dir", cwd=self.root / "other")
        Path(folder, delivery.TOKEN_FILE).unlink()  # Now only the folder's number matches.
        self.status = 3
        self.assertEqual(self.live(name), "absent")

    def test_a_registration_that_cannot_be_read_does_not_stop_the_others(self):
        self.start()
        ids = self.worktree()["ids"]
        gone = self.worktree("gone")["ids"]["worktree"]
        for name in ("place", "plain"):
            (self.root / name).mkdir()
            self.git("worktree", "add", "-q", "--detach", str(self.root / name / "other"), self.base)
        self.git("worktree", "remove", str(self.root / "gone"))
        self.status = 3
        self.assertEqual(self.live(gone), "absent")
        settle = ("settle", self.record, gone, "removed", "--evidence", "git worktree remove")
        shutil.rmtree(self.root / "place")
        (self.root / "place").symlink_to("place")  # A link to itself gives an error even to root.
        (self.root / "plain/other/.git").unlink()
        for path in ("place", "plain"):
            with self.subTest(path):
                rows = {row["id"]: row for row in self.call("reconcile", self.record, status=3)["resources"]}
                self.assertEqual((rows[gone]["live"], rows[ids["worktree"]]["live"]), ("unknown", "unchanged"))
                self.assertIn(str(self.root / path / "other"), rows[gone]["note"])
                self.refused("can't be read", *settle)
                (self.root / "place").unlink(missing_ok=True)
        shutil.rmtree(self.root / "plain/other")
        self.call(*settle)

    def test_automatic_confirmation_cannot_adopt_a_replacement(self):
        self.start()
        confirm = delivery.confirm

        def replace(args, **kwargs):
            self.git("switch", "-q", "--detach", cwd=self.root / "topic")
            self.git("branch", "-D", "topic")
            self.git("switch", "-q", "-c", "topic", "main", cwd=self.root / "topic")
            return confirm(args, **kwargs)

        self.commit("new tip")
        with patch.object(delivery, "confirm", replace), patch("builtins.print"):
            status = delivery.main(["--repo", str(self.repo), *map(str, self.arguments("topic", "topic"))])
        self.assertEqual(status, 1)
        items = self.call("show", self.record)["resources"]
        self.assertEqual({r["state"] for r in items}, {"pending creation"})

    def test_automatic_confirmation_requires_the_checkout_token(self):
        self.start()
        confirm = delivery.confirm

        def lose_token(args, **kwargs):
            if kwargs["expected"].get("token"):
                folder = self.git("rev-parse", "--absolute-git-dir", cwd=self.root / "topic")
                Path(folder, delivery.TOKEN_FILE).unlink()
            return confirm(args, **kwargs)

        with patch.object(delivery, "confirm", lose_token), patch("builtins.print"):
            status = delivery.main(["--repo", str(self.repo), *map(str, self.arguments("topic", "topic"))])
        self.assertEqual(status, 1)
        items = self.call("show", self.record)["resources"]
        checkout = next(r for r in items if r["kind"] == "worktree")
        self.assertEqual(checkout["state"], "pending creation")

    def test_allocation_handles_unicode_separators_in_branch_names(self):
        self.start()
        name = "fix\u3000x\u2028y"
        made = self.worktree(name)
        self.assertEqual(self.live(made["ids"]["branch"]), "unchanged")

    def test_a_moved_checkout_keeps_its_removal_pending(self):
        self.start()
        made = self.worktree()
        name = made["ids"]["worktree"]
        self.call("removing", self.record, name, "--operation", "git worktree remove topic")
        probe = subprocess.run(
            ["git", "worktree", "list", "--porcelain", "-z"], cwd=self.repo, capture_output=True, check=False
        )
        # Before 2.36 Git can't list a path with a line break safely, and the helper refuses it.
        moved = self.root / ("moved checkout" if probe.returncode else "moved\ncheckout")
        self.git("worktree", "move", made["path"], str(moved))
        rows = self.call("reconcile", self.record, status=3)["resources"]
        row = next(r for r in rows if r["id"] == name)
        self.assertEqual((row["state"], row["live"]), ("pending removal", "moved"))
        self.assertIn(str(moved), row["note"])
        self.refused("still registered", "settle", self.record, name, "removed", "--evidence", "old path absent")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=moved), self.base)

    def test_adopted_and_uncertain_resources_are_never_removed(self):
        self.start()
        self.git("branch", "theirs")
        self.refused("already exists", "plan", self.record, *self.branch("theirs"))
        for origin in ("adopted", "shared", "uncertain"):
            name = self.call("plan", self.record, *self.branch("theirs"), "--origin", origin)["id"]
            self.refused(f"is {origin}", "removing", self.record, name, "--operation", "git branch -d theirs")

    def branch(self, name):
        fixed = ("--purpose", "x", "--creator", "lead", "--disposal", "never")
        return ("--kind", "branch", "--locator", f"refs/heads/{name}", *fixed)

    def test_a_service_needs_its_instance_and_stays_unknown(self):
        self.start()
        name = self.plan("service", "postgres://localhost/eval-123")["id"]
        self.refused("instance ID", "confirm", self.record, name, "--evidence", "x")
        self.refused("non-sensitive", "confirm", self.record, name, "--identity", "password=abc", "--evidence", "x")
        self.call("confirm", self.record, name, "--identity", "eval-123", "--evidence", "create output")
        self.status = 3
        self.assertEqual(self.live(name), "unknown")
        self.call("removing", self.record, name, "--operation", "stop")

    def test_a_service_retry_must_match_the_original_instance(self):
        self.start()
        name = self.plan("service", "database")["id"]
        confirm = ("confirm", self.record, name, "--evidence", "receipt", "--identity")
        self.call(*confirm, "db-A")
        self.assertTrue(self.call(*confirm, "db-A")["repeated"])
        self.refused("different identities", *confirm, "db-B")
        row = self.call("show", self.record)["resources"][0]
        self.assertEqual(row["identity"], {"instance": "db-A"})
        self.assertIn("different identities", row["conflict"])
        self.refused("different identities", "removing", self.record, name, "--operation", "stop")
        self.refused("different identities", "settle", self.record, name, "removed", "--evidence", "x")

    def test_late_service_receipts_hold_removal_and_reuse(self):
        self.start()
        for stage in ("pending", "removed"):
            name = self.plan("service", stage)["id"]
            confirm = ("confirm", self.record, name, "--evidence", "receipt", "--identity")
            self.call(*confirm, "db-A")
            self.call("removing", self.record, name, "--operation", "stop")
            settle = ("settle", self.record, name, "removed", "--evidence", "instance gone")
            if stage == "removed":
                self.call(*settle)
            self.refused("different identities", *confirm, "db-B")
            self.refused("different identities", *settle)
            self.assertIn("refused", self.plan("service", stage, status=1))

    def test_a_mistaken_instance_can_be_named_and_stays_in_the_history(self):
        self.start()
        for stage in ("created", "pending removal", "removed"):
            for right, wrong in (("db-A", "db-B"), ("db-B", "db-A")):
                with self.subTest(stage=stage, right=right):
                    name = self.plan("service", f"{stage} {right}")["id"]
                    confirm = ("confirm", self.record, name, "--identity")
                    self.call(*confirm, "db-A", "--evidence", "receipt")
                    self.refused("only settles a conflict", *confirm, "db-B", "--instead-of", "db-A")
                    if stage != "created":
                        self.call("removing", self.record, name, "--operation", "stop")
                    if stage == "removed":
                        self.call("settle", self.record, name, "removed", "--evidence", "gone")
                    self.refused("different identities", *confirm, "db-B", "--evidence", "receipt")
                    self.refused("different identities", *confirm, right, "--evidence", "receipt")
                    self.refused("say how you know", *confirm, right, "--instead-of", wrong)
                    proof = ("--evidence", "the provider lists one instance")
                    self.refused("name every confirmed", *confirm, right, "--instead-of", "db-C", *proof)
                    self.refused("name every confirmed", *confirm, right, "--instead-of", right, *proof)
                    self.refused("name every confirmed", "confirm", self.record, name, "--instead-of", wrong, *proof)
                    fixed = self.call(*confirm, right, "--instead-of", wrong, *proof)
                    # A recorded removal counts only for the instance it removed.
                    self.assertEqual(fixed["state"], stage if right == "db-A" else "created")
                    row = next(r for r in self.call("show", self.record)["resources"] if r["id"] == name)
                    self.assertEqual((row["identity"], row["instances"]), ({"instance": right}, ["db-A", "db-B"]))
                    self.assertEqual((row["history"][-1], "conflict" in row), ("corrected", False))
                    self.refused("different identities", *confirm, wrong, "--evidence", "receipt")

    def test_a_correction_covers_only_what_it_named(self):
        self.start()
        name = self.plan("service", "database")["id"]
        confirm = ("confirm", self.record, name, "--evidence", "receipt", "--identity")
        self.call(*confirm, "db-A")
        self.refused("different identities", *confirm, "db-B")
        add = delivery.Record.add
        for other, words in ((("db-B", "db-A"), "another correction"), (("db-C",), "different identities")):

            def late(record, *args, other=other, **facts):
                """Another writer gets in just before this correction."""
                with patch.object(delivery.Record, "add", add):
                    if len(other) == 1:
                        record.add(name, "created", identity={"instance": other[0]}, evidence="receipt")
                    else:
                        found = {"identity": {"instance": other[0]}, "mistaken": [other[1]]}
                        record.add(name, "corrected", **found, evidence="x")
                add(record, *args, **facts)

            with self.subTest(words), patch.object(delivery.Record, "add", late), patch("builtins.print") as shown:
                given = (*confirm, "db-A", "--instead-of", "db-B")
                self.assertEqual(delivery.main(["--repo", str(self.repo), *map(str, given)]), 1)
                self.assertIn(words, shown.call_args[0][0])
            self.refused("different identities", *confirm, "db-A")  # Now db-B is the recorded one.
        self.assertIn("conflict", self.call("show", self.record)["resources"][0])

    def test_simultaneous_service_receipts_preserve_the_conflict(self):
        self.start()
        name = self.plan("service", "database")["id"]
        gate, save = Barrier(2), delivery.Record.add

        def together(record, *args, **kwargs):
            gate.wait(timeout=10)  # Both callers have read the pending state.
            save(record, *args, **kwargs)

        def confirm(instance):
            given = ("confirm", self.record, name, "--evidence", "receipt", "--identity", instance)
            return delivery.main(["--repo", str(self.repo), *map(str, given)])

        with patch.object(delivery.Record, "add", together), patch("builtins.print"), ThreadPoolExecutor(2) as pool:
            self.assertIn(1, list(pool.map(confirm, ("db-A", "db-B"))))
        events = delivery.Record(self.record).events()[0]
        self.assertEqual({e["identity"]["instance"] for e in events if e["change"] == "created"}, {"db-A", "db-B"})
        row = self.call("reconcile", self.record, status=3)["resources"][0]
        self.assertIn("different identities", row["note"])
        self.refused("different identities", "removing", self.record, name, "--operation", "stop")

    def test_another_release_is_refused(self):
        about = json.loads((self.start() / "about.json").read_text())
        (self.record / "about.json").write_text(json.dumps({**about, "workflow_version": "2"}))
        self.refused("Finish the run with the release that started it", "show", self.record)
        skill = (SCRIPT.parents[1] / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn(f'workflow-version: "{delivery.WORKFLOW_VERSION}"', skill)


class Evidence(Delivery):
    def test_evidence_is_redacted_and_outlives_the_checkout(self):
        self.start()
        self.worktree()
        log = self.root / "topic/test.log"
        secret = "sk-" + "a" * 30
        log.write_text(f"ok\nANTHROPIC_API_KEY={secret}\nhttps://me:{'p' * 9}@example.org/x\n")
        saved = self.call(
            *("evidence", self.record, "--criterion", "works", "--revision", self.base, "--result", "pass"),
            *("--ran", f"run --token={secret}", "--file", log),
        )
        shutil.rmtree(self.root / "topic")
        text = (self.record / "evidence" / saved["file"]).read_text()
        self.assertNotIn(secret, text + json.dumps(saved))
        self.assertNotIn("p" * 9, text)
        self.assertIn("ok\n", text)
        self.assertNotIn("warning", self.call("show", self.record)["evidence"][0])
        (self.record / "evidence" / saved["file"]).write_text("changed")
        self.assertIn("missing or changed", self.call("show", self.record)["evidence"][0]["warning"])

    def test_credential_shapes(self):
        secrets = (
            "AWS_SECRET_ACCESS_KEY=abc/def+1 SECRET_KEY=hunter2 --password hunter2 --api-key 'two words' "
            "Authorization: Basic dXNlcjpw sk_live_abcdefgh12 glpat-abcdefgh12 npm_abcdefghijklmnop1 "
            "AIzaSyabcdefghijklmnopqrstu https://tokenvalue@host/x postgres://user:pw123456@host/d "
            'password: "two words" {"token": "abc"} Bearer abcdefghijklmnop curl -u bob:hunter22 x\n'
            'Cookie: session=abcdefgh1\npassword: correct horse battery\n{"secret": "a\\" abcdefgh"}'
            '`--password hunter22` (--password hunter22) "args": "--token abcd1234" sk-admin-abcdefg1h'
        )
        left = delivery.redact(secrets)
        for word in [
            "abc/def",
            "hunter2",
            "words",
            "dXNlc",
            "abcdefgh",
            "AIza",
            "tokenvalue",
            "pw123456",
            "abc",
            "horse",
            "battery",
        ]:
            self.assertNotIn(word, left)
        kept = "input_tokens: 512, ssh://git@host/x, commit 0123456789abcdef0123456789abcdef01234567, 9 passed"
        self.assertEqual(delivery.redact(kept), kept)
        for kept in (
            "Fix the auth-token refresh bug",
            "pytest tests/test-secret tests/b.py",
            "/work/sk-learn-fixes/a.py",
            "refs/heads/pk-rotation-fix",
            "docker run -u 1000:1000 --user 1000:1000 --user-data-dir=C:/tmp x",
        ):
            self.assertEqual(delivery.redact(kept), kept)
        self.start()
        self.plan("service", "postgres://user:pw123456@host/d")
        found = self.call("revisions", "--base", self.base, "--head", self.base, *self.remote(), status=3)
        self.assertNotIn("pw123456", json.dumps(found) + json.dumps(self.call("show", self.record)))

    def remote(self):
        return ("--remote", "file://user:pw123456@/nowhere", "--remote-ref", "main")

    def test_evidence_needs_an_exact_revision(self):
        self.start()
        fixed = ("--criterion", "x", "--ran", "x", "--result", "gap")
        self.refused("full commit ID", "evidence", self.record, "--revision", "main", *fixed)


class Revisions(Delivery):
    def setUp(self):
        super().setUp()
        self.git("switch", "-q", "-c", "topic")
        self.head = self.commit("change", new="x")
        self.git("switch", "-q", "main")

    def check(self, *extra, status=0, base=None, head=None):
        return self.call("revisions", "--base", base or self.base, "--head", head or self.head, *extra, status=status)

    def test_unchecked_remote_ref_and_legacy_grafts_cannot_match(self):
        self.assertEqual(self.check("--remote-ref", "topic", status=3)["verdict"], "unknown")
        graft = self.repo / ".git/info/grafts"
        graft.parent.mkdir(exist_ok=True)
        graft.write_text(f"{self.head} {self.base}\n")
        result = self.check(status=3)
        self.assertTrue(any("graft" in reason for reason in result["unknown"]))

    def test_matching_revisions(self):
        self.git("worktree", "add", "-q", str(self.root / "wt"), "topic")
        found = self.check("--target", "main", "--branch", "topic", "--worktree", self.root / "wt")
        self.assertEqual((found["verdict"], found["differs"], found["unknown"]), ("matches", [], []))

    def test_tags_cannot_hide_target_or_source_movement(self):
        self.git("tag", "main", self.base)
        self.git("tag", "topic", self.head)
        self.git("tag", "refs/heads/main", self.base)
        self.git("tag", "refs/heads/topic", self.head)
        self.commit("target moved")
        self.git("update-ref", "refs/heads/topic", self.base)
        found = self.check("--target", "main", "--branch", "topic", status=3)
        self.assertEqual(found["verdict"], "unknown")
        self.assertEqual(sum("ambiguous" in reason for reason in found["unknown"]), 2)
        found = self.check("--target", "refs/heads/main", "--branch", "refs/heads/topic", status=1)
        self.assertEqual(len(found["differs"]), 2)
        self.assertEqual(found["facts"]["branch"], self.base)

    def test_only_exact_local_or_tracking_branches_count(self):
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("branch", "origin/main", self.head)
        self.assertIn("ambiguous", self.check("--target", "origin/main", status=3)["unknown"][0])
        self.check("--target", "refs/remotes/origin/main", "--branch", "refs/heads/origin/main")
        name = "fix\u3000x\u2028y"
        self.git("branch", name, self.head)
        self.assertEqual(self.check("--branch", name)["facts"]["branch_ref"], f"refs/heads/{name}")
        self.git("tag", "only-tag", self.head)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        for name in ("only-tag", "refs/tags/only-tag", "topic^0", "origin/HEAD"):
            with self.subTest(name=name):
                self.assertEqual(self.check("--branch", name, status=3)["verdict"], "unknown")

    def test_a_record_of_another_repository_differs(self):
        record = self.start()
        other = self.root / "other"
        self.git("clone", "-q", str(self.repo), str(other))
        self.git("fetch", "-q", "origin", "topic", cwd=other)
        given = ("revisions", "--record", record, "--base", self.base, "--head", self.head)
        self.assertEqual(self.call(*given)["verdict"], "matches")
        self.assertIn("not the repository", self.call(*given, repo=other, status=1)["differs"][0])

    def test_drift_is_named(self):
        self.git("worktree", "add", "-q", str(self.root / "wt"), "topic")
        (self.root / "wt/new").write_text("edited")
        self.assertIn("uncommitted", self.check("--worktree", self.root / "wt", status=1)["differs"][0])
        self.commit("target moved")
        self.assertIn("main advanced", self.check("--target", "main", status=1)["differs"][0])
        self.git("update-ref", "refs/heads/topic", self.git("commit-tree", f"{self.base}^{{tree}}", "-m", "other"))
        self.assertIn("topic was replaced", self.check("--branch", "topic", status=1)["differs"][0])
        unrelated = self.git("rev-parse", "topic")
        self.assertIn("does not contain the base", self.check(head=unrelated, status=1)["differs"][0])

    def test_what_cannot_be_known_is_said(self):
        self.assertIn("does not exist here", self.check("--branch", "gone", status=3)["unknown"][0])
        self.assertIn("not in this repository", self.check(head="0" * 40, status=3)["unknown"][0])
        self.git("clone", "-q", "--depth=1", f"file://{self.repo}", str(self.root / "shallow"))
        tip = self.git("rev-parse", "HEAD", cwd=self.root / "shallow")
        found = self.call("revisions", "--base", tip, "--head", tip, repo=self.root / "shallow", status=3)
        self.assertIn("shallow", found["unknown"][0])
        self.assertIn(
            "full commit ID", self.call("revisions", "--base", "main", "--head", "topic", status=1)["refused"]
        )
        self.git("tag", "-a", "-m", "annotated", "tagged", self.head)
        self.check(head=self.git("rev-parse", "refs/tags/tagged"), status=3)

    def test_an_integration_shows_its_parents(self):
        self.git("switch", "-q", "--detach", "main")
        self.commit("ahead")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "topic")
        merged = self.git("rev-parse", "HEAD")
        found = self.check("--integration", merged, status=3)
        self.assertIn(self.head, found["facts"]["parents"])
        self.assertIn("doesn't have the base and head as parents", found["unknown"][0])

    def test_adopted_branch_needs_integration_when_behind_and_new_proof_when_it_moves(self):
        source = "refs/remotes/origin/dependabot/lib"
        self.git("update-ref", source, self.head)
        candidate = self.root / "bot"
        self.git("worktree", "add", "-q", "--detach", str(candidate), self.head)
        base = self.commit("new consumer", docs="details")
        live = ("--record", self.start(), "--target", "main", "--branch", source, "--worktree", candidate)
        self.assertEqual(self.check(*live, base=base, status=3)["verdict"], "unknown")
        self.check(*live, "--integration", self.head, base=base, status=3)
        self.git("switch", "-q", "--detach", base)
        self.git("merge", "-q", "--no-ff", "-m", "prospective", self.head)
        merged = self.git("rev-parse", "HEAD")
        proof = (*live, "--integration", merged)
        found = self.check(*proof, base=base)
        self.assertEqual(found["verdict"], "matches")
        self.assertEqual(found["facts"]["parents"], [base, self.head])
        self.assertEqual(found["facts"]["tree"], self.git("rev-parse", "HEAD^{tree}"))
        self.assertEqual(self.git("ls-tree", "--name-only", merged).splitlines(), ["docs", "new"])
        self.git("update-ref", source, merged)
        self.assertIn("dependabot/lib advanced", self.check(*proof, base=base, status=1)["differs"][0])
        self.git("update-ref", source, self.head)
        self.git("update-ref", "refs/heads/main", merged)
        self.assertIn("main advanced", self.check(*proof, base=base, status=1)["differs"][0])

    def test_integration_requires_the_exact_ordered_pair_or_a_fast_forward(self):
        self.check("--integration", self.head)
        tree = self.git("rev-parse", f"{self.head}^{{tree}}")
        other = self.git("commit-tree", tree, "-m", "unrelated")
        for parents in ((self.head, self.base), (self.base, self.head, other)):
            with self.subTest(parents=parents):
                args = [arg for parent in parents for arg in ("-p", parent)]
                merged = self.git("commit-tree", tree, *args, "-m", "wrong group")
                found = self.check("--integration", merged, status=3)
                self.assertEqual(found["facts"]["parents"], list(parents))
        merged = self.git("commit-tree", tree, "-p", self.base, "-p", other, "-m", "unrelated pair")
        self.assertEqual(self.check("--integration", merged, head=other, status=1)["verdict"], "differs")

    def test_a_remote_is_read_only_when_asked(self):
        self.git("init", "-q", "--bare", str(self.root / "origin.git"))
        self.git("remote", "add", "origin", str(self.root / "origin.git"))
        self.git("push", "-q", "origin", "topic")
        remote = ("--remote", "origin", "--remote-ref")
        self.assertIn("Say which commit", self.check(*remote, "topic", status=3)["unknown"][0])
        self.check(*remote, f"refs/heads/topic={self.head}")
        self.assertIn("and not", self.check(*remote, f"topic={self.base}", status=1)["differs"][0])
        self.git("push", "-q", "origin", "main")
        self.check(*remote, "main", "--target", "origin/main")
        self.check(*remote, "topic", "--branch", "refs/remotes/origin/topic")
        found = self.check(*remote, "topic", "--branch", "topic")
        self.assertEqual(found["facts"]["remote"], {"refs/heads/topic": self.head})
        self.assertIn(
            "is not on origin", self.check("--remote", "origin", "--remote-ref", "no", status=3)["unknown"][0]
        )
        self.assertIn("could not be read", self.check("--remote", "gone", "--remote-ref", "no", status=3)["unknown"][0])

    def add_submodule(self):
        self.git("switch", "-q", "topic")
        dep = self.repo / "lib folder"
        self.git("init", "-q", "-b", "main", str(dep))
        self.commit("library", cwd=dep, lib="v1")
        self.git("submodule", "add", "--name", "dep", "./lib folder", "lib folder")
        self.head = self.commit("consumer")
        self.git("config", "submodule.dep.ignore", "all")
        return dep

    def test_submodule_ignore_cannot_hide_edits_or_a_different_commit(self):
        dep = self.add_submodule()
        self.check("--worktree", self.repo)
        (dep / "lib").write_text("v2")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("lib folder has uncommitted changes", self.check("--worktree", self.repo, status=1)["differs"][0])
        self.commit("next release", cwd=dep)
        self.assertEqual(self.check("--worktree", self.repo, status=1)["verdict"], "differs")
        self.git("add", "lib folder")
        self.assertEqual(self.check("--worktree", self.repo, status=1)["verdict"], "differs")

    def test_uninspected_submodules_are_unknown_and_filters_do_not_run(self):
        dep = self.add_submodule()
        self.git("update-index", "--assume-unchanged", "lib", cwd=dep)
        self.assertIn("assume-unchanged", self.check("--worktree", self.repo, status=3)["unknown"][0])
        self.git("update-index", "--no-assume-unchanged", "lib", cwd=dep)
        self.git("config", "filter.x.clean", f"touch '{self.root}/ran'; cat", cwd=dep)
        (dep / ".git/info/attributes").write_text("* filter=x\n")
        (dep / "lib").write_text("edited")
        self.assertIn("its own Git filters", self.check("--worktree", self.repo, status=3)["unknown"][0])
        self.assertFalse((self.root / "ran").exists())

    def test_a_submodule_that_is_not_initialized_is_clean_only_when_empty(self):
        dep = self.add_submodule()
        self.start()
        self.base, base = self.head, self.base
        self.worktree("fresh")
        self.base = base
        found = self.check("--branch", "refs/heads/fresh", "--worktree", self.root / "fresh")
        empty = self.root / "fresh/lib folder"
        self.assertEqual((found["verdict"], found["unknown"]), ("matches", []))
        self.assertEqual(found["facts"]["uninitialized_submodules"], [str(empty)])
        (empty / "stray").write_text("x")
        self.assertIn("not an initialized", self.check("--worktree", self.root / "fresh", status=3)["unknown"][0])
        (empty / "stray").unlink()
        empty.rmdir()
        self.assertEqual(self.check("--worktree", self.root / "fresh", status=1)["verdict"], "differs")
        (self.root / "nothing").mkdir()
        for target in (self.root / "nothing", dep):
            empty.symlink_to(target)
            found = self.call(
                *("revisions", "--base", self.base, "--head", self.head, "--worktree", self.root / "fresh"),
                status=1,
            )
            self.assertNotIn("uninitialized_submodules", found["facts"])
            empty.unlink()

    def test_filters_are_not_run(self):
        self.git("config", "filter.x.clean", f"touch {self.root}/ran; cat")
        (self.repo / ".git/info/attributes").write_text("* filter=x\n")
        found = self.check("--worktree", self.repo, status=1)
        self.assertIn("its own Git filters", found["unknown"][0])
        self.assertFalse((self.root / "ran").exists())


if __name__ == "__main__":
    unittest.main()
