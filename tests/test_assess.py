"""Check that the cleanup assessment finds every reason to keep something, and changes nothing."""

import hashlib
import json
import os
import runpy
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_delivery import GitCase

SCRIPT = Path(__file__).resolve().parents[1] / "skills/prune/scripts/assess.py"


class Assessment(GitCase):
    def setUp(self):
        super().setUp()
        (self.repo / ".gitignore").write_text("*.log\n")
        self.commit("start", kept="x")
        self.path = self.root / "topic"
        self.git("worktree", "add", "-q", "-b", "topic", str(self.path))
        self.tip = self.commit("work", cwd=self.path, new="x")
        self.git("merge", "-q", "--ff-only", "topic")

    def assess(self, *args, cwd=None, target="main", status=0):
        command = [sys.executable, "-B", str(SCRIPT), "--target", target, *map(str, args)]
        done = subprocess.run(command, cwd=cwd or self.repo, text=True, capture_output=True, check=False)
        self.assertEqual(done.returncode, status, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def both(self, **options):
        return self.assess("--branch", "refs/heads/topic", "--worktree", self.path, **options)["candidates"]

    def snapshot(self):
        paths = [p for p in self.root.rglob("*") if p.is_file() and not p.is_symlink()]
        return {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in paths}

    def keeps(self, words, row=0, **options):
        found = self.both(**options)[row]
        self.assertEqual(found["verdict"], "keep", found)
        self.assertTrue(any(words in reason for reason in found["reasons"]), found["reasons"])

    def needs_proof(self, words, row=0, **options):
        found = self.both(**options)[row]
        self.assertEqual(found["verdict"], "needs-proof", found)
        self.assertIn(words, " ".join(found["proof_needed"]))

    def test_finished_work_is_clear_and_nothing_changes(self):
        before = self.snapshot()
        rows = self.both()
        self.assertEqual([row["verdict"] for row in rows], ["clear", "clear"], rows)
        self.assertEqual(rows[1]["oid"], self.tip)
        self.assertIn("can go only after the worktree", rows[1]["unknown"][0])
        self.assertEqual(self.snapshot(), before)

    def test_it_never_claims_permission(self):
        found = self.assess("--branch", "refs/heads/topic")
        self.assertIn("the person owns", found["still_to_check"][0])
        self.assertEqual(found["candidates"][0]["verdict"], "keep", "its worktree is not in the removal set")

    def test_files_that_would_be_lost(self):
        for name, words in (("new", "1 changed"), ("extra", "1 untracked"), ("debug.log", "1 ignored")):
            with self.subTest(name=name):
                path = self.path / name
                old = path.read_text() if path.exists() else None
                path.write_text("private words")
                self.keeps(words)
                self.assertNotIn("private words", json.dumps(self.both()))
                path.write_text(old) if old else path.unlink()

    def test_hidden_edits_and_nested_repositories(self):
        self.git("update-index", "--skip-worktree", "new", cwd=self.path)
        self.keeps("hidden from status")
        self.git("update-index", "--no-skip-worktree", "new", cwd=self.path)
        self.git("init", "-q", str(self.path / "inner"))
        self.keeps("another repository")

    def test_states_of_the_checkout(self):
        self.git("worktree", "lock", str(self.path))
        self.keeps("locked")
        self.git("worktree", "unlock", str(self.path))
        self.keeps("current checkout", cwd=self.path)
        self.git("switch", "-q", "--detach", cwd=self.path)
        self.needs_proof("detached")
        row = self.assess("--worktree", self.repo)["candidates"][0]
        self.assertIn("primary checkout", " ".join(row["reasons"]))

    def test_an_unfinished_operation(self):
        self.commit("other side", new="other")
        self.git("switch", "-q", "main")
        subprocess.run(["git", "merge", "-q", "--no-commit", "--no-ff", "main"], cwd=self.path, check=False)
        if (self.repo / ".git/worktrees/topic/MERGE_HEAD").exists():
            self.keeps("MERGE_HEAD")
        else:
            (self.repo / ".git/worktrees/topic/BISECT_LOG").write_text("")
            self.keeps("BISECT_LOG")

    def test_a_default_branch(self):
        self.git("update-ref", "refs/remotes/origin/topic", self.tip)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/topic")
        self.keeps("default branch", row=1)

    def test_private_refs_and_submodules(self):
        self.git("update-ref", "refs/worktree/mine", self.tip, cwd=self.path)
        self.keeps("refs of its own")
        self.git("update-ref", "-d", "refs/worktree/mine", cwd=self.path)
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.tip},sub", cwd=self.path)
        self.keeps("submodules")

    def test_unmerged_and_advanced_tips(self):
        self.commit("later", cwd=self.path, later="x")
        self.needs_proof("not in the target")
        self.needs_proof("not in the target", row=1)

    def test_amended_work_only_a_reflog_remembers(self):
        lost = self.commit("draft", cwd=self.path, draft="x")
        self.git("reset", "-q", "--hard", self.tip, cwd=self.path)
        self.keeps(lost[:12])
        self.keeps(lost[:12], row=1)
        # Another ref that stays makes it safe. One that is also going does not.
        self.git("branch", "backup", lost)
        self.assertEqual({row["verdict"] for row in self.both()}, {"clear"})
        rows = self.assess("--branch", "refs/heads/topic", "--branch", "refs/heads/backup", "--worktree", self.path)
        self.assertEqual([row["verdict"] for row in rows["candidates"]], ["keep", "keep", "needs-proof"])

    def test_a_squash_merge_needs_other_evidence(self):
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.commit("squashed", new="x", more="y")
        self.needs_proof("needs the host's record", row=1)
        self.needs_proof("is not in the target")
        # The host's record covers the work that was merged, but not an earlier draft of it.
        lost = self.commit("draft", cwd=self.path, draft="x")
        self.git("reset", "-q", "--hard", self.tip, cwd=self.path)
        self.keeps(lost[:12])
        self.keeps(lost[:12], row=1)

    def test_a_branch_that_a_bisect_or_rebase_will_return_to(self):
        self.git("worktree", "remove", str(self.path))
        other = self.root / "other"
        self.git("worktree", "add", "-q", str(other), "topic")
        self.git("bisect", "start", cwd=other)
        self.git("switch", "-q", "--detach", cwd=other)
        row = self.assess("--branch", "refs/heads/topic")["candidates"][0]
        self.assertIn("BISECT_START", " ".join(row["reasons"]))
        self.git("switch", "-q", "topic", cwd=other)
        self.git("bisect", "reset", cwd=other)
        self.git("switch", "-q", "--detach", cwd=other)
        self.assertEqual(self.assess("--branch", "refs/heads/topic")["candidates"][0]["verdict"], "clear")
        folder = self.repo / ".git/worktrees/other/rebase-merge"
        folder.mkdir()
        (folder / "head-name").write_text("refs/heads/topic\n")
        self.assertEqual(self.assess("--branch", "refs/heads/topic")["candidates"][0]["verdict"], "keep")

    def test_a_worktree_replaced_by_another_repository(self):
        os.rename(self.path, self.root / "moved")
        self.git("clone", "-q", str(self.repo), str(self.path))
        self.keeps("not the worktree that Git registered")

    def test_submodule_work_left_in_the_private_folder(self):
        (self.repo / ".git/worktrees/topic/modules/sub").mkdir(parents=True)
        self.keeps("submodule repositories")

    def test_a_remote_tracking_ref_alone_is_no_backup(self):
        lost = self.commit("pushed", cwd=self.path, pushed="x")
        self.git("update-ref", "refs/remotes/origin/topic", lost)
        self.git("reset", "-q", "--hard", self.tip, cwd=self.path)
        rows = self.both()
        self.assertEqual([row["verdict"] for row in rows], ["unknown", "keep"], "its worktree stays, so it is in use")
        self.assertIn(lost[:12], rows[1]["unknown"][-1])
        rows = self.assess(
            "--branch", "refs/heads/topic", "--worktree", self.path, "--also-removing", "refs/remotes/origin/topic"
        )["candidates"]
        self.assertEqual({row["verdict"] for row in rows}, {"keep"})

    def test_refs_that_pass_are_no_backup(self):
        lost = self.commit("kept nowhere", cwd=self.path, extra="x")
        self.git("reset", "-q", "--hard", self.tip, cwd=self.path)
        for ref in ("refs/stash", "refs/bisect/bad"):
            self.git("update-ref", ref, lost)
            self.keeps(lost[:12])
            self.git("update-ref", "-d", ref)
        self.git("update-ref", "refs/prefetch/remotes/origin/topic", lost)
        self.assertEqual(self.both()[0]["verdict"], "unknown")

    def test_an_ordinary_fetch_does_not_hold_a_worktree(self):
        other = self.git("commit-tree", "-m", "a colleague's work", "main^{tree}")
        line = f"{other}\tnot-for-merge\tbranch 'other' of ../origin\n"
        (self.repo / ".git/worktrees/topic/FETCH_HEAD").write_text(line)
        self.assertEqual([row["verdict"] for row in self.both()], ["clear", "clear"])

    def test_a_rebase_that_will_move_other_branches(self):
        self.git("branch", "low")
        self.assertEqual(self.assess("--branch", "refs/heads/low")["candidates"][0]["verdict"], "clear")
        folder = self.repo / ".git/worktrees/topic/rebase-merge"
        folder.mkdir()
        (folder / "update-refs").write_text(f"refs/heads/low\n{self.tip}\n{self.tip}\n")
        self.assertEqual(self.assess("--branch", "refs/heads/low")["candidates"][0]["verdict"], "keep")

    def test_candidates_at_one_tip_are_not_each_others_backup(self):
        self.git("worktree", "remove", str(self.path))
        tip = self.git("commit-tree", "-p", "main", "-m", "only here", "main^{tree}")
        for name in ("one", "two"):
            self.git("branch", name, tip)
            (self.repo / f".git/logs/refs/heads/{name}").write_text("")
        both = ("--branch", "refs/heads/one", "--branch", "refs/heads/two")
        for target in (tip, "one^0"):
            rows = self.assess(*both, target=target)["candidates"]
            self.assertEqual([row["verdict"] for row in rows], ["keep", "keep"], rows)

    def test_a_commit_only_fetch_head_remembers(self):
        lost = self.git("commit-tree", "-m", "fetched", "main^{tree}")
        (self.repo / ".git/worktrees/topic/FETCH_HEAD").write_text(f"{lost}\t\tbranch 'x' of y\n")
        self.keeps(lost[:12])

    @unittest.skipIf(os.geteuid() == 0, "root can read every folder")
    def test_an_unreadable_folder_is_unknown(self):
        # Git warns about it and goes on, so only the warning shows that something may be there.
        folder = self.path / "closed"
        folder.mkdir()
        (folder / "work").write_text("x")
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o700)
        self.assertEqual(self.both()[0]["verdict"], "unknown")

    def test_a_missing_reflog_is_unknown_not_clear(self):
        (self.repo / ".git/logs/refs/heads/topic").unlink()
        self.assertEqual(self.both()[1]["verdict"], "unknown")

    def test_symbolic_refs_defaults_and_targets(self):
        self.git("symbolic-ref", "refs/heads/alias", "refs/heads/topic")
        self.keeps("points to it", row=1)
        row = self.assess("--branch", "refs/heads/alias")["candidates"][0]
        self.assertIn("symbolic ref", row["reasons"][0])
        row = self.assess("--branch", "refs/heads/main")["candidates"][0]
        self.assertIn("it is the target", row["reasons"])
        self.assertEqual(self.assess("--branch", "refs/heads/none")["candidates"][0]["verdict"], "absent")
        self.assertEqual(self.assess("--branch", "topic")["candidates"][0]["verdict"], "keep")

    def test_a_shallow_history_is_not_proof(self):
        clone = self.root / "shallow"
        self.git("clone", "-q", "--depth=1", f"file://{self.repo}", str(clone))
        self.git("branch", "extra", cwd=clone)
        row = self.assess("--branch", "refs/heads/extra", cwd=clone)["candidates"][0]
        self.assertEqual(row["verdict"], "unknown")

    def test_reftable_storage_is_never_clear(self):
        # Its reflogs aren't files, so commits that only a reflog remembers can't be seen.
        self.use_reftables()
        self.path = self.root / "topic2"
        self.commit("start", kept="x")
        self.git("worktree", "add", "-q", "-b", "topic", str(self.path))
        self.git("commit", "-q", "--amend", "--allow-empty", "-m", "amended", cwd=self.path)
        self.git("merge", "-q", "--no-edit", "topic")
        worktree, branch = self.both()
        self.assertEqual(worktree["verdict"], "unknown", worktree)
        self.assertNotEqual(branch["verdict"], "clear", branch)
        for row in (worktree, branch):
            self.assertIn("the ref storage isn't the files format", " ".join(row["unknown"]))

    def test_a_missing_folder_and_a_link(self):
        os.rename(self.path, self.root / "moved")
        self.keeps("missing")
        os.symlink(self.root / "moved", self.path)
        self.assertEqual(self.both()[0]["verdict"], "keep")

    def test_repository_programs_do_not_run(self):
        self.git("config", "filter.x.clean", f"touch {self.root}/ran; cat")
        self.git("config", "core.fsmonitor", f"touch {self.root}/ran")
        (self.repo / ".git/info/attributes").write_text("* filter=x\n")
        self.keeps("its own Git filters")
        self.assertFalse((self.root / "ran").exists())

    def test_a_bare_repository(self):
        bare = self.root / "bare.git"
        self.git("clone", "-q", "--bare", str(self.repo), str(bare))
        row = self.assess("--branch", "refs/heads/main", cwd=bare)["candidates"][0]
        self.assertIn("HEAD", " ".join(row["reasons"]))
        row = self.assess("--branch", "refs/heads/topic", cwd=bare)["candidates"][0]
        self.assertEqual(row["verdict"], "unknown", "a bare repository keeps no reflog")

    def add_remote(self):
        """A remote that has main and topic, both merged and copied here."""
        self.host = self.root / "host.git"
        self.git("clone", "-q", "--bare", str(self.repo), str(self.host))
        self.git("remote", "add", "origin", str(self.host))
        self.git("fetch", "-q", "origin")
        # Newer versions of Git make this on fetch. It is no branch, so it is never listed.
        self.git("remote", "set-head", "origin", "main")

    def verdicts(self, *args, **options):
        return {row["name"]: row["verdict"] for row in self.assess(*args, **options)["candidates"]}

    def test_an_inventory_lists_every_kind_and_changes_nothing(self):
        self.add_remote()
        self.git("branch", "open", self.git("commit-tree", "-p", "main", "-m", "open work", "main^{tree}"))
        before = self.snapshot()
        everything = {
            str(self.path): "clear",
            "refs/heads/main": "keep",
            "refs/heads/open": "needs-proof",
            "refs/heads/topic": "clear",
            "refs/remotes/origin/main": "keep",
            "refs/remotes/origin/topic": "clear",
        }
        self.assertEqual(self.verdicts(), everything)
        self.assertEqual(self.verdicts("--scope", "all"), everything)
        self.assertEqual(self.verdicts(target="refs/remotes/origin/main"), everything)
        self.assertEqual(self.snapshot(), before)
        for scope, start in (("remote", "refs/remotes/"), ("worktrees", str(self.path))):
            found = {name: verdict for name, verdict in everything.items() if name.startswith(start)}
            self.assertEqual(self.verdicts("--scope", scope), found)
        # The worktree isn't going in this one, so it still needs its branch.
        local = {name: verdict for name, verdict in everything.items() if name.startswith("refs/heads/")}
        self.assertEqual(self.verdicts("--scope", "local"), {**local, "refs/heads/topic": "keep"})

    def test_an_inventory_does_not_mix_with_named_candidates(self):
        command = [
            sys.executable,
            "-B",
            str(SCRIPT),
            "--target",
            "main",
            "--scope",
            "all",
            "--branch",
            "refs/heads/topic",
        ]
        self.assertEqual(subprocess.run(command, cwd=self.repo, capture_output=True, check=False).returncode, 2)

    def test_a_branch_listed_with_others_is_not_their_backup(self):
        tip = self.git("commit-tree", "-p", "main", "-m", "only here", "main^{tree}")
        for name in ("one", "two"):
            self.git("branch", name, tip)
        rows = {row["name"]: row for row in self.assess("--scope", "local")["candidates"]}
        for name in ("one", "two"):
            self.assertIn("no ref that stays", " ".join(rows[f"refs/heads/{name}"]["proof_needed"]))

    def test_a_remote_branch(self):
        self.add_remote()
        name = "refs/remotes/origin/topic"
        row = self.assess("--branch", name)["candidates"][0]
        self.assertEqual((row["verdict"], row["oid"]), ("clear", self.tip))
        self.assertEqual((row["remote"], row["remote_ref"]), ("origin", "refs/heads/topic"))
        self.assertEqual(self.verdicts("--branch", "refs/remotes/origin/gone"), {"refs/remotes/origin/gone": "absent"})
        self.git("remote", "set-head", "origin", "topic")
        self.assertIn("default branch", " ".join(self.assess("--branch", name)["candidates"][0]["reasons"]))

    def test_a_remote_branch_merged_only_here(self):
        # The target has the work, and nothing else on the remote does.
        self.add_remote()
        later = self.commit("later", cwd=self.path, later="x")
        self.git("push", "-q", "origin", "topic", cwd=self.path)
        self.git("merge", "-q", "--ff-only", "topic")
        row = self.assess("--branch", "refs/remotes/origin/topic")["candidates"][0]
        self.assertEqual((row["verdict"], row["oid"]), ("needs-proof", later))
        self.assertIn("no other branch copied from origin", row["proof_needed"][0])

    def test_work_that_only_a_remote_branch_log_remembers(self):
        self.add_remote()
        lost = self.git("commit-tree", "-p", "main", "-m", "pushed", "main^{tree}")
        for oid in (lost, self.tip):
            self.git("push", "-q", "--force", "origin", f"{oid}:refs/heads/topic")
        row = self.assess("--branch", "refs/remotes/origin/topic")["candidates"][0]
        self.assertEqual(row["verdict"], "keep")
        self.assertIn(lost[:12], " ".join(row["reasons"]))

    def test_a_copied_pull_request_is_no_remote_branch(self):
        self.add_remote()
        self.git("config", "--add", "remote.origin.fetch", "+refs/pull/*/head:refs/remotes/origin/pr/*")
        self.git("update-ref", "refs/remotes/origin/pr/5", self.tip)
        found = self.assess("--scope", "remote")
        self.assertEqual(found["not_listed"], ["refs/remotes/origin/pr/5"])
        self.assertNotIn("refs/remotes/origin/pr/5", [row["name"] for row in found["candidates"]])
        row = self.assess("--branch", "refs/remotes/origin/pr/5")["candidates"][0]
        self.assertEqual(row["verdict"], "keep")
        self.assertIn("isn't a copy of one branch", " ".join(row["reasons"]))
        for name in ("origin/pr/5", "refs/remotes/origin/pr/5"):
            self.assertIn("error", self.assess(target=name, status=3))
            self.assertIn("error", self.assess("--search", name, status=3))

    def test_copies_of_uncertain_origin_are_listed_and_kept(self):
        self.git("update-ref", "refs/remotes/team/fork/topic", self.tip)
        name = {"refs/remotes/team/fork/topic": "keep"}
        self.assertEqual(self.verdicts("--scope", "remote"), name, "no remote is configured")
        for remote in ("team", "team/fork"):
            self.git("config", f"remote.{remote}.fetch", f"+refs/heads/*:refs/remotes/{remote}/*")
        self.assertEqual(self.verdicts("--scope", "remote"), name, "either remote could have it")

    def test_a_stale_default_is_no_backup_in_an_inventory(self):
        self.add_remote()
        tip = self.git("commit-tree", "-p", "main", "-m", "old", "main^{tree}")
        for name in ("master", "topic"):
            self.git("update-ref", f"refs/remotes/origin/{name}", tip)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master")
        self.git("merge", "-q", "--ff-only", tip)
        gone = ("--also-removing", "refs/remotes/origin/master")
        for how in (("--scope", "remote"), ("--branch", "refs/remotes/origin/topic")):
            self.assertEqual(self.verdicts(*how, *gone)["refs/remotes/origin/topic"], "needs-proof")

    def test_every_configured_merge_target_and_remote_copy_counts(self):
        self.add_remote()
        self.git("branch", "--track", "reader", "origin/main")
        self.git("config", "--add", "branch.reader.merge", "refs/heads/topic")
        self.git("config", "--add", "remote.origin.fetch", "+refs/heads/*:refs/remotes/mirror/*")
        self.git("update-ref", "refs/remotes/mirror/topic", self.tip)
        for remote in ("origin", "mirror"):
            row = self.assess("--branch", f"refs/remotes/{remote}/topic")["candidates"][0]
            self.assertEqual(row["verdict"], "unknown")
            self.assertIn("refs/heads/reader tracks it and stays", row["unknown"])

    def test_local_merge_targets_can_use_short_names_in_either_order(self):
        self.git("branch", "reader")
        self.git("config", "branch.reader.remote", ".")
        for first, second in (("main", "topic"), ("topic", "main")):
            self.git("config", "--replace-all", "branch.reader.merge", first)
            self.git("config", "--add", "branch.reader.merge", second)
            row = self.assess("--branch", "refs/heads/topic", "--worktree", self.path)["candidates"][1]
            self.assertEqual(row["verdict"], "unknown")
            self.assertIn("refs/heads/reader tracks it and stays", row["unknown"])

    def test_a_root_ref_cannot_be_confused_with_a_same_named_branch(self):
        self.git("update-ref", "ORIG_HEAD", self.base)
        self.git("branch", "ORIG_HEAD", self.tip)
        self.assertIn("ambiguous", self.assess(target="ORIG_HEAD", status=3)["error"])
        self.assertEqual(self.assess(target="refs/heads/ORIG_HEAD")["target"]["oid"], self.tip)

    def test_a_local_branch_that_another_local_one_tracks(self):
        self.git("branch", "--track", "child", "topic")
        topic = "refs/heads/topic"
        args = ("--branch", topic, "--worktree", self.path)
        row = self.assess(*args)["candidates"][1]
        self.assertEqual(row["verdict"], "unknown")
        self.assertIn("refs/heads/child tracks it and stays", row["unknown"])
        for how in ("--also-removing", "--branch"):
            row = self.assess(*args, how, "refs/heads/child")["candidates"][1]
            self.assertEqual(row["verdict"], "clear")
            self.assertIn("only after refs/heads/child", " ".join(row["unknown"]))

    def test_a_tracking_branch_that_cannot_go_keeps_its_upstream(self):
        self.git("branch", "--track", "parent", "main")
        self.git("branch", "--set-upstream-to=parent", "topic")
        args = ("--branch", "refs/heads/parent", "--branch", "refs/heads/topic")
        parent, topic = self.assess(*args)["candidates"]
        self.assertEqual((parent["verdict"], topic["verdict"]), ("unknown", "keep"))
        self.assertIn("refs/heads/topic tracks it", " ".join(parent["unknown"]))
        self.assertEqual(self.verdicts("--scope", "local")["refs/heads/parent"], "unknown")

    def track(self, child, *merges, remote="."):
        """Set tracking by hand, as a person or another tool can."""
        self.git("config", f"branch.{child}.remote", remote)
        for merge in merges:
            self.git("config", "--add", f"branch.{child}.merge", merge)

    def test_a_chain_of_tracking_branches_holds_every_upstream(self):
        for name in "abcd":
            self.git("branch", name)
        for child, parent in ("ba", "cb", "dc"):
            self.track(child, f"refs/heads/{parent}")
        three = [word for name in "abc" for word in ("--branch", f"refs/heads/{name}")]
        rows = self.assess(*three)["candidates"]
        self.assertEqual({row["verdict"] for row in rows}, {"unknown"})
        for row, child in zip(rows, "bcd"):
            self.assertEqual(row["unknown"], [f"refs/heads/{child} tracks it and stays"])
        rows = self.assess(*three, "--branch", "refs/heads/d")["candidates"]
        self.assertEqual({row["verdict"] for row in rows}, {"clear"})
        for row, child in zip(rows, "bcd"):
            self.assertIn(f"only after refs/heads/{child}", row["unknown"][0])

    def test_a_tracking_branch_of_unknown_fate_holds_its_upstream(self):
        for name in ("parent", "child"):
            self.git("branch", name)
        self.track("child", "refs/heads/parent")
        both = ("--branch", "refs/heads/parent", "--branch", "refs/heads/child")
        self.assertEqual(set(self.verdicts(*both).values()), {"clear"})
        (self.repo / ".git/logs/refs/heads/child").unlink()
        parent, child = self.assess(*both)["candidates"]
        self.assertEqual((parent["verdict"], child["verdict"]), ("unknown", "unknown"))
        self.assertEqual(parent["unknown"], ["refs/heads/child tracks it and stays"])

    def test_a_tracked_branch_with_its_own_reason_to_stay_is_still_kept(self):
        self.git("branch", "child")
        self.track("child", "refs/heads/topic")
        row = self.assess("--branch", "refs/heads/topic")["candidates"][0]
        self.assertEqual(row["verdict"], "keep", "its worktree stays")
        self.assertIn("refs/heads/child tracks it and stays", row["unknown"])

    def test_a_shorthand_merge_from_a_remote_counts(self):
        self.add_remote()
        self.git("branch", "child")
        self.track("child", "topic", remote="origin")
        row = self.assess("--branch", "refs/remotes/origin/topic")["candidates"][0]
        self.assertEqual((row["verdict"], row["unknown"]), ("unknown", ["refs/heads/child tracks it and stays"]))

    def test_a_merge_setting_without_a_remote_is_no_upstream(self):
        self.add_remote()
        self.git("branch", "child")
        self.git("config", "branch.child.merge", "refs/heads/topic")
        for name in ("origin", "up"):
            with self.subTest(only=name):
                if name != "origin":
                    self.git("remote", "rename", "origin", name)
                self.assertEqual(self.git("for-each-ref", "--format=%(upstream)", "refs/heads/child"), "")
                self.assertEqual(self.verdicts("--branch", f"refs/remotes/{name}/topic").popitem()[1], "clear")

    def test_another_remote_for_the_same_repository_counts(self):
        self.add_remote()
        self.git("remote", "add", "mirror", "short:host.git/")
        self.git("config", f"url.{self.root}/.insteadOf", "short:")
        self.git("fetch", "-q", "mirror")
        elsewhere = self.root / "elsewhere.git"
        self.git("clone", "-q", "--bare", str(self.host), str(elsewhere))
        self.git("remote", "add", "elsewhere", str(elsewhere))
        self.git("fetch", "-q", "elsewhere")
        self.git("branch", "child")
        self.track("child", "refs/heads/topic")
        for remote in ("origin", "mirror", str(self.host), "short:host"):
            with self.subTest(remote=remote):
                self.git("config", "branch.child.remote", remote)
                for name, verdict in (("origin", "unknown"), ("mirror", "unknown"), ("elsewhere", "clear")):
                    ref = f"refs/remotes/{name}/topic"
                    self.assertEqual(self.verdicts("--branch", ref), {ref: verdict})

    def test_branches_that_track_themselves_or_each_other(self):
        for name in ("own", "one", "two"):
            self.git("branch", name)
        self.track("own", "refs/heads/own")
        self.track("one", "refs/heads/two")
        self.track("two", "refs/heads/one")
        names = [f"refs/heads/{name}" for name in ("own", "one", "two")]
        rows = self.assess(*(word for name in names for word in ("--branch", name)))["candidates"]
        self.assertEqual({row["verdict"] for row in rows}, {"clear"})
        self.assertEqual(rows[0]["unknown"], [])
        for row in rows[1:]:
            self.assertIn("in any order", " ".join(row["unknown"]))
            self.assertNotIn("only after", " ".join(row["unknown"]))
        row = self.assess("--branch", names[1])["candidates"][0]
        self.assertEqual((row["verdict"], row["unknown"]), ("unknown", [f"{names[2]} tracks it and stays"]))
        self.assertEqual(self.verdicts("--branch", names[0]), {names[0]: "clear"})

    def test_a_remote_branch_that_a_local_one_tracks(self):
        self.add_remote()
        self.git("branch", "-q", "--set-upstream-to=origin/topic", "topic")
        name = "refs/remotes/origin/topic"
        row = self.assess("--branch", name)["candidates"][0]
        self.assertEqual((row["verdict"], row["unknown"]), ("unknown", ["refs/heads/topic tracks it and stays"]))
        self.assertEqual(self.verdicts()[name], "clear", "both are going")

    def test_refs_that_do_not_show_what_stays_on_the_remote(self):
        old = self.leave_old_history()
        self.commit("read it", job=old)
        self.git("push", "-q", "origin", "main")
        self.git("merge", "-q", "--no-edit", "topic")  # Only here. The remote's main still lacks it.
        default = "+refs/heads/*:refs/remotes/origin/*"
        for extra in (None, "refs/heads/main:refs/heads/main", "+refs/heads/*:refs/remotes/mirror/*"):
            with self.subTest(extra=extra):
                self.git("config", "--replace-all", "remote.origin.fetch", default)
                if extra:
                    self.git("config", "--add", "remote.origin.fetch", extra)
                self.git("update-ref", "refs/remotes/mirror/topic", old)
                found = self.assess("--branch", "refs/remotes/origin/topic")
                self.assertEqual([row["path"] for row in found["named_commits"]], ["job"])
                self.assertEqual(found["candidates"][0]["verdict"], "unknown")
                self.assertIn("no other branch copied from origin", " ".join(found["candidates"][0]["proof_needed"]))

    def test_the_search_covers_the_tree_whatever_the_work_tree_setting(self):
        old = self.leave_old_history()
        self.commit("read it", job=old)
        for folder in ("..", str(self.repo)):
            self.git("config", "core.worktree", folder)
            found = self.assess("--branch", "refs/heads/topic")
            self.assertEqual([row["path"] for row in found["named_commits"]], ["job"])

    def test_a_remote_that_pushes_elsewhere(self):
        self.add_remote()
        self.git("remote", "set-url", "--push", "origin", "https://user:hidden@example.org/fork")
        found = self.assess("--branch", "refs/remotes/origin/topic")
        self.assertEqual(found["candidates"][0]["verdict"], "unknown")
        self.assertIn("pushes to another address", found["candidates"][0]["unknown"][0])
        self.assertNotIn("hidden", json.dumps(found))

    def test_one_copy_of_unknown_origin_does_not_hold_the_rest(self):
        self.git("update-ref", "refs/remotes/git-svn", self.tip)
        found = self.verdicts()
        self.assertEqual((found["refs/remotes/git-svn"], found["refs/heads/topic"]), ("keep", "clear"))

    def test_a_broken_worktree_does_not_hide_the_rest(self):
        (self.path / ".git").write_text("gitdir: /nowhere\n")
        self.git("branch", "done")
        found = self.verdicts()
        self.assertEqual((found[str(self.path)], found["refs/heads/topic"]), ("unknown", "keep"))
        self.assertEqual(found["refs/heads/done"], "clear")

    def test_an_unreadable_file_is_a_gap_in_the_search(self):
        old = self.leave_old_history()
        self.commit("read it", job=old)
        blob = self.git("rev-parse", "main:job")
        (self.repo / ".git/objects" / blob[:2] / blob[2:]).unlink()
        row = self.assess("--branch", "refs/heads/topic")["candidates"][0]
        self.assertEqual(row["verdict"], "unknown")
        self.assertIn("could not be fully searched", " ".join(row["unknown"]))

    def test_ids_beside_other_characters_and_unusual_branch_names(self):
        old = self.leave_old_history()
        self.git("branch", "-m", "topic", "fix\u3000x\u2028y")
        name = "refs/heads/fix\u3000x\u2028y"
        for text in (f"ref{old[:7]}", f"tree%2F{old}", f"{old}abc", f"{old[:7]}build"):
            with self.subTest(text=text):
                self.commit("read it", job=text)
                found = self.assess("--branch", name)
                self.assertEqual([row["held_by"] for row in found["named_commits"]], [[name]])
                self.assertIn("job names", " ".join(found["candidates"][0]["unknown"]))

    def leave_old_history(self):
        """Work whose commits only `topic` holds, here and on the remote, while main has a rewritten copy."""
        self.add_remote()
        old = self.commit("old history", cwd=self.path, later="x")
        self.git("push", "-q", "origin", "topic", cwd=self.path)
        self.git("worktree", "remove", str(self.path))
        self.commit("rewritten", later="x")
        return old

    def test_files_that_name_a_dropped_commit(self):
        old = self.leave_old_history()
        (self.repo / "sub").mkdir()
        (self.repo / "sub/job.yaml").write_text(f"secret words\ncommit: {old[:7].upper()}\nagain: {old}\n")
        self.commit("read it", other=f"{self.tip} is on main, {old[:6]} is too short, 1234567 is nothing\n")
        self.git("push", "-q", "origin", "main")
        for name, place in (("refs/heads/topic", "this repository"), ("refs/remotes/origin/topic", "origin")):
            with self.subTest(place=place):
                # From a subfolder, all of the tree still counts.
                found = self.assess("--branch", name, cwd=self.repo / "sub")
                (row,) = found["named_commits"]
                self.assertEqual((row["commit"], row["dropped_from"], row["held_by"]), (old, place, [name]))
                self.assertEqual((row["path"], row["lines"], row["mentions"]), ("sub/job.yaml", [2, 3], 2))
                self.assertNotIn("secret words", json.dumps(found))
                (branch,) = found["candidates"]
                self.assertEqual(branch["verdict"], "unknown")
                self.assertIn(f"sub/job.yaml names {old[:12]}", " ".join(branch["unknown"]))

    def test_short_commit_ids_in_git_commands(self):
        self.git("worktree", "remove", str(self.path))
        # Generate a fresh commit if even an unrelated blob has the same four-digit prefix.
        for attempt in range(5):
            old = self.git("commit-tree", "-p", "main", "-m", f"old {attempt}", "main^{tree}")
            self.git("branch", "-f", "topic", old)
            script = f"git show {old[:4]}:kept\ngit cat-file -p '{old[:5]}:kept'\ngit show {old[:6].upper()}:kept\n"
            notes = f"An example: {old[:4]}, {old[:5]}, {old[:6]}.\ngit show HEAD # {old[:5]}\ngit log -- {old[:6]}"
            self.commit("read it", **{"build.sh": script, "notes": notes})
            if self.git("rev-parse", "--short=4", old) == old[:4]:
                break
        self.assertEqual(self.git("show", "main:build.sh"), script.strip())
        self.assertEqual(self.git("show", f"{old[:4]}:kept"), "x")
        before = self.snapshot()
        found = self.assess("--branch", "refs/heads/topic")
        (row,) = found["named_commits"]
        self.assertEqual((row["commit"], row["path"], row["lines"]), (old, "build.sh", [1, 2, 3]))
        self.assertEqual(found["candidates"][0]["verdict"], "unknown")
        self.assertEqual(self.snapshot(), before)
        self.git("tag", old[:4], "main")
        (row,) = self.assess("--branch", "refs/heads/topic")["named_commits"]
        self.assertEqual(row["lines"], [2, 3], "the four-digit name now denotes a tag")

    def test_a_blob_sharing_the_prefix_does_not_rule_out_a_commit_reader(self):
        helper = runpy.run_path(str(SCRIPT))
        commit, blob = "abcd" + "1" * 36, "abcd" + "2" * 36
        here = helper["HERE"]
        dropped = {commit: {here: ["refs/heads/topic"]}}
        found = helper["short_readers"]([blob, commit], dropped, shadowed=False)
        self.assertEqual(found, [(commit, here)])

    def test_short_ids_in_ranges_and_after_global_options(self):
        old = self.leave_old_history()
        short = old[:6]
        script = (
            f"git diff main..{short}\ngit log main...{short}\ngit --no-pager show {short}:kept\n"
            f"git -C . show {short}:kept\ngit -C . --no-pager diff {short}..main\n"
            f"echo `git show {short}`\n"
        )
        self.commit("read it", job=script, notes=f"main..{short} or main...{short}\ngit log -- {short}\n")
        self.assertIn(old, self.git("log", f"main...{short}"))
        self.assertEqual(self.git("-C", ".", "--no-pager", "show", f"{short}:kept"), "x")
        found = self.assess("--branch", "refs/heads/topic")
        (row,) = found["named_commits"]
        self.assertEqual((row["commit"], row["path"], row["lines"]), (old, "job", [1, 2, 3, 4, 5]))
        self.assertEqual(row["mentions"], 6)  # Only the first five line numbers are displayed.
        self.assertEqual(found["candidates"][0]["verdict"], "unknown")

    def test_short_ids_in_every_kind_of_git_command(self):
        old = self.leave_old_history()
        short = old[:6]
        read = f"""\
git -C "my repo" show {short}:kept
git -c user.name='a b' show {short}
git restore --source={short} kept
git restore -s{short} kept
git commit -C{short}
git log --format='%h|%s' {short}
git log --format='%h # %s -- %b' {short}
{{"run": "git show \\"{short}\\""}}
print("git show {short}\\n")
run("git log\\n{short}")
[git show {short}]
Run git show {short}, then git show main.
Then run git show {short}.
["git", "show", "{short}"]
run_git("show", "{short}")
x = "git log -- kept", "git show {short}"
git diff main -- kept | git show {short}
git merge {short}
git rebase --onto main {short}
git revert {short}
git blame {short} -- kept
git branch back {short}
git tag back {short}
git push origin +{short}:refs/heads/back
git show {short}~1 {short}^{{tree}}
"""
        skip = f"""\
git show main -- {short} {short}
git show main # {short}
git show main:{short}/kept origin/{short} topic-{short} {short}.txt x{short} {short}x v1.{short}
echo {short}
legit {short}
"""
        # Every line on its own, so that one match can't stand in for another.
        files = {f"read{number:02}": line for number, line in enumerate(read.splitlines())}
        (self.repo / "read").mkdir()
        for name, line in files.items():
            (self.repo / "read" / name).write_text(line)
        self.commit("read it", skip=skip)
        found = [row["path"] for row in self.assess("--branch", "refs/heads/topic")["named_commits"]]
        self.assertEqual(found, [f"read/{name}" for name in files])

    def test_ids_after_a_lone_carriage_return_or_odd_bytes(self):
        old = self.leave_old_history()
        for number, oid in enumerate((old, old[:6])):
            end = oid.encode()
            for name, data in {
                "cr": b"echo git log main\rshow " + end + b"\r",
                "comment": b"git log # main\rgit show " + end + b"\r",
                "crlf": b"git show " + end + b"\r\n",
                "nul": b"git\0show\0" + end + b"\0",
                "latin": b"git log --grep=\xe9 " + end + b"\n",
            }.items():
                (self.repo / f"{name}{number}").write_bytes(data)
        odd = "line\nbreak\rand \u00e9"
        (self.repo / odd).write_text(f"git show {old[:6]}\n")
        self.commit("read it")
        names = ("cr", "comment", "crlf", "nul", "latin")
        expected = {f"{name}{number}" for name in names for number in (0, 1)} | {odd}
        for locale in ("C", "C.UTF-8", "en_US.UTF-8"):
            with self.subTest(locale=locale), mock.patch.dict(os.environ, LC_ALL=locale, PYTHONUTF8="1"):
                found = self.assess("--branch", "refs/heads/topic")
                self.assertEqual({row["path"] for row in found["named_commits"]}, expected)
                self.assertNotIn("could not be fully searched", json.dumps(found))

    def test_the_search_stays_fast_in_files_full_of_hashes(self):
        old = self.leave_old_history()
        hashes = [hashlib.sha256(str(number).encode()).hexdigest() for number in range(20000)]
        lock = "".join(f'checksum = "{name}"\n' for name in hashes)
        minified = ";".join(f'git="{name}"' for name in hashes)
        self.commit("lock", lock=lock + f"git show {old[:6]}\n", minified=minified + f";git show {old}")
        command = [sys.executable, "-B", str(SCRIPT), "--target", "main", "--branch", "refs/heads/topic"]
        # It takes about a second. Searching for both kinds of ID at once took minutes.
        done = subprocess.run(command, cwd=self.repo, capture_output=True, check=True, timeout=30)
        self.assertEqual([row["path"] for row in json.loads(done.stdout)["named_commits"]], ["lock", "minified"])

    def test_a_negative_revision_in_a_git_command_still_reads_the_commit(self):
        old = self.leave_old_history()
        short = old[:6]
        self.commit("read it", job=f"git rev-list main ^{short}\n", notes=f"exclude ^{short}\n")
        self.assertEqual(self.git("rev-list", "main", f"^{short}"), self.git("rev-list", f"{old}..main"))
        (row,) = self.assess("--branch", "refs/heads/topic")["named_commits"]
        self.assertEqual((row["commit"], row["path"]), (old, "job"))

    def test_a_local_tag_cannot_hide_a_short_id_in_another_clone(self):
        old = self.leave_old_history()
        self.commit("read it", job=f"git show {old[:6]}:kept\n")
        self.git("push", "-q", "origin", "main")
        self.git("tag", old[:6], "main")
        clone = self.root / "reader"
        self.git("clone", "-q", str(self.host), str(clone))
        self.assertEqual(self.git("rev-parse", old[:6], cwd=clone), old)
        found = self.assess("--branch", "refs/heads/topic", "--branch", "refs/remotes/origin/topic")
        (row,) = found["named_commits"]
        self.assertEqual((row["commit"], row["dropped_from"], row["path"]), (old, "origin", "job"))
        self.assertEqual(found["candidates"][1]["verdict"], "unknown")

    def test_what_still_holds_a_named_commit(self):
        old = self.leave_old_history()
        self.commit("read it", job=old)
        remote = ("--branch", "refs/remotes/origin/topic")
        # A clone of the remote never gets this repository's own tags.
        self.git("tag", "backup", old)
        self.assertEqual(len(self.assess(*remote)["named_commits"]), 1)
        self.assertEqual(self.assess("--branch", "refs/heads/topic")["named_commits"], [])
        # Another branch on the remote does hold it, unless that one is going too.
        self.git("push", "-q", "origin", f"{old}:refs/heads/copy")
        self.assertEqual(self.assess(*remote)["named_commits"], [])
        (row,) = self.assess(*remote, "--also-removing", "refs/remotes/origin/copy")["named_commits"]
        self.assertEqual(row["held_by"], ["refs/remotes/origin/copy", "refs/remotes/origin/topic"])

    def test_another_maintained_branch_that_names_a_commit(self):
        old = self.leave_old_history()
        self.git("branch", "release")
        self.git("switch", "-q", "release")
        # Git treats this file as binary, and a build may read it all the same.
        self.commit("read it", **{".gitattributes": "job binary\n", "job": old})
        remote = ("--branch", "refs/remotes/origin/topic")
        self.assertEqual(self.assess(*remote)["named_commits"], [])
        (row,) = self.assess(*remote, "--search", "release")["named_commits"]
        self.assertEqual((row["revision"], row["path"]), ("release", "job"))
        self.assertIn("can't be the target or be searched", self.assess(*remote, "--search", "gone", status=3)["error"])

    def test_a_remote_ref_from_no_configured_remote(self):
        self.git("update-ref", "refs/remotes/old/topic", self.tip)
        found = self.assess("--branch", "refs/heads/topic", "--also-removing", "refs/remotes/old/topic")
        self.assertIn("its repository is unknown", " ".join(found["candidates"][0]["unknown"]))

    def test_a_tag_cannot_stand_in_for_a_target_branch(self):
        head = self.commit("unmerged", cwd=self.path, later="work")
        self.git("tag", "main", head)
        self.git("tag", "refs/heads/main", head)
        self.git("config", "core.warnAmbiguousRefs", "false")
        args = ("--branch", "refs/heads/topic", "--worktree", self.path)
        before = self.snapshot()
        self.assertIn("ambiguous", self.assess(*args, target="main", status=3)["error"])
        self.assertIn("error", self.assess(*args, target="refs/tags/main", status=3))
        for target in ("refs/heads/main", self.tip, self.git("rev-parse", "--short", self.tip)):
            result = self.assess(*args, target=target)
            self.assertEqual(result["target"]["oid"], self.tip)
            self.assertEqual(result["candidates"][1]["verdict"], "needs-proof")
        self.assertEqual(self.snapshot(), before)

    def test_a_local_branch_can_have_the_same_name_as_a_remote_tracking_branch(self):
        self.git("update-ref", "refs/remotes/origin/main", self.tip)
        args = ("--branch", "refs/heads/topic")
        self.assertEqual(self.assess(*args, target="origin/main")["target"]["ref"], "refs/remotes/origin/main")
        self.git("branch", "origin/main", self.base)
        self.assertIn("ambiguous", self.assess(*args, target="origin/main", status=3)["error"])
        for ref, oid in (("refs/heads/origin/main", self.base), ("refs/remotes/origin/main", self.tip)):
            self.assertEqual(self.assess(*args, target=ref)["target"], {"ref": ref, "oid": oid})

    def test_tags_and_symbolic_refs_cannot_replace_a_missing_branch(self):
        self.git("tag", "gone", self.tip)
        self.git("symbolic-ref", "refs/heads/alias", "refs/tags/gone")
        self.git("branch", "f" * 40)
        for target in ("gone", "alias", "refs/heads/gone", "f" * 40):
            self.assertIn("error", self.assess(target=target, status=3))

    def test_search_uses_the_requested_branch_even_when_a_tag_hides_a_reader(self):
        old = self.leave_old_history()
        self.git("tag", "release", "main")
        self.git("switch", "-qc", "release")
        release = self.commit("read it", job=old)
        args = ("--branch", "refs/heads/topic", "--search")
        self.assertIn("ambiguous", self.assess(*args, "release", status=3)["error"])
        self.assertIn("error", self.assess(*args, "refs/tags/release", status=3))
        for search in ("refs/heads/release", release):
            (row,) = self.assess(*args, search)["named_commits"]
            self.assertEqual((row["revision"], row["path"]), (search, "job"))

    def test_head_is_refused_as_a_target(self):
        for name in ("HEAD", "HEAD^0"):
            error = self.assess(target=name, status=3)["error"]
            self.assertIn("HEAD depends on the checkout", error)
            self.assertNotIn("ambiguous", error)

    def test_an_unusable_target(self):
        self.assertIn("not a commit", self.assess("--branch", "refs/heads/topic", target="gone", status=3)["error"])

    def test_an_overlong_id_cannot_be_truncated_to_a_valid_object(self):
        for length in (41, 64):
            if length > len(self.tip):
                name = self.tip.ljust(length, "0")
                self.assertIn("error", self.assess(target=name, status=3))
                self.assertIn("error", self.assess("--search", name, status=3))
        self.assertEqual(self.assess(target=self.tip.upper())["target"]["oid"], self.tip)


if __name__ == "__main__":
    unittest.main()
