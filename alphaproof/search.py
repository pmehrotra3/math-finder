"""AlphaProof's proof search: Monte Carlo tree search over Lean states, guided by the network.

Follows the official pseudocode (ref/alphaproof_pseudocode.py): each simulation walks down the
tree by the UCB score, asks the network for tactics and a value at the leaf, runs every tactic
in Lean straight away, and backs the value up. Reward is -1 per tactic step, so a state's value
is minus the number of steps to finish the proof. "Progressive sampling" asks the network for
more tactics at a node as it is visited more.

Where this differs from the pseudocode (all of it to stay small; see README):
  * A state is Lean's whole proof state. When a tactic leaves several goals they stay together
    in one state (tactics act on the first), instead of an AND node with one child per goal.
  * An unvisited child is scored with its parent's value instead of 0, and the exploration
    constants are larger, because we run tens of simulations, not thousands.
  * No disproving.
  * An action may be a chunk of several steps (when the model was trained with --chunk > 1):
    the steps are run one by one and the action is the part Lean accepted.
"""

import math
import threading
from dataclasses import dataclass, field

import torch

from data import decode_chunk, encode_state, load_tokenizer
from leanenv import Lean, state_text
from model import Policy


@dataclass
class SearchConfig:
    simulations: int = 64
    samples: int = 8  # tactics asked from the network per expansion
    temperature: float = 1.0  # sampling temperature of the network
    denoise_steps: int = 12  # diffusion only
    # UCB
    pb_c_base: float = 3200
    pb_c_init: float = 1.0  # pseudocode: 0.001
    value_discount: float = 0.99
    prior_temperature: float = 200
    no_legal_actions_value: float = -40
    # progressive sampling: expand a node again while evaluations <= ps_c * visits ** ps_alpha
    ps_c: float = 0.5  # pseudocode: 0.01
    ps_alpha: float = 0.6
    tactic_timeout: float = 10


class Node:
    def __init__(self, action: list[str], observation: str, prior: float, state_id: int | None, terminal: bool) -> None:
        self.action = action  # the tactic steps that led here
        self.observation = observation  # Lean's goals after them
        self.state_id = state_id
        self.prior = prior
        self.reward = -float(len(action))  # -1 per tactic step
        self.is_terminal = terminal  # no goals left
        self.is_optimal = terminal  # a finished proof goes through this node
        self.visit_count = 0
        self.evaluations = 0
        self.value_sum = 0.0
        self.children: dict[str, Node] = {}

    def expanded(self) -> bool:
        return len(self.children) > 0

    def value(self) -> float:
        return self.value_sum / self.visit_count if self.visit_count else 0.0


class Network:
    """The policy/value network as the search sees it: goals in, tactics and a value out.

    Shared by all actor threads; the lock keeps one forward pass on the GPU at a time."""

    def __init__(self, model: Policy, device: str) -> None:
        self.model, self.device = model.eval(), device
        self.tok = load_tokenizer()
        self.lock = threading.Lock()

    def sample(self, observation: str, cfg: SearchConfig) -> tuple[dict[tuple[str, ...], float], float]:
        """({action (tuple of tactic steps): log-probability}, value)."""
        cond = torch.tensor([encode_state(self.tok, observation, self.model.cfg)], device=self.device)
        with self.lock, torch.autocast(self.device, dtype=torch.bfloat16):
            rows, logps, value = self.model.sample(cond, cfg.samples, cfg.temperature, cfg.denoise_steps)
        actions: dict[tuple[str, ...], float] = {}
        for row, logp in zip(rows, logps, strict=True):
            steps = tuple(decode_chunk(self.tok, row))
            if steps:
                # the same action sampled twice: add the probabilities
                actions[steps] = logp if steps not in actions else math.log(math.exp(actions[steps]) + math.exp(logp))
        return actions, value


def progressive_sample(node: Node, cfg: SearchConfig) -> bool:
    return node.evaluations <= cfg.ps_c * node.visit_count**cfg.ps_alpha


def ucb_score(cfg: SearchConfig, parent: Node, child: Node) -> float:
    pb_c = math.log((parent.visit_count + cfg.pb_c_base + 1) / cfg.pb_c_base) + cfg.pb_c_init
    pb_c *= math.sqrt(parent.visit_count) / (child.visit_count + 1)
    prior_score = pb_c * child.prior / sum(c.prior for c in parent.children.values())
    value = child.reward + (child.value() if child.visit_count else parent.value())
    return prior_score + cfg.value_discount ** (-1 - value)


