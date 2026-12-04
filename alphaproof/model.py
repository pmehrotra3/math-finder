"""One transformer, two ways to generate actions from a proof state.

Every example is   [BOS] condition [SEP] action [EOS] ...
where the condition is a Lean goal state (or a theorem statement) and the action is the next
tactic step(s), separated by [STEP]. The same network is trained either

  * "ar":        causal, predicts the action left to right (the usual LLM prover), or
  * "diffusion": bidirectional masked diffusion (MDLM / LLaDA style). The action is a fixed-length
                 slot padded with [EOS]; a random fraction t of it is replaced by [MASK] and the
                 network predicts the original tokens. Sampling starts from an all-[MASK] slot and
                 unmasks the most confident tokens over a few denoising steps, so the whole action
                 chunk is refined jointly instead of committed token by token.

Same size, data and number of updates for both, so solve rates can be compared directly.

As in AlphaProof, the network also has a value head: from the state alone it predicts how many
tactic steps remain until the proof is finished, as a distribution over bins. The search uses it
to decide which states are worth exploring.
"""

import math
from dataclasses import dataclass

import torch
import torch.nn as nn
import torch.nn.functional as F

SPECIALS = ["[PAD]", "[BOS]", "[SEP]", "[EOS]", "[MASK]", "[STEP]"]
PAD, BOS, SEP, EOS, MASK, STEP = range(len(SPECIALS))


@dataclass
class Config:
    kind: str = "diffusion"  # or "ar"
    vocab: int = 8192
    dim: int = 512
    layers: int = 8
    heads: int = 8
    cond_len: int = 384  # condition tokens kept (the end of the state, where the goal is)
    action_len: int = 96  # the action slot (diffusion) / longest action (ar)
    value_bins: int = 64  # value head: P(steps remaining = k), k = 0..63
    value_weight: float = 0.01  # weight of the value loss next to the policy loss

    @property
    def max_len(self) -> int:
        return self.cond_len + self.action_len + 2


def rope(x: torch.Tensor, positions: torch.Tensor) -> torch.Tensor:
    half = x.shape[-1] // 2
    freqs = 10000 ** (-torch.arange(half, device=x.device, dtype=torch.float32) / half)
    angles = positions[:, None].float() * freqs[None]
    cos, sin = angles.cos().to(x.dtype), angles.sin().to(x.dtype)
    x1, x2 = x[..., :half], x[..., half:]
    return torch.cat([x1 * cos - x2 * sin, x1 * sin + x2 * cos], dim=-1)


