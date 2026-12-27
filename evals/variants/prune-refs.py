# ruff: noqa: F821 - conditions.py supplies Replace and Move
"""Keep the decision to hold in the main skill, with the local deletion procedure available on demand."""

SKILL = "prune"
WHY = "Only local branch removals need the guarded helper procedure. Authority and stop rules always load."
GUIDE = "prune/references/local-deletion.md"
EDITS = [
    Move(
        "prune/SKILL.md",
        start="### Guarded local deletion",
        end="## Report",
        to=GUIDE,
        title="Deleting local branches",
        pointer="""### Guarded local deletion

Skip this guide for read-only inventories and removals limited to worktrees or remote branches. For authorized local branch deletion, read the [procedure](references/local-deletion.md) in this trusted installation before deciding whether to proceed. Hold if it is missing or unverifiable. Require all shared checks, the verified helper and exclusive control through verification, except as follows.

#### Branches the user named

Only for standalone local branches the user explicitly named or approved individually may the procedure allow a race. Categories, patterns, agent selections and delivery cleanup never qualify. Hold on activity, drift or incomplete visibility. Follow the procedure for checks before and after removal, immediate recovery and disclosure of remaining risks.""",
    ),
    Replace(GUIDE, "[helper](scripts/delete_local.py)", "[helper](../scripts/delete_local.py)"),
]