def expand(node: Node, actions: dict[tuple[str, ...], float], lean: Lean, cfg: SearchConfig, seen: set[str]) -> None:
    """Run every proposed action in Lean; the ones Lean accepts become children."""
    node.evaluations += 1
    for steps, logp in actions.items():
        prior = math.exp(logp / cfg.prior_temperature)
        state_id, goals, applied = node.state_id, None, []
        for step in steps:  # a chunk: keep the steps up to the first one Lean rejects
            result = lean.step(state_id, step, cfg.tactic_timeout)
            if result.error:
                break
            state_id, goals = result.proof_state, result.goals
            applied.append(step)
            if not goals:
                break
        if not applied:
            continue
        key = "\n".join(applied)
        if key in node.children:
            node.children[key].prior += prior
            continue
        observation = state_text(goals)
        if goals and observation in seen:  # went back to a state already on this path: no progress
            continue
        node.children[key] = Node(applied, observation, prior, state_id, terminal=not goals)
        node.is_optimal |= not goals


def backpropagate(path: list[Node], value: float, cfg: SearchConfig) -> None:
    if not path[-1].expanded():
        value = cfg.no_legal_actions_value
    is_optimal = False
    for node in reversed(path):
        node.value_sum += value
        node.visit_count += 1
        is_optimal |= node.is_optimal
        node.is_optimal = is_optimal
        value = node.reward + value


def run_mcts(root: Node, network: Network, lean: Lean, cfg: SearchConfig) -> int:
    """Search until a proof is found or the simulations run out. Returns simulations used."""
    for i in range(cfg.simulations):
        node, path = root, [root]
        while node.expanded() and not progressive_sample(node, cfg):
            node = max(node.children.values(), key=lambda child: ucb_score(cfg, node, child))
            path.append(node)
        if node.is_terminal:  # can only happen if the root is already solved
            return i
        actions, value = network.sample(node.observation, cfg)
        expand(node, actions, lean, cfg, seen={n.observation for n in path})
        backpropagate(path, value, cfg)
        if root.is_optimal or not lean.alive:
            return i + 1
    return cfg.simulations


def steps_to_proof(node: Node) -> int:
    """Fewest tactic steps from this node to a finished proof (it must be on one)."""
    if node.is_terminal:
        return 0
    return min(len(c.action) + steps_to_proof(c) for c in node.children.values() if c.is_optimal)


def extract(root: Node) -> tuple[list[str], list[tuple[str, list[str], int]]]:
    """The shortest proof in the tree: (its tactic steps, [(state, action, steps left)] along it)."""
    proof, transitions, node = [], [], root
    while not node.is_terminal:
        best = min((c for c in node.children.values() if c.is_optimal), key=lambda c: len(c.action) + steps_to_proof(c))
        transitions.append((node.observation, best.action, steps_to_proof(node)))
        proof += best.action
        node = best
    return proof, transitions


@dataclass
class Game:
    statement: str
    proved: bool = False
    proof: str = ""
    transitions: list = field(default_factory=list)  # [(state, action steps, steps left)]
    simulations: int = 0
    error: str = ""


def play_game(statement: str, network: Network, lean: Lean, cfg: SearchConfig) -> Game:
    """Try to prove one theorem. A proof only counts after Lean checks it again as a whole."""
    game = Game(statement)
    start = lean.start(statement)
    if start.error:
        game.error = "statement: " + start.error
        return game
    root = Node([], state_text(start.goals), 1.0, start.proof_state, terminal=False)
    game.simulations = run_mcts(root, network, lean, cfg)
    if root.is_optimal:
        steps, transitions = extract(root)
        proof = "\n".join(steps)
        ok, error = lean.check(statement, proof)  # the final check
        if ok:
            game.proved, game.proof, game.transitions = True, proof, transitions
        else:
            game.error = f"final check: {error} | proof: {proof}"
    return game


def play_many(statements: list[str], network: Network, cfg: SearchConfig, workers: int, on_game=None) -> list[Game]:
    """Play one game per statement on `workers` threads, each with its own Lean."""
    games: list[Game | None] = [None] * len(statements)
    todo = list(enumerate(statements))
    lock = threading.Lock()

    def work() -> None:
        lean = Lean()
        while True:
            with lock:
                if not todo:
                    break
                i, statement = todo.pop()
            try:
                games[i] = play_game(statement, network, lean, cfg)
            except Exception as e:  # one bad theorem must not stop the run
                games[i] = Game(statement, error=f"{type(e).__name__}: {e}")
            if on_game:
                with lock:
                    on_game(games[i])
        lean.close()

    threads = [threading.Thread(target=work) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return games
