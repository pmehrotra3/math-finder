"""Tests that need no Lean and no GPU:  .venv-xpu/bin/python -m pytest -q test_alphaproof.py"""

import math

import torch

from leanenv import split_steps, state_text
from model import EOS, PAD, Config, Policy
from prep import key, modernize, split_theorem
from rl import PROVED_WEIGHT, UNDECIDED_WEIGHT, weight
from search import Node, SearchConfig, backpropagate, extract, progressive_sample, ucb_score


def test_split_theorem_and_key():
    statement, proof = split_theorem("/- doc -/\ntheorem foo (x : ℕ) : x = x := by\n  -- easy\n  rfl\n")
    assert statement == "theorem foo (x : ℕ) : x = x := by"
    assert proof == "rfl"
    assert key(statement) == key("theorem bar (x : ℕ) :\n  x = x := sorry")


def test_modernize_big_operators():
    assert modernize("∑ k in Finset.range n, k") == "∑ k ∈ Finset.range n, k"
    assert modernize("x in y") == "x in y"


def test_split_steps_keeps_blocks_together():
    proof = "have h : x = 1 := by\n  linarith\nconstructor\n<;> simp\nomega"
    steps = ["have h : x = 1 := by\n  linarith", "constructor\n<;> simp", "omega"]
    assert [text for _, text in split_steps(proof)] == steps
    assert [line for line, _ in split_steps(proof)] == [0, 2, 4]


def test_state_text():
    assert state_text([]) == "no goals"
    assert state_text(["a", "b"]) == "a\n\nb"


def small(kind: str) -> Policy:
    torch.manual_seed(0)
    return Policy(Config(kind=kind, vocab=64, dim=64, layers=2, heads=2, action_len=12)).eval()


def batch():
    cond = torch.randint(6, 64, (3, 9))
    cond[0, :4] = PAD
    action = torch.randint(6, 64, (3, 6))
    action[:, -1] = EOS
    return cond, action, torch.tensor([1, 3, 500])


def test_losses_are_finite_and_trainable():
    for kind in ("ar", "diffusion"):
        model = small(kind)
        policy, value = model.loss(*batch())
        assert math.isfinite(policy.item()) and math.isfinite(value.item())
        (policy + value).backward()
        assert all(p.grad is not None for p in model.blocks.parameters())


def test_value_depends_on_the_state_only():
    """Changing the action must not change the value read at the end of the state."""
    cond, action, _ = batch()
    for kind in ("ar", "diffusion"):
        model = small(kind)
        c = cond.shape[1]
        other = torch.randint(6, 64, action.shape)
        v1 = model.value_logits(model.hidden(torch.cat([cond, action], 1), c), c)
        v2 = model.value_logits(model.hidden(torch.cat([cond, other], 1), c), c)
        assert torch.allclose(v1, v2, atol=1e-5)


def test_padding_does_not_change_the_result():
    cond, _, _ = batch()
    for kind in ("ar", "diffusion"):
        model = small(kind)
        row = cond[1:2]
        padded = torch.cat([torch.full((1, 5), PAD), row], 1)
        v1 = model.value_logits(model.hidden(row, row.shape[1]), row.shape[1])
        v2 = model.value_logits(model.hidden(padded, padded.shape[1]), padded.shape[1])
        assert torch.allclose(v1, v2, atol=1e-4)


def test_sample_shapes():
    cond, _, _ = batch()
    for kind in ("ar", "diffusion"):
        rows, logps, value = small(kind).sample(cond[1:2], 4, steps=4)
        assert len(rows) == len(logps) == 4
        assert all(len(r) <= 12 and EOS not in r for r in rows)
        assert all(lp <= 0 for lp in logps) and value <= 0


def tree():
    """root -a-> A -b-> solved ; root -c-> C (stuck)"""
    root = Node([], "root", 1.0, 0, terminal=False)
    a = Node(["a"], "A", 1.0, 1, terminal=False)
    c = Node(["c"], "C", 1.0, 2, terminal=False)
    done = Node(["b1", "b2"], "no goals", 1.0, 3, terminal=True)
    root.children = {"a": a, "c": c}
    a.children = {"b": done}
    return root, a, c, done


def test_backpropagate_marks_the_proof_and_counts_steps():
    cfg = SearchConfig()
    root, a, c, done = tree()
    a.is_optimal = True  # set by expand when a child closes the proof
    backpropagate([root, a], -2.0, cfg)
    assert root.is_optimal and root.visit_count == 1
    assert a.value() == -2.0 and root.value() == -3.0  # one more step (reward -1) at the root
    proof, transitions = extract(root)
    assert proof == ["a", "b1", "b2"]
    assert transitions == [("root", ["a"], 3), ("A", ["b1", "b2"], 2)]


def test_dead_end_gets_the_no_legal_actions_value():
    cfg = SearchConfig()
    root, a, c, done = tree()
    backpropagate([root, c], -1.0, cfg)  # c has no children
    assert c.value() == cfg.no_legal_actions_value


def test_ucb_prefers_the_shorter_way_and_progressive_sampling_triggers():
    cfg = SearchConfig()
    root, a, c, done = tree()
    for node, value in ((a, -2.0), (c, -9.0)):
        node.visit_count, node.value_sum = 1, value
    root.visit_count, root.value_sum = 2, -8.0
    assert ucb_score(cfg, root, a) > ucb_score(cfg, root, c)
    root.evaluations = 1
    assert not progressive_sample(root, cfg)
    root.visit_count = 10
    assert progressive_sample(root, cfg)


def test_matchmaker_weights():
    assert weight([]) == 1.0
    assert weight([False] * 4) == UNDECIDED_WEIGHT
    assert weight([False, True, True, True, True]) == PROVED_WEIGHT
    assert weight([True, False, True, False]) == 1.0
