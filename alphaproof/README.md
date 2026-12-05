# A small AlphaProof

A reimplementation of the core of AlphaProof ([Nature, 2025](https://www.nature.com/articles/s41586-025-09833-y))
that trains on one machine: a network that proposes Lean tactics and estimates how far a goal is
from being proved, a tree search that uses it with Lean in the loop, and an RL loop that learns
from the proofs the search finds. It follows the official pseudocode, kept in
[ref/alphaproof_pseudocode.py](ref/alphaproof_pseudocode.py).

It is also a testbed for one question: does a **diffusion** policy work better than the usual
autoregressive one? The same network can be trained either way
([Diffusion-Proof](https://arxiv.org/abs/2606.19315) found diffusion ahead for whole-proof
writing, without search or RL; here it sits inside both).

Status: every part runs end to end. First results for pretraining are in; RL results are not yet;
numbers go in [Results](#results) as they come.

## How it works

| Part | File | What it does |
|---|---|---|
| Data | [prep.py](prep.py), [trace.py](trace.py), [data.py](data.py) | 56k human Lean proofs are replayed (48k replay on current Mathlib; the rest use renamed lemmas) in Lean to record the goal state before every tactic step. That gives (state, tactic, steps left) examples. |
| Lean | [leanenv.py](leanenv.py) | Lean as an environment: open a theorem, run one tactic from a state, check a whole proof. |
| Network | [model.py](model.py) | A transformer. Policy: state in, tactic out. Value: state in, distribution over "steps left". |
| Pretraining | [train.py](train.py) | Supervised learning on the human proofs. |
| Search | [search.py](search.py) | AlphaProof's Monte Carlo tree search: UCB selection, progressive sampling, reward −1 per step. |
| RL | [rl.py](rl.py) | Search for proofs of training theorems, add the proofs found to a replay buffer, train, repeat. A matchmaker picks which theorems are worth trying. |
| Evaluation | [evaluate.py](evaluate.py) | Solve rate on held-out theorems and on miniF2F. |

A proof only counts after Lean has checked the whole proof again, with `sorry` and extra axioms forbidden.

### The two policies

- `--kind ar`: the tactic is written token by token, left to right. This is AlphaProof's policy.
- `--kind diffusion`: masked diffusion. The tactic starts as a row of `[MASK]` tokens and is
  filled in over 12 denoising steps, most confident tokens first, so all of it is decided together.

Both use the same network size, data and number of updates, so their solve rates can be compared.

With `--chunk k` an action is up to `k` tactic steps instead of one. The steps are run in Lean
one by one and the search keeps the part Lean accepted (as in Diffusion Policy for robots:
predict a chunk, execute, look again).

## What is different from AlphaProof

| AlphaProof | Here |
|---|---|
| ~80M auto-formalized problems, thousands of actors | 56k problems with known proofs, one machine |
| Several goals after a tactic become an AND node, each goal searched on its own | The goals stay together in one state |
| Proving and disproving | Proving only |
| Thousands of simulations per theorem | Tens; exploration constants adjusted for that (see [search.py](search.py)) |
| RL trains on the replay buffer only | Buffer mixed half and half with the human proofs |
| Test-time RL on generated variants of a hard problem | Not built yet |

Not built yet either: Diffusion-Proof's correction step (mask a failed part of a proof and
fill it in again with the rest as context).

## Run it

Needs the Lean project in [../lean](../lean) built (Lean 4 + Mathlib, see the main README) and a GPU
PyTorch works with. Commands below use an Intel GPU (`xpu`, the default); pass `--device cuda` otherwise.

```bash
uv venv -p 3.13 .venv-xpu
uv pip install -p .venv-xpu/bin/python torch --index-url https://download.pytorch.org/whl/xpu
uv pip install -p .venv-xpu/bin/python numpy pyarrow tokenizers tqdm pytest
PY=.venv-xpu/bin/python

# data: download into data/raw/ (see below), then
$PY prep.py                      # clean, split, remove miniF2F overlap
$PY trace.py --workers 4         # replay in Lean, ~1 hour, ~8 GB RAM per worker
$PY data.py --chunk 1            # tokenizer + training examples

$PY train.py --kind ar --name ar                       # pretrain (add --dim 384 --layers 6 on a small GPU)
$PY evaluate.py runs/ar/model.pt --set test --limit 200
$PY rl.py --init runs/ar/model.pt --name ar_rl       # RL
$PY evaluate.py runs/ar_rl/model.pt --set minif2f-valid

$PY -m pytest -q test_alphaproof.py                    # tests, no Lean or GPU needed

./run_all.sh                    # or: everything above after data.py, for both policies
```

Data files for `data/raw/`:

| File | From |
|---|---|
| `deepseek_prover_v1.jsonl` | `dataset.jsonl` of [deepseek-ai/DeepSeek-Prover-V1](https://huggingface.co/datasets/deepseek-ai/DeepSeek-Prover-V1) |
| `goedel_workbook.parquet` | [Goedel-LM/Lean-workbook-proofs](https://huggingface.co/datasets/Goedel-LM/Lean-workbook-proofs) |
| `minif2f_valid.jsonl`, `minif2f_test.jsonl` | [cat-searcher/minif2f-lean4](https://huggingface.co/datasets/cat-searcher/minif2f-lean4) |

## Evaluation sets

- `test`: 3% of the training sources' problems, held out by problem. Same kind of problem as training.
- `minif2f-valid`, `minif2f-test`: 244 olympiad-level problems each, from a different source.
  Training problems with the same statement as a miniF2F problem are removed.

## Results

Pretraining only (no RL yet). 14M parameters (`--dim 384 --layers 6`), 15,000 updates, about
4.5 hours each on an Intel integrated GPU. Search: 64 simulations, 8 tactics sampled per expansion.

| Policy | Held-out `test` (200 problems) | miniF2F-valid (244) |
|---|---|---|
| Autoregressive | 167 (83.5%) | 119 (48.8%) |
| Diffusion | 111 (55.5%) | 77 (31.6%) |

- Every miniF2F proof counted was also compiled on its own with plain `lake env lean`, outside
  the checker used during search.
- Diffusion proved one miniF2F problem that autoregressive missed in the main run; autoregressive
  proved 43 that diffusion missed. Diffusion's proofs are mostly one step (49 of 75); autoregressive finds
  proofs up to 20 steps. So in this setting (one tactic per action, small model) the diffusion
  policy is clearly worse.
- 2 of the 244 miniF2F-valid statements do not compile on current Mathlib and count as failures.
- One seed each; a sampled 200 of the 1,455 held-out problems.

## Related work

- [nanoproof](https://github.com/Kripner/nanoproof): an open AlphaProof-style prover at larger scale
  (pretraining on 20B tokens, multi-GPU RL; 52.7% on miniF2F-valid). Autoregressive only.
- [Diffusion-Proof](https://arxiv.org/abs/2606.19315): diffusion language models for whole-proof
  generation and correction; no search, no RL.
