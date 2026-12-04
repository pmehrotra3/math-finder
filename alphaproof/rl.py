"""AlphaProof's main RL loop, small: search for proofs, learn from the ones found, repeat.

  .venv-xpu/bin/python rl.py --init runs/ar1/model.pt --name ar1_rl

One iteration:
  1. the matchmaker picks theorems (training statements; their human proofs are never shown here)
  2. actors run the tree search on them with the current network
  3. every proof Lean accepts gives (state, tactic, steps left) transitions for the replay buffer
  4. the network trains on the buffer, mixed with the supervised examples

Like the pseudocode, the matchmaker prefers theorems that are still interesting: one proved
several times in a row is rarely picked again, one never proved after many tries less often.

Different from the pseudocode: one machine alternates acting and learning instead of thousands
of actors beside a learner; no disproving; and the buffer is mixed with the supervised data
(our buffer is tiny, and alone it would make the network forget).

State is kept in runs/<name>/ (model.pt, buffer.jsonl, stats.json, log.jsonl), so it can be
stopped and resumed.
"""

import argparse
import json
import random
import time
from pathlib import Path

import torch

from data import DATA, encode_chunk, encode_state, examples_path, load_tokenizer
from search import Network, SearchConfig, play_many
from train import RUNS, batches, load, make_optimizer, save, update

TRUST = 4  # attempts before the matchmaker believes a theorem's record
PROVED_WEIGHT = 0.02  # proved on each of the last TRUST attempts
UNDECIDED_WEIGHT = 0.3  # never proved in TRUST or more attempts


def weight(attempts: list[bool]) -> float:
    if len(attempts) < TRUST:
        return 1.0
    if not any(attempts):
        return UNDECIDED_WEIGHT
    if all(attempts[-TRUST:]):
        return PROVED_WEIGHT
    return 1.0


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--init", required=True, help="checkpoint from train.py (or a previous rl run)")
    p.add_argument("--name", required=True)
    p.add_argument("--iterations", type=int, default=20)
    p.add_argument("--games", type=int, default=200, help="theorems attempted per iteration")
    p.add_argument("--simulations", type=int, default=32)
    p.add_argument("--train-steps", type=int, default=300, help="gradient steps per iteration")
    p.add_argument("--batch", type=int, default=64)
    p.add_argument("--lr", type=float, default=1e-4)
    p.add_argument("--workers", type=int, default=3, help="actor threads, one Lean each (~8 GB)")
    p.add_argument("--device", default="xpu")
    p.add_argument("--seed", type=int, default=0)
    args = p.parse_args()

    out = RUNS / args.name
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)
    init = out / "model.pt" if (out / "model.pt").exists() else Path(args.init)
    chunk = torch.load(init, map_location="cpu").get("chunk", 1)
    model = load(init, args.device)
    opt = make_optimizer(model, args.lr)
    tok = load_tokenizer()
    cfg = SearchConfig(simulations=args.simulations)

    theorems = {}
    for line in open(DATA / "proofs.jsonl"):
        r = json.loads(line)
        if r["split"] == "train":
            theorems.setdefault(r["statement"], r["id"])
    statements = list(theorems)
    stats_path, buffer_path = out / "stats.json", out / "buffer.jsonl"
    stats: dict[str, list[bool]] = json.loads(stats_path.read_text()) if stats_path.exists() else {}
    buffer = [json.loads(line) for line in open(buffer_path)] if buffer_path.exists() else []
    supervised = torch.load(examples_path("train", chunk))
    log = open(out / "log.jsonl", "a")
    done = sum(1 for _ in open(out / "log.jsonl"))

    for iteration in range(done + 1, args.iterations + 1):
        start = time.time()
        # 1-2. act
        picked = rng.choices(statements, [weight(stats.get(theorems[s], [])) for s in statements], k=args.games)
        picked = list(dict.fromkeys(picked))
        games = play_many(picked, Network(model, args.device), cfg, args.workers)
        # 3. remember
        with open(buffer_path, "a") as f:
            for game in games:
                stats.setdefault(theorems[game.statement], []).append(game.proved)
                for state, action, steps_left in game.transitions:
                    row = {"state": state, "action": action, "steps_left": steps_left, "iteration": iteration}
                    buffer.append(row)
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
        stats_path.write_text(json.dumps(stats))
        proved = sum(g.proved for g in games)
        # 4. learn
        rows = []
        for row in buffer:
            action = encode_chunk(tok, row["action"], model.cfg, chunk=len(row["action"]))
            if action is not None:
                rows.append((encode_state(tok, row["state"], model.cfg), action, row["steps_left"]))
        model.train()
        policy = value = 0.0
        if rows:
            found = batches(rows, args.batch, rng)
            human = batches(supervised, args.batch, rng)
            for step in range(args.train_steps):
                policy, value = update(model, opt, next(found if step % 2 == 0 else human), args.device, args.lr)
        save(model, out / "model.pt", iteration=iteration, chunk=chunk)
        entry = {"iteration": iteration, "games": len(games), "proved": proved, "rate": round(proved / len(games), 3),
                 "ever_proved": sum(any(a) for a in stats.values()), "attempted": len(stats), "buffer": len(buffer),
                 "policy": round(policy, 3), "value": round(value, 3), "sec": round(time.time() - start)}
        log.write(json.dumps(entry) + "\n")
        log.flush()
        print(entry, flush=True)


if __name__ == "__main__":
    main()
