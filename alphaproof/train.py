"""Supervised pretraining: learn the policy and value from human-written proofs.

  .venv-xpu/bin/python train.py --kind ar --name ar1            # AlphaProof-style policy
  .venv-xpu/bin/python train.py --kind diffusion --name diff1   # diffusion policy

Both kinds see the same batches for the same number of updates. Checkpoints and a log go to
runs/<name>/. The RL loop (rl.py) continues from a checkpoint made here.
"""

import argparse
import json
import math
import random
import time
from dataclasses import asdict
from pathlib import Path

import torch

from data import examples_path, pad_batch
from model import Config, Policy

RUNS = Path(__file__).parent / "runs"


def batches(rows: list, size: int, rng: random.Random):
    """Forever: batches of similar-length examples (less padding), in random order.

    A row is (state tokens, action tokens, steps left)."""
    while True:
        order = sorted(range(len(rows)), key=lambda i: len(rows[i][0]) + rng.random() * 40)
        groups = [order[i : i + size] for i in range(0, len(order), size)]
        rng.shuffle(groups)
        for g in groups:
            yield (pad_batch([rows[i][0] for i in g], left=True), pad_batch([rows[i][1] for i in g], left=False),
                   torch.tensor([rows[i][2] for i in g]))


def losses(model: Policy, batch: tuple, device: str) -> tuple[torch.Tensor, torch.Tensor]:
    cond, action, steps_left = (x.to(device) for x in batch)
    with torch.autocast(device, dtype=torch.bfloat16):
        return model.loss(cond, action, steps_left)


@torch.no_grad()
def evaluate(model: Policy, rows: list, device: str, size: int) -> dict:
    model.eval()
    torch.manual_seed(0)  # the diffusion loss is random (mask rate): same draws every evaluation
    policy, value = [], []
    for _, batch in zip(range(20), batches(rows, size, random.Random(0)), strict=False):
        p, v = losses(model, batch, device)
        policy.append(p.item())
        value.append(v.item())
    model.train()
    return {"test_policy": sum(policy) / len(policy), "test_value": sum(value) / len(value)}


def make_optimizer(model: Policy, lr: float) -> torch.optim.Optimizer:
    decay = [p for p in model.parameters() if p.dim() >= 2]
    other = [p for p in model.parameters() if p.dim() < 2]
    return torch.optim.AdamW([{"params": decay, "weight_decay": 0.1}, {"params": other, "weight_decay": 0.0}],
                             lr=lr, betas=(0.9, 0.95))


def update(model: Policy, opt: torch.optim.Optimizer, batch: tuple, device: str, lr: float) -> tuple[float, float]:
    """One gradient step. Returns (policy loss, value loss)."""
    for g in opt.param_groups:
        g["lr"] = lr
    policy, value = losses(model, batch, device)
    opt.zero_grad(set_to_none=True)
    (policy + model.cfg.value_weight * value).backward()
    torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
    opt.step()
    return policy.item(), value.item()


def save(model: Policy, path: Path, **extra) -> None:
    torch.save({"config": asdict(model.cfg), "model": model.state_dict(), **extra}, path)


def load(path: Path, device: str) -> Policy:
    ckpt = torch.load(path, map_location="cpu")
    model = Policy(Config(**ckpt["config"]))
    model.load_state_dict(ckpt["model"])
    return model.to(device)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--kind", choices=["diffusion", "ar"], required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--chunk", type=int, default=1, help="tactic steps per action (1 = AlphaProof)")
    p.add_argument("--steps", type=int, default=20000)
    p.add_argument("--batch", type=int, default=64)
    p.add_argument("--lr", type=float, default=6e-4)
    p.add_argument("--dim", type=int, default=512)
    p.add_argument("--layers", type=int, default=8)
    p.add_argument("--device", default="xpu")
    p.add_argument("--seed", type=int, default=0)
    args = p.parse_args()

    torch.manual_seed(args.seed)
    cfg = Config(kind=args.kind, dim=args.dim, layers=args.layers, heads=args.dim // 64)
    out = RUNS / args.name
    out.mkdir(parents=True, exist_ok=True)
    (out / "config.json").write_text(json.dumps({"config": asdict(cfg), "args": vars(args)}, indent=2))

    train_rows = torch.load(examples_path("train", args.chunk))
    test_rows = torch.load(examples_path("test", args.chunk))
    model = Policy(cfg).to(args.device)
    print(f"{sum(p.numel() for p in model.parameters()) / 1e6:.1f}M parameters, {len(train_rows)} examples", flush=True)
    opt = make_optimizer(model, args.lr)
    warmup = 500

    def lr_at(step: int) -> float:
        if step < warmup:
            return args.lr * step / warmup
        return args.lr * (0.1 + 0.9 * 0.5 * (1 + math.cos(math.pi * (step - warmup) / (args.steps - warmup))))

    stream = batches(train_rows, args.batch, random.Random(args.seed))
    log = open(out / "log.jsonl", "a")
    start, policy_sum, value_sum = time.time(), 0.0, 0.0
    for step in range(1, args.steps + 1):
        policy, value = update(model, opt, next(stream), args.device, lr_at(step))
        policy_sum += policy
        value_sum += value
        if step % 100 == 0:
            entry = {"step": step, "policy": policy_sum / 100, "value": value_sum / 100}
            entry["sec"] = round(time.time() - start)
            policy_sum = value_sum = 0.0
            if step % 1000 == 0 or step == args.steps:
                entry.update(evaluate(model, test_rows, args.device, args.batch))
                save(model, out / "model.pt", step=step, chunk=args.chunk)
            log.write(json.dumps(entry) + "\n")
            log.flush()
            print(entry, flush=True)


if __name__ == "__main__":
    main()
