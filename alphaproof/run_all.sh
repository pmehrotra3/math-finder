#!/bin/bash
# The whole experiment, one after the other: pretrain both policies, then evaluate each.
# Sized for one small GPU (14M parameters, about 3.5 hours per training run on an Intel iGPU).
set -x
cd "$(dirname "$0")"
PY=.venv-xpu/bin/python
SIZE="--dim 384 --layers 6 --steps 15000"
for kind in ar diffusion; do
  [ -f runs/$kind/done ] || { $PY train.py --kind $kind --name $kind $SIZE && touch runs/$kind/done; }
  [ -f runs/$kind/eval_test_64.json ] || $PY evaluate.py runs/$kind/model.pt --set test --limit 200
done
for kind in ar diffusion; do
  [ -f runs/$kind/eval_minif2f-valid_64.json ] || $PY evaluate.py runs/$kind/model.pt --set minif2f-valid
done
# RL from the better pretrained policy, then the same evaluation again
$PY rl.py --init runs/ar/model.pt --name ar_rl
[ -f runs/ar_rl/eval_minif2f-valid_64.json ] || $PY evaluate.py runs/ar_rl/model.pt --set minif2f-valid
[ -f runs/ar_rl/eval_test_64.json ] || $PY evaluate.py runs/ar_rl/model.pt --set test --limit 200