class Block(nn.Module):
    def __init__(self, cfg: Config) -> None:
        super().__init__()
        self.heads = cfg.heads
        self.norm1 = nn.RMSNorm(cfg.dim)
        self.qkv = nn.Linear(cfg.dim, 3 * cfg.dim, bias=False)
        self.out = nn.Linear(cfg.dim, cfg.dim, bias=False)
        self.norm2 = nn.RMSNorm(cfg.dim)
        hidden = int(cfg.dim * 8 / 3) // 64 * 64
        self.gate_up = nn.Linear(cfg.dim, 2 * hidden, bias=False)
        self.down = nn.Linear(hidden, cfg.dim, bias=False)

    def forward(self, x: torch.Tensor, mask: torch.Tensor, positions: torch.Tensor) -> torch.Tensor:
        b, t, d = x.shape
        q, k, v = self.qkv(self.norm1(x)).view(b, t, 3, self.heads, d // self.heads).permute(2, 0, 3, 1, 4)
        q, k = rope(q, positions), rope(k, positions)
        y = F.scaled_dot_product_attention(q, k, v, attn_mask=mask)
        x = x + self.out(y.transpose(1, 2).reshape(b, t, d))
        gate, up = self.gate_up(self.norm2(x)).chunk(2, dim=-1)
        return x + self.down(F.silu(gate) * up)


class Policy(nn.Module):
    def __init__(self, cfg: Config) -> None:
        super().__init__()
        self.cfg = cfg
        self.embed = nn.Embedding(cfg.vocab, cfg.dim)
        self.blocks = nn.ModuleList(Block(cfg) for _ in range(cfg.layers))
        self.norm = nn.RMSNorm(cfg.dim)
        self.head = nn.Linear(cfg.dim, cfg.vocab, bias=False)
        self.head.weight = self.embed.weight
        self.value_head = nn.Linear(cfg.dim, cfg.value_bins)
        self.apply(self._init)
        for block in self.blocks:  # small residual outputs at the start
            nn.init.normal_(block.out.weight, std=0.02 / math.sqrt(2 * cfg.layers))
            nn.init.normal_(block.down.weight, std=0.02 / math.sqrt(2 * cfg.layers))

    @staticmethod
    def _init(m: nn.Module) -> None:
        if isinstance(m, (nn.Linear, nn.Embedding)):
            nn.init.normal_(m.weight, std=0.02)

    def hidden(self, tokens: torch.Tensor, n_cond: int) -> torch.Tensor:
        """Final hidden state at every position. The first n_cond tokens are the condition.

        Padding is never attended to. "ar" is causal. In "diffusion" the action slot sees everything,
        but the condition sees only itself, so the value (read at [SEP]) depends on the state alone."""
        b, t = tokens.shape
        keys = (tokens != PAD)[:, None, None, :]  # (b, 1, 1, t)
        if self.cfg.kind == "ar":
            allowed = torch.ones(t, t, dtype=torch.bool, device=tokens.device).tril()
        else:
            index = torch.arange(t, device=tokens.device)
            allowed = (index[None, :] < n_cond) | (index[:, None] >= n_cond)
        # a padded query row must still see something, or attention returns NaN
        mask = (keys & allowed) | torch.eye(t, dtype=torch.bool, device=tokens.device)
        x = self.embed(tokens)
        positions = torch.arange(t, device=tokens.device)
        for block in self.blocks:
            x = block(x, mask, positions)
        return self.norm(x)

    def value_logits(self, hidden: torch.Tensor, n_cond: int) -> torch.Tensor:
        return self.value_head(hidden[:, n_cond - 1]).float()

    # --- training ---

    def loss(
        self, cond: torch.Tensor, action: torch.Tensor, steps_left: torch.Tensor
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """(policy loss, value loss).

        cond: (b, c) [BOS] state [SEP], left-padded; action: (b, a) action then EOS, right-padded;
        steps_left: (b,) tactic steps remaining from this state (the value target)."""
        c = cond.shape[1]
        if self.cfg.kind == "ar":
            h = self.hidden(torch.cat([cond, action], dim=1)[:, :-1], c)
            logits = self.head(h[:, c - 1 :]).float()
            policy = F.cross_entropy(logits.reshape(-1, logits.shape[-1]), action.reshape(-1), ignore_index=PAD)
        else:
            # the action slot is EOS-filled to its full length, and a fraction t of it is masked
            slot = action.masked_fill(action == PAD, EOS)
            slot = F.pad(slot, (0, self.cfg.action_len - slot.shape[1]), value=EOS)
            b, a = slot.shape
            t = torch.rand(b, 1, device=slot.device).clamp(min=1e-3)
            masked = torch.rand(b, a, device=slot.device) < t
            h = self.hidden(torch.cat([cond, slot.masked_fill(masked, MASK)], dim=1), c)
            logits = self.head(h[:, c:]).float()
            ce = F.cross_entropy(logits.reshape(-1, logits.shape[-1]), slot.reshape(-1), reduction="none").view(b, a)
            # the MDLM bound weights each masked token by 1/t; normalise by slot length
            policy = ((ce * masked).sum(dim=1) / t.squeeze(1) / a).mean()
        value = F.cross_entropy(self.value_logits(h, c), steps_left.clamp(max=self.cfg.value_bins - 1))
        return policy, value

    # --- sampling ---

    @torch.no_grad()
    def sample(self, cond: torch.Tensor, n: int, temperature: float = 1.0, steps: int = 12):
        """n actions for one condition (1, c).

        Returns (token lists cut at the first EOS, their log-probabilities, value). The value is
        minus the expected number of steps remaining. For diffusion the log-probability is the sum
        of the log-confidence of each token when it was unmasked (a proxy: there is no exact one)."""
        cond = cond.expand(n, -1)
        if self.cfg.kind == "ar":
            rows, logps, vlogits = self._sample_ar(cond, temperature)
        else:
            rows, logps, vlogits = self._sample_diffusion(cond, temperature, steps)
        bins = torch.arange(self.cfg.value_bins, device=cond.device, dtype=torch.float32)
        value = -(F.softmax(vlogits[0], dim=-1) * bins).sum().item()
        return rows, logps, value

    def _sample_ar(self, cond: torch.Tensor, temperature: float):
        c = cond.shape[1]
        tokens = cond
        done = torch.zeros(cond.shape[0], dtype=torch.bool, device=cond.device)
        logp = torch.zeros(cond.shape[0], device=cond.device)
        vlogits = None
        for _ in range(self.cfg.action_len):
            h = self.hidden(tokens, c)
            if vlogits is None:
                vlogits = self.value_logits(h, c)
            logits = self.head(h[:, -1]).float()
            logits[:, [PAD, MASK, BOS, SEP]] = -float("inf")
            nxt = torch.multinomial(F.softmax(logits / temperature, dim=-1), 1).squeeze(1)
            chosen = F.log_softmax(logits, dim=-1).gather(1, nxt[:, None]).squeeze(1)
            logp += chosen.masked_fill(done, 0.0)
            nxt = nxt.masked_fill(done, EOS)
            tokens = torch.cat([tokens, nxt[:, None]], dim=1)
            done |= nxt == EOS
            if done.all():
                break
        return [cut(row) for row in tokens[:, c:].tolist()], logp.tolist(), vlogits

    def _sample_diffusion(self, cond: torch.Tensor, temperature: float, steps: int):
        n, c, a = cond.shape[0], cond.shape[1], self.cfg.action_len
        slot = torch.full((n, a), MASK, dtype=torch.long, device=cond.device)
        logp = torch.zeros(n, device=cond.device)
        vlogits = None
        for i in range(steps):
            masked = slot == MASK
            h = self.hidden(torch.cat([cond, slot], dim=1), c)
            if vlogits is None:
                vlogits = self.value_logits(h, c)
            logits = self.head(h[:, c:]).float()
            logits[..., [PAD, MASK, BOS, SEP]] = -float("inf")
            probs = F.softmax(logits / temperature, dim=-1)
            guess = torch.multinomial(probs.view(-1, probs.shape[-1]), 1).view(n, a)
            confidence = probs.gather(-1, guess[..., None]).squeeze(-1)
            # how many tokens should still be masked after this step (linear schedule)
            keep_masked = int(a * (1 - (i + 1) / steps))
            # unmask the most confident masked tokens; the least confident stay masked
            order = confidence.masked_fill(~masked, float("inf")).argsort(dim=1)
            still = torch.zeros_like(masked)
            still.scatter_(1, order[:, :keep_masked], True)
            reveal = masked & ~still
            real = F.log_softmax(logits, dim=-1).gather(-1, guess[..., None]).squeeze(-1)
            logp += (real * reveal).sum(dim=1)
            slot = torch.where(reveal, guess, slot)
        return [cut(row) for row in slot.tolist()], logp.tolist(), vlogits


def cut(row: list[int]) -> list[int]:
    return row[: row.index(EOS)] if EOS in row else row
