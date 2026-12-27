# ruff: noqa: F821 - conditions.py supplies Replace and Move
"""Changes one thing: who repairs a candidate. Everything else about coordinate stays as it is.

It preserves the default proof request. Better instructions would otherwise pass for a better choice of worker.
"""

SKILL = "coordinate"
WHY = "The worker that wrote a candidate repairs it, instead of a fresh fixer each round."
EDITS = [
    Replace(
        "coordinate/SKILL.md",
        "Use a fresh worker for implementation and a fresh fixer for each repair round.",
        "Use a fresh worker for implementation. Return each repair round to that same worker while it is still "
        "available. Start a fresh fixer only when the worker is gone. It counts in the pool for as long as "
        "you keep it. A worker or fixer never reviews any item in the run.",
    ),
    Replace(
        "coordinate/SKILL.md",
        "Release each worker at handoff, including when the item moves to CI. Give its slot to the next eligible task immediately.",
        "Release finished agents and refill slots immediately. A worker whose candidate awaits its review isn't "
        "finished. Keep it unless its slot is needed for that review.",
    ),
]
