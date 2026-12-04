"""Lean as the environment: replay a proof to record its states, or step through one tactic at a time.

Built on Math Finder's REPL (src/mathfinder/lean/repl.py), which loads Mathlib once per process.
On top of Math Finder's header we open Rat and allow auto-bound implicits, as the datasets assume.

A proof here is a tactic script at column 0. A *step* is one top-level tactic: a line at
column 0 together with the indented lines under it (e.g. `have h : p := by` and its proof).
"""

import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mathfinder.lean.repl import Repl  # noqa: E402

PRELUDE = "open Rat\nset_option autoImplicit true\nset_option maxHeartbeats 400000"
FORBIDDEN = ("sorry", "admit", "native_decide", "axiom")


def indent(text: str, spaces: int = 2) -> str:
    return "\n".join(" " * spaces + line if line else line for line in text.splitlines())


def split_steps(proof: str) -> list[tuple[int, str]]:
    """The top-level steps of a proof: (0-based line where the step starts, its text)."""
    steps: list[tuple[int, list[str]]] = []
    for i, line in enumerate(proof.splitlines()):
        if not line.strip():
            continue
        continues = line[0] == " " or line.startswith(("<;>", "|", ")", "]", "⟩"))
        if not continues or not steps:
            steps.append((i, [line]))
        else:
            steps[-1][1].append(line)
    return [(i, "\n".join(lines)) for i, lines in steps]


def state_text(goals: list[str]) -> str:
    """Several open goals as one text, the way Lean prints them."""
    return "no goals" if not goals else "\n\n".join(goals)


@dataclass
class Trace:
    ok: bool  # the whole proof is accepted (no errors, no sorry)
    steps: list[dict] = field(default_factory=list)  # [{"state", "tactic"}]
    error: str = ""


@dataclass
class StepResult:
    error: str = ""  # Lean rejected the tactic
    goals: list[str] = field(default_factory=list)
    proof_state: int | None = None

    @property
    def solved(self) -> bool:
        return not self.error and not self.goals


class Lean:
    """One Lean process. Not thread-safe: use one per worker."""

    def __init__(self, recycle_every: int = 400) -> None:
        self.recycle_every = recycle_every
        self.repl: Repl | None = None
        self.uses = 0

    def _ready(self, fresh_ok: bool = True) -> Repl:
        """The running Lean. It is replaced by a fresh one now and then (it only grows), but only
        when `fresh_ok`: proof states from `start`/`step` die with the process that made them."""
        stale = fresh_ok and self.uses >= self.recycle_every
        if self.repl is None or stale or self.repl.proc.poll() is not None:
            self.close()
            self.repl = Repl()
            reply = self.repl.send({"cmd": PRELUDE, "env": self.repl.env}, 120)
            self.env = reply["env"]
            self.uses = 0
        self.uses += 1
        return self.repl

    def _send(self, command: dict, timeout: float) -> dict | None:
        repl = self._ready(fresh_ok=False)
        reply = repl.send(command, timeout)
        if reply is None:  # timed out or crashed: its state is unknown, start a fresh one next time
            self.close()
        return reply

    def close(self) -> None:
        if self.repl is not None:
            self.repl.close()
            self.repl = None

    # --- whole proofs ---

    def trace(self, statement: str, proof: str, timeout: float = 30) -> Trace:
        """Check a whole proof and record the goal state before each top-level step."""
        if any(word in proof for word in FORBIDDEN):
            return Trace(False, error="forbidden word")
        code = statement + "\n" + indent(proof)
        self._ready()
        reply = self._send({"cmd": code, "env": self.env, "allTactics": True}, timeout)
        if reply is None:
            return Trace(False, error="timeout")
        errors = [m["data"] for m in reply.get("messages", []) if m["severity"] == "error"]
        if "message" in reply:
            errors.append(reply["message"])
        if errors or reply.get("sorries"):
            return Trace(False, error=(errors or ["sorry"])[0][:500])
        offset = statement.count("\n") + 2  # 1-based line of the proof's first line
        starts = {}
        for tac in reply.get("tactics", []):
            pos = (tac["pos"]["line"], tac["pos"]["column"])
            # several tactics can start at the same place (`a <;> b` starts where `a` does): keep the outermost
            if pos not in starts or len(tac["tactic"]) > len(starts[pos]["tactic"]):
                starts[pos] = tac
        steps = []
        for line, text in split_steps(proof):
            tac = starts.get((line + offset, 2))
            if tac is None:
                return Trace(False, error=f"no tactic info for step at line {line}")
            steps.append({"state": tac["goals"], "tactic": text})
        return Trace(True, steps)

    def check(self, statement: str, proof: str, timeout: float = 60) -> tuple[bool, str]:
        """Is this a complete proof? (ok, first error)"""
        result = self.trace(statement, proof, timeout)
        return result.ok, result.error

    # --- one step at a time ---

    def start(self, statement: str, timeout: float = 60) -> StepResult:
        """Open a theorem for stepping: its initial goal and proof state."""
        self._ready()
        reply = self._send({"cmd": statement + " sorry", "env": self.env}, timeout)
        if reply is None:
            return StepResult("timeout")
        errors = [m["data"] for m in reply.get("messages", []) if m["severity"] == "error"]
        if errors or not reply.get("sorries"):
            return StepResult((errors or ["statement did not elaborate"])[0][:500])
        sorry = reply["sorries"][0]
        return StepResult(goals=[sorry["goal"]], proof_state=sorry["proofState"])

    @property
    def alive(self) -> bool:
        """False after a timeout or crash: every proof state handed out so far is gone."""
        return self.repl is not None and self.repl.proc.poll() is None

    def step(self, proof_state: int, tactic: str, timeout: float = 10) -> StepResult:
        """Run one top-level tactic from a proof state."""
        if any(word in tactic for word in FORBIDDEN):
            return StepResult("forbidden word")
        if not self.alive:
            return StepResult("lean restarted")
        reply = self._send({"tactic": tactic, "proofState": proof_state}, timeout)
        if reply is None:
            return StepResult("timeout")
        if "message" in reply:
            return StepResult(reply["message"].removeprefix("Lean error:\n")[:500])
        errors = [m["data"] for m in reply.get("messages", []) if m["severity"] == "error"]
        if errors:
            return StepResult(errors[0][:500])
        if "sorry" in str(reply.get("proofStatus", "")).lower() and "Incomplete" not in reply.get("proofStatus", ""):
            return StepResult("uses sorry")
        return StepResult(goals=reply.get("goals", []), proof_state=reply.get("proofState"))
