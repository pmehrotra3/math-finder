"""Tokenizer and training examples.

An example is (state, action, steps left): a Lean goal state from a replayed proof, the next
tactic step(s) of that proof, and how many steps remained (the value target).

`--chunk 1` (AlphaProof): an action is one tactic step.
`--chunk k`: an action is up to k next steps that fit the action slot. At proving time the steps
of a sampled chunk are run in Lean one by one, and from any state reached we sample again
(receding horizon, as in Diffusion Policy).

  .venv-xpu/bin/python data.py --chunk 1   # trains the tokenizer, writes data/examples_{train,test}_c1.pt
"""

import json
from pathlib import Path

import torch
from tokenizers import Tokenizer, decoders, models, pre_tokenizers, trainers

from model import BOS, EOS, PAD, SEP, SPECIALS, STEP, Config

DATA = Path(__file__).parent / "data"
TOKENIZER = DATA / "tokenizer.json"


def load_tokenizer() -> Tokenizer:
    return Tokenizer.from_file(str(TOKENIZER))


def train_tokenizer(vocab: int) -> Tokenizer:
    texts = []
    for line in open(DATA / "proofs.jsonl"):
        r = json.loads(line)
        if r["split"] == "train":
            texts += [r["statement"], r["proof"]]
    tok = Tokenizer(models.BPE())
    tok.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False)
    tok.decoder = decoders.ByteLevel()
    tok.train_from_iterator(texts, trainers.BpeTrainer(
        vocab_size=vocab, special_tokens=SPECIALS, initial_alphabet=pre_tokenizers.ByteLevel.alphabet()))
    tok.save(str(TOKENIZER))
    return tok


def encode_state(tok: Tokenizer, state: str, cfg: Config) -> list[int]:
    """[BOS] state [SEP], keeping the end of a long state (the goal is last)."""
    ids = tok.encode(state).ids[-(cfg.cond_len - 2) :]
    return [BOS, *ids, SEP]


def encode_chunk(tok: Tokenizer, steps: list[str], cfg: Config, chunk: int = 1) -> list[int] | None:
    """Up to `chunk` whole steps that fit in the slot, joined by [STEP], then [EOS]. None if even one doesn't fit."""
    ids: list[int] = []
    for i, step in enumerate(steps[:chunk]):
        more = ([STEP] if i else []) + tok.encode(step).ids
        if len(ids) + len(more) + 1 > cfg.action_len:
            break
        ids += more
    return [*ids, EOS] if ids else None


def decode_chunk(tok: Tokenizer, ids: list[int]) -> list[str]:
    steps, current = [], []
    for i in [*ids, STEP]:
        if i == STEP:
            text = tok.decode(current).strip("\n")
            if text.strip():
                steps.append(text)
            current = []
        elif i >= len(SPECIALS):
            current.append(i)
    return steps


def pad_batch(rows: list[list[int]], left: bool) -> torch.Tensor:
    width = max(len(r) for r in rows)
    out = torch.full((len(rows), width), PAD, dtype=torch.long)
    for i, r in enumerate(rows):
        if left:
            out[i, width - len(r) :] = torch.tensor(r)
        else:
            out[i, : len(r)] = torch.tensor(r)
    return out


def examples_path(split: str, chunk: int) -> Path:
    return DATA / f"examples_{split}_c{chunk}.pt"


def build(cfg: Config, chunk: int) -> None:
    tok = load_tokenizer() if TOKENIZER.exists() else train_tokenizer(cfg.vocab)
    examples = {"train": [], "test": []}
    proofs = {"train": 0, "test": 0}
    for path in sorted((DATA / "traces").glob("shard_*.jsonl")):
        for line in open(path):
            r = json.loads(line)
            if not r["ok"]:
                continue
            proofs[r["split"]] += 1
            tactics = [s["tactic"] for s in r["steps"]]
            for i, s in enumerate(r["steps"]):
                action = encode_chunk(tok, tactics[i:], cfg, chunk)
                if action is not None:
                    examples[r["split"]].append((encode_state(tok, s["state"], cfg), action, len(tactics) - i))
    for split, rows in examples.items():
        torch.save(rows, examples_path(split, chunk))
        print(f"{split}: {proofs[split]} proofs, {len(rows)} (state, action, steps left) examples")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--chunk", type=int, default=1, help="tactic steps per action (1 = AlphaProof)")
    build(Config(), parser.parse_args().chunk)
