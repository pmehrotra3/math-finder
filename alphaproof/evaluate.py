"""How many held-out theorems does a checkpoint prove?

  .venv-xpu/bin/python evaluate.py runs/ar1/model.pt --set test --limit 200
  .venv-xpu/bin/python evaluate.py runs/ar1/model.pt --set minif2f-valid

Sets: `test` = held-out problems from the training sources (in-distribution);
`minif2f-valid` / `minif2f-test` = olympiad problems from another source (out-of-distribution).
Every proof counted has passed Lean's check of the whole proof. Results are written next to the
checkpoint as eval_<set>_<simulations>.json, proofs included.
"""

import argparse
import json
import random
import time
from pathlib import Path

from data import DATA
from search import Network, SearchConfig, play_many
from train import load


def load_set(name: str) -> list[dict]:
    if name == "test":
        seen, rows = set(), []
        for line in open(DATA / "proofs.jsonl"):
            r = json.loads(line)
            if r["split"] == "test" and r["statement"] not in seen:
                seen.add(r["statement"])
                rows.append({"id": r["id"], "statement": r["statement"]})
        return rows
    split = name.removeprefix("minif2f-")
    return [r for r in map(json.loads, open(DATA / "minif2f.jsonl")) if r["split"] == split]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("checkpoint")
    p.add_argument("--set", default="test", choices=["test", "minif2f-valid", "minif2f-test"])
    p.add_argument("--limit", type=int, default=None, help="evaluate a random subset of this size (fixed seed)")
    p.add_argument("--simulations", type=int, default=64)
    p.add_argument("--samples", type=int, default=8)
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--device", default="xpu")
    args = p.parse_args()

    problems = load_set(args.set)
    if args.limit:
        problems = random.Random(0).sample(problems, min(args.limit, len(problems)))
    network = Network(load(Path(args.checkpoint), args.device), args.device)
    cfg = SearchConfig(simulations=args.simulations, samples=args.samples)
    start = time.time()
    count = {"done": 0, "proved": 0}

    def on_game(game) -> None:
        count["done"] += 1
        count["proved"] += game.proved
        if count["done"] % 10 == 0:
            elapsed = time.time() - start
            print(f"{count['done']}/{len(problems)} done, {count['proved']} proved, {elapsed:.0f}s", flush=True)

    games = play_many([r["statement"] for r in problems], network, cfg, args.workers, on_game)
    proved = sum(g.proved for g in games)
    result = {
        "checkpoint": args.checkpoint, "set": args.set, "problems": len(problems), "proved": proved,
        "rate": proved / len(problems), "simulations": args.simulations, "samples": args.samples,
        "seconds": round(time.time() - start),
        "games": [{"id": r["id"], "proved": g.proved, "simulations": g.simulations, "proof": g.proof, "error": g.error}
                  for r, g in zip(problems, games, strict=True)],
    }
    out = Path(args.checkpoint).parent / f"eval_{args.set}_{args.simulations}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1))
    print(f"{args.set}: proved {proved}/{len(problems)} = {100 * result['rate']:.1f}%  ({out})")


if __name__ == "__main__":
    main()
