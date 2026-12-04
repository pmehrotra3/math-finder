"""Replay every proof in data/proofs.jsonl through our Lean and record its states.

Writes data/traces/shard_<i>.jsonl, one line per proof:
  {id, split, ok, error, steps: [{state, tactic}]}
`state` is the list of open goals before the step. Proofs written for older Mathlib versions
may fail here; those are kept with ok=false (and are not trained on). Resumable: rerun and it
skips proofs already traced.

  .venv-xpu/bin/python trace.py --workers 4
"""

import argparse
import json
import multiprocessing as mp
import time
from pathlib import Path

DATA = Path(__file__).parent / "data"
OUT = DATA / "traces"


def work(shard: int, workers: int, limit: int | None) -> None:
    from leanenv import Lean

    path = OUT / f"shard_{shard}.jsonl"
    done = set()
    if path.exists():
        done = {json.loads(line)["id"] for line in open(path)}
    rows = [json.loads(line) for line in open(DATA / "proofs.jsonl")]
    rows = [r for i, r in enumerate(rows) if i % workers == shard][:limit]
    lean = Lean()
    start, n = time.time(), 0
    with open(path, "a") as out:
        for r in rows:
            if r["id"] in done:
                continue
            result = lean.trace(r["statement"], r["proof"])
            out.write(json.dumps({"id": r["id"], "split": r["split"], "ok": result.ok, "error": result.error,
                                  "steps": result.steps}, ensure_ascii=False) + "\n")
            out.flush()
            n += 1
            if n % 200 == 0:
                print(f"shard {shard}: {n} traced, {n / (time.time() - start):.2f}/s", flush=True)
    lean.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int, default=None, help="proofs per worker (for a quick test)")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    procs = [mp.Process(target=work, args=(i, args.workers, args.limit)) for i in range(args.workers)]
    for p in procs:
        p.start()
    for p in procs:
        p.join()


if __name__ == "__main__":
    main()
