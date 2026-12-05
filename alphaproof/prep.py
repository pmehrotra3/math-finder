"""Turn the downloaded proof datasets into one clean file of (statement, proof) records.

Sources (data/raw/, see README):
  deepseek_prover_v1.jsonl  27.5k Lean 4 proofs of auto-formalized competition problems
  goedel_workbook.parquet   29.7k Lean 4 proofs of Lean Workbook problems
  minif2f_{valid,test}      244 + 244 olympiad problems, no proofs: the out-of-distribution test

Writes data/proofs.jsonl ({id, source, statement, proof, split}) and data/minif2f.jsonl.
`statement` is everything from `theorem` up to and including `:= by`; `proof` is the tactic
script after it, with comments removed. Splits: 'train' and 'test' (3% of the problems,
held out by problem, in-distribution). A training problem whose statement also appears in
miniF2F is dropped, so miniF2F stays unseen.
"""

import hashlib
import json
import re
from pathlib import Path

import pyarrow.parquet as pq

DATA = Path(__file__).parent / "data"
RAW = DATA / "raw"
TEST_FRACTION = 0.03


def modernize(text: str) -> str:
    """Old big-operator syntax `∑ x in s` is `∑ x ∈ s` in current Mathlib."""
    return re.sub(r"([∑∏⋃⋂]\s*[^,∈]*?)\s+in\s+", r"\1 ∈ ", text)


def strip_comments(text: str) -> str:
    text = re.sub(r"/-.*?-/", "", text, flags=re.S)
    text = re.sub(r"--[^\n]*", "", text)
    return "\n".join(line.rstrip() for line in text.splitlines() if line.strip())


def split_theorem(code: str) -> tuple[str, str] | None:
    """'... theorem foo ... := by <proof>' -> (statement up to ':= by', proof)."""
    code = modernize(strip_comments(code))
    start = re.search(r"^(theorem|lemma) ", code, flags=re.M)
    if not start:
        return None
    code = code[start.start():]
    by = re.search(r":=\s*by\b", code)
    if not by:
        return None
    statement = code[: by.start()].rstrip() + " := by"
    proof = code[by.end():].strip("\n")
    if not proof.strip():
        return None
    return statement, dedent(proof)


def dedent(proof: str) -> str:
    lines = proof.splitlines()
    first = lines[0]
    if not first.startswith(" "):  # 'by tac' on one line: put it on its own line
        lines[0] = "  " + first.strip()
    indent = min(len(line) - len(line.lstrip()) for line in lines if line.strip())
    return "\n".join(line[indent:] for line in lines)


def key(statement: str) -> str:
    """Statement with the theorem name and all whitespace removed: for dedup and contamination."""
    body = re.sub(r"^(theorem|lemma)\s+\S+", "", statement)
    body = re.sub(r":=\s*(by|sorry)\s*$", "", body.strip())
    return re.sub(r"\s+", "", body)


def uncomment(statement: str) -> str:
    """The miniF2F source has some statements commented out (they failed on an older Lean)."""
    lines = statement.split("\n")
    if not all(line.startswith("--") for line in lines):
        return statement
    return "\n".join(line[3:] for line in lines if not line.startswith("-- Error"))


def main() -> None:
    records = []
    for line in open(RAW / "deepseek_prover_v1.jsonl"):
        row = json.loads(line)
        parts = split_theorem(row["formal_statement"] + row["formal_proof"])
        if parts:
            records.append({"id": "dsp_" + row["name"], "source": "deepseek", "statement": parts[0], "proof": parts[1]})
    for row in pq.read_table(RAW / "goedel_workbook.parquet").to_pylist():
        parts = split_theorem(row["full_proof"])
        if parts:
            records.append({"id": row["problem_id"], "source": "workbook", "statement": parts[0], "proof": parts[1]})

    minif2f = []
    for split in ("valid", "test"):
        for line in open(RAW / f"minif2f_{split}.jsonl"):
            row = json.loads(line)
            statement = modernize(uncomment(row["formal_statement"].strip()))
            statement = re.sub(r":=\s*(by\s*)?sorry\s*$", "", statement).rstrip() + " := by"
            minif2f.append({"id": row["id"], "split": split, "statement": statement})
    banned = {key(m["statement"]) for m in minif2f}

    seen, kept, contaminated = set(), [], 0
    for r in records:
        k = key(r["statement"])
        if k in banned:
            contaminated += 1
            continue
        if (k, r["proof"]) in seen:
            continue
        seen.add((k, r["proof"]))
        # hold out by problem, so every proof of a test problem is in the test split
        h = int(hashlib.sha1(k.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
        r["split"] = "test" if h < TEST_FRACTION else "train"
        kept.append(r)

    with open(DATA / "proofs.jsonl", "w") as f:
        for r in kept:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    with open(DATA / "minif2f.jsonl", "w") as f:
        for m in minif2f:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")
    n_test = sum(r["split"] == "test" for r in kept)
    print(f"{len(records)} proofs read, {contaminated} dropped as miniF2F overlap, {len(kept)} kept "
          f"({len(kept) - n_test} train, {n_test} test); {len(minif2f)} miniF2F problems")


if __name__ == "__main__":
    main()
