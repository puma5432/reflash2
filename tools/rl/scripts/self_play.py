"""On-policy PPO + BC-KL and REINFORCE fine-tuning from AIR self-play matches."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import copy
from dataclasses import dataclass
import math
from pathlib import Path

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

from ssf2_rl import BridgeError, bc, launch_worker
from ssf2_rl.game.launcher import WORKER_PORTS


def reward(before: dict, after: dict) -> float:
    def cost(slot: str) -> float:
        a, b = before[slot], after[slot]
        return max(0.0, b["damage"] - a["damage"]) / 100 + a["stocks"] - b["stocks"]

    return cost("opp") - cost("me")


def returns(rewards: list[float], gamma: float) -> torch.Tensor:
    future = 0.0
    values = []
    for r in reversed(rewards):
        future = r + gamma * future
        values.append(future)
    p1 = torch.tensor(values[::-1], dtype=torch.float32)
    return torch.stack((p1, -p1))


Trajectory = list[tuple[torch.Tensor, torch.Tensor]]


@dataclass
class RolloutTrajectory:
    """One learner perspective collected from a live match."""

    inputs: torch.Tensor
    actions: torch.Tensor
    rewards: torch.Tensor
    terminal_input: torch.Tensor | None = None


class ValueCritic(nn.Module):
    """Scalar state-value head operating on GRUPolicy recurrent latents."""

    def __init__(self, hidden_size: int) -> None:
        super().__init__()
        out = nn.Linear(hidden_size, 1)
        nn.init.orthogonal_(out.weight, gain=0.01)
        nn.init.zeros_(out.bias)
        self.net = nn.Sequential(
            nn.LayerNorm(hidden_size, eps=1e-6),
            nn.Linear(hidden_size, hidden_size),
            nn.GELU(approximate="tanh"),
            out,
        )

    def forward(self, latents: torch.Tensor) -> torch.Tensor:
        return self.net(latents).squeeze(-1)


def bernoulli_kl(logits_p: torch.Tensor, logits_q: torch.Tensor) -> torch.Tensor:
    """Analytic KL(Bernoulli(sigmoid(logits_p)) || Bernoulli(sigmoid(logits_q))), summed over buttons."""
    probs_p = torch.sigmoid(logits_p)
    kl = probs_p * (logits_p - logits_q) - F.softplus(logits_p) + F.softplus(logits_q)
    return kl.sum(dim=-1)


def bernoulli_entropy(logits: torch.Tensor) -> torch.Tensor:
    """Analytic Shannon entropy of Bernoulli(sigmoid(logits)), summed over buttons."""
    probs = torch.sigmoid(logits)
    ent = F.softplus(logits) - probs * logits
    return ent.sum(dim=-1)


def conditional_logits(
    model: bc.GRUPolicy,
    outputs: torch.Tensor,
    embedded: torch.Tensor,
    actions: torch.Tensor,
    temperature: float = 1.0,
) -> torch.Tensor:
    base = model.head_from_encoded(outputs, embedded)
    logits = model.dependencies(base, actions) if model.dependencies is not None else base
    return logits if temperature == 1.0 else logits / temperature


def log_prob_from_logits(logits: torch.Tensor, actions: torch.Tensor) -> torch.Tensor:
    return -F.binary_cross_entropy_with_logits(logits, actions, reduction="none").sum(dim=-1)


def compute_gae(
    rewards: torch.Tensor,
    values: torch.Tensor,
    gamma: float,
    gae_lambda: float,
    bootstrap: torch.Tensor | None = None,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Compute GAE(gamma, gae_lambda) advantages and TD(lambda) value targets."""
    advantages = torch.zeros_like(rewards)
    next_val = torch.zeros_like(rewards[..., 0]) if bootstrap is None else bootstrap
    gae = torch.zeros_like(next_val)
    for t in range(rewards.shape[-1] - 1, -1, -1):
        delta = rewards[..., t] + gamma * next_val - values[..., t]
        gae = delta + gamma * gae_lambda * gae
        advantages[..., t] = gae
        next_val = values[..., t]
    return advantages, advantages + values


def configure_trainable(
    model: bc.GRUPolicy,
    *,
    unfreeze_last: bool = False,
    unfreeze_all: bool = False,
) -> bool:
    """Configure trainable parameters on ``model`` and return whether the backbone is trainable."""
    if unfreeze_last and unfreeze_all:
        raise ValueError("--unfreeze-last and --unfreeze-all are mutually exclusive")
    if unfreeze_all:
        model.requires_grad_(True)
        return True
    model.requires_grad_(False)
    model.head.requires_grad_(True)
    if model.dependencies is not None:
        model.dependencies.requires_grad_(True)
    if unfreeze_last:
        if model.tx is not None:
            model.tx.blocks[-1].requires_grad_(True)
        else:
            assert model.gru is not None
            suffix = f"_l{model.gru.num_layers - 1}"
            for name, param in model.gru.named_parameters():
                if name.endswith(suffix):
                    param.requires_grad_(True)
        return True
    return False


def update(
    model: bc.GRUPolicy,
    optimizer: torch.optim.Optimizer,
    traces: list[Trajectory],
    rewards: list[float],
    gamma: float,
) -> dict:
    """Single-game head REINFORCE update (retained for baseline comparisons and tests)."""
    if len(traces) != 2 or not rewards or any(len(t) != len(rewards) for t in traces):
        raise ValueError("Expected one decision per player per tick")
    gains = returns(rewards, gamma)
    if not gains.any():
        return {"loss": 0.0, "grad_norm": 0.0, "updated": 0}
    inputs, actions = (
        torch.stack([torch.stack([pair[i] for pair in t]) for t in traces])
        for i in (0, 1)
    )
    optimizer.zero_grad(set_to_none=True)
    base, _ = model(inputs)
    logits = model.dependencies(base, actions) if model.dependencies is not None else base
    nll = F.binary_cross_entropy_with_logits(logits, actions, reduction="none").sum(-1)
    loss = (nll * gains).mean()
    loss.backward()
    norm = torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
    optimizer.step()
    return {"loss": loss.item(), "grad_norm": norm.item(), "updated": 1}


def ppo_update(
    model: bc.GRUPolicy,
    critic: ValueCritic,
    anchor: bc.GRUPolicy | None,
    optimizer: torch.optim.Optimizer,
    trajectories: list[RolloutTrajectory],
    *,
    gamma: float = 0.99,
    gae_lambda: float = 0.95,
    clip_eps: float = 0.2,
    kl_coef: float = 0.05,
    vf_coef: float = 0.5,
    ent_coef: float = 0.0,
    ppo_epochs: int = 4,
    chunk_len: int = 128,
    batch_chunks: int = 16,
    temperature: float = 1.0,
    target_kl: float | None = 0.05,
    backbone_trainable: bool = False,
) -> dict:
    """Run chunked recurrent PPO + GAE + Value Critic + BC-KL updates over collected trajectories."""
    if not trajectories or any(len(t.inputs) == 0 or len(t.inputs) != len(t.actions) or len(t.inputs) != len(t.rewards) for t in trajectories):
        raise ValueError("Expected non-empty trajectories with matching input, action, and reward lengths")
    if chunk_len < 1 or batch_chunks < 1 or ppo_epochs < 1 or temperature <= 0:
        raise ValueError("chunk_len, batch_chunks, ppo_epochs, and temperature must be positive")

    device = model.head.weight.device
    model.eval()
    critic.eval()
    if anchor is not None:
        anchor.eval()

    chunk_inputs_list: list[torch.Tensor] = []
    chunk_h0_list: list[torch.Tensor] = []
    chunk_out_list: list[torch.Tensor] = []
    chunk_emb_list: list[torch.Tensor] = []
    chunk_act_list: list[torch.Tensor] = []
    chunk_old_logp_list: list[torch.Tensor] = []
    chunk_anc_logits_list: list[torch.Tensor] = []
    chunk_vtarget_list: list[torch.Tensor] = []
    chunk_valid_list: list[torch.Tensor] = []
    raw_adv_chunks: list[tuple[torch.Tensor, int]] = []

    all_adv_parts: list[torch.Tensor] = []
    in_dim = trajectories[0].inputs.shape[-1]
    act_dim = trajectories[0].actions.shape[-1]

    with torch.no_grad():
        for traj in trajectories:
            t_len = len(traj.inputs)
            seq_in = traj.inputs.unsqueeze(0).to(device)
            seq_act = traj.actions.unsqueeze(0).to(device)
            seq_rew = traj.rewards.to(device, dtype=torch.float32)

            if anchor is not None and kl_coef > 0:
                anc_out, _, anc_emb = anchor.encode(seq_in)
                anc_logits = conditional_logits(anchor, anc_out, anc_emb, seq_act, temperature).squeeze(0)
            else:
                anc_logits = torch.zeros((t_len, act_dim), device=device)

            h = model.initial_state(1, device=device)
            out_parts: list[torch.Tensor] = []
            emb_parts: list[torch.Tensor] = []
            h0_per_chunk: list[torch.Tensor] = []
            for start in range(0, t_len, chunk_len):
                h0_per_chunk.append(h.detach())
                c_out, h, c_emb = model.encode(seq_in[:, start : start + chunk_len], h)
                out_parts.append(c_out)
                emb_parts.append(c_emb)

            full_out = torch.cat(out_parts, dim=1)
            full_emb = torch.cat(emb_parts, dim=1)
            old_values = critic(full_out).squeeze(0)
            bootstrap_val = None
            if traj.terminal_input is not None:
                term_in = traj.terminal_input.view(1, 1, -1).to(device)
                term_out, _, _ = model.encode(term_in, h)
                bootstrap_val = critic(term_out).view(())

            old_logits = conditional_logits(model, full_out, full_emb, seq_act, temperature).squeeze(0)
            old_logp = log_prob_from_logits(old_logits, seq_act.squeeze(0))
            adv, vtarget = compute_gae(seq_rew, old_values, gamma, gae_lambda, bootstrap_val)
            all_adv_parts.append(adv)

            emb_dim = full_emb.shape[-1]
            for c_idx, start in enumerate(range(0, t_len, chunk_len)):
                span = min(chunk_len, t_len - start)
                end = start + span
                valid = torch.zeros((chunk_len,), device=device, dtype=torch.bool)
                valid[:span] = True
                chunk_valid_list.append(valid)

                pad_act = torch.zeros((chunk_len, act_dim), device=device)
                pad_act[:span] = seq_act[0, start:end]
                chunk_act_list.append(pad_act)

                pad_logp = torch.zeros((chunk_len,), device=device)
                pad_logp[:span] = old_logp[start:end]
                chunk_old_logp_list.append(pad_logp)

                pad_anc = torch.zeros((chunk_len, act_dim), device=device)
                pad_anc[:span] = anc_logits[start:end]
                chunk_anc_logits_list.append(pad_anc)

                pad_vt = torch.zeros((chunk_len,), device=device)
                pad_vt[:span] = vtarget[start:end]
                chunk_vtarget_list.append(pad_vt)

                raw_adv_chunks.append((adv[start:end], span))

                if backbone_trainable:
                    pad_in = torch.zeros((chunk_len, in_dim), device=device)
                    pad_in[:span] = seq_in[0, start:end]
                    chunk_inputs_list.append(pad_in)
                    chunk_h0_list.append(h0_per_chunk[c_idx])
                else:
                    pad_out = torch.zeros((chunk_len, model.hidden_size), device=device)
                    pad_out[:span] = full_out[0, start:end]
                    chunk_out_list.append(pad_out)

                    pad_emb = torch.zeros((chunk_len, emb_dim), device=device)
                    pad_emb[:span] = full_emb[0, start:end]
                    chunk_emb_list.append(pad_emb)

    flat_adv = torch.cat(all_adv_parts)
    adv_mean = flat_adv.mean()
    adv_std = flat_adv.std(unbiased=False)
    chunk_adv_list: list[torch.Tensor] = []
    for sub_adv, span in raw_adv_chunks:
        pad_adv = torch.zeros((chunk_len,), device=device)
        normed = (sub_adv - adv_mean) / (adv_std + 1e-8) if adv_std > 1e-8 else (sub_adv - adv_mean)
        pad_adv[:span] = normed
        chunk_adv_list.append(pad_adv)

    b_valid = torch.stack(chunk_valid_list)
    b_act = torch.stack(chunk_act_list)
    b_old_logp = torch.stack(chunk_old_logp_list)
    b_anc_logits = torch.stack(chunk_anc_logits_list)
    b_vtarget = torch.stack(chunk_vtarget_list)
    b_adv = torch.stack(chunk_adv_list)

    if backbone_trainable:
        b_inputs = torch.stack(chunk_inputs_list)
        b_h0 = torch.cat(chunk_h0_list, dim=1)  # (depth, num_chunks, H)
    else:
        b_out = torch.stack(chunk_out_list)
        b_emb = torch.stack(chunk_emb_list)

    trainable_params = [p for p in (*model.parameters(), *critic.parameters()) if p.requires_grad]
    num_chunks = len(b_valid)
    model.train(backbone_trainable)
    critic.train()

    last_policy_loss = 0.0
    last_value_loss = 0.0
    last_bc_kl = 0.0
    last_approx_kl = 0.0
    last_clip_frac = 0.0
    last_entropy = 0.0
    last_grad_norm = 0.0
    epochs_ran = 0

    for _ in range(ppo_epochs):
        perm = torch.randperm(num_chunks, device=device)
        epoch_approx_kl = 0.0
        epoch_ticks = 0
        for mb in perm.split(batch_chunks):
            mask = b_valid[mb]
            mask_f = mask.float()
            denom = mask_f.sum().clamp_min(1.0)

            if backbone_trainable:
                mb_out, _, mb_emb = model.encode(b_inputs[mb], b_h0[:, mb].contiguous())
            else:
                mb_out = b_out[mb]
                mb_emb = b_emb[mb]

            mb_act = b_act[mb]
            new_logits = conditional_logits(model, mb_out, mb_emb, mb_act, temperature)
            new_logp = log_prob_from_logits(new_logits, mb_act)
            new_values = critic(mb_out)

            log_ratio = (new_logp - b_old_logp[mb]) * mask_f
            ratio = torch.exp(log_ratio.clamp(-20.0, 20.0))
            mb_adv = b_adv[mb]
            surr1 = ratio * mb_adv
            surr2 = torch.clamp(ratio, 1.0 - clip_eps, 1.0 + clip_eps) * mb_adv
            policy_loss = -(torch.minimum(surr1, surr2) * mask_f).sum() / denom
            value_loss = 0.5 * ((new_values - b_vtarget[mb]).pow(2) * mask_f).sum() / denom
            bc_kl = (
                (bernoulli_kl(new_logits, b_anc_logits[mb]) * mask_f).sum() / denom
                if anchor is not None and kl_coef > 0
                else torch.zeros((), device=device)
            )
            ent = (bernoulli_entropy(new_logits) * mask_f).sum() / denom

            loss = policy_loss + vf_coef * value_loss + kl_coef * bc_kl - ent_coef * ent
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            grad_norm = torch.nn.utils.clip_grad_norm_(trainable_params, 1.0, error_if_nonfinite=True)
            optimizer.step()

            with torch.no_grad():
                approx_kl_sum = (((ratio - 1.0) - log_ratio) * mask_f).sum().item()
                ticks_mb = int(denom.item())
                epoch_approx_kl += approx_kl_sum
                epoch_ticks += ticks_mb
                last_policy_loss = policy_loss.item()
                last_value_loss = value_loss.item()
                last_bc_kl = bc_kl.item()
                last_clip_frac = (((ratio - 1.0).abs() > clip_eps).float() * mask_f).sum().item() / denom.item()
                last_entropy = ent.item()
                last_grad_norm = grad_norm.item()

        epochs_ran += 1
        last_approx_kl = epoch_approx_kl / max(epoch_ticks, 1)
        if target_kl is not None and target_kl > 0 and last_approx_kl > 1.5 * target_kl:
            break

    model.eval()
    critic.eval()
    return {
        "loss": last_policy_loss + vf_coef * last_value_loss + kl_coef * last_bc_kl - ent_coef * last_entropy,
        "policy_loss": last_policy_loss,
        "value_loss": last_value_loss,
        "bc_kl": last_bc_kl,
        "approx_kl": last_approx_kl,
        "clip_frac": last_clip_frac,
        "entropy": last_entropy,
        "grad_norm": last_grad_norm,
        "ppo_epochs_ran": epochs_ran,
        "updated": 1,
    }


def _collect_one_match(
    env: bc.SSF2Env,
    *,
    saved: dict,
    learner_model: bc.GRUPolicy,
    learner_context: torch.Tensor,
    learner_fighter: str,
    opp_saved: dict,
    opp_model: bc.GRUPolicy,
    opp_context: torch.Tensor,
    opp_fighter: str,
    stage: str,
    seed_base: int,
    both_learners: bool,
    learner_seat: int,
    temperature: float,
    game_version: str | None = None,
) -> tuple[list[RolloutTrajectory], dict]:
    traces: dict[int, Trajectory] = {1: [], 2: []}
    policies = {}
    builders = {}
    players = {}

    for seat in (1, 2):
        is_learner = both_learners or (seat == learner_seat)
        s_dict = saved if is_learner else opp_saved
        s_model = learner_model if is_learner else opp_model
        s_ctx = learner_context if is_learner else opp_context
        s_fighter = learner_fighter if is_learner else opp_fighter
        traj_buf = traces[seat] if is_learner else None
        act_fn, _, builder = bc.make_player(
            s_dict,
            s_model,
            s_ctx,
            stage,
            temperature,
            seed_base + seat - 1,
            trajectory=traj_buf,
            game_version=game_version,
        )
        policies[seat] = act_fn
        builders[seat] = builder
        players[seat] = bc.PolicyBot(s_fighter, act_fn, observation_builder=builder)

    p1_rewards: list[float] = []
    _, info = env.reset(players=players, stage=stage)
    while True:
        _, _, done, capped, next_info = env.step()
        p1_rewards.append(reward(info, next_info))
        info = next_info
        if done or capped:
            break

    timed_out = bool(capped and not done)
    final_state = env._last_state
    p1_r_tensor = torch.tensor(p1_rewards, dtype=torch.float32)

    out_trajs: list[RolloutTrajectory] = []
    for seat in (1, 2):
        if not (both_learners or seat == learner_seat):
            continue
        seat_trace = traces[seat]
        inputs = torch.stack([pair[0] for pair in seat_trace])
        actions = torch.stack([pair[1] for pair in seat_trace])
        seat_rewards = p1_r_tensor if seat == 1 else -p1_r_tensor
        term_in = None
        if timed_out and isinstance(final_state, dict):
            term_obs = builders[seat](final_state, seat)
            term_in = policies[seat].peek_input(term_obs)
        out_trajs.append(RolloutTrajectory(inputs=inputs, actions=actions, rewards=seat_rewards, terminal_input=term_in))

    stats = {
        "ticks": len(p1_rewards),
        "p1_reward": float(sum(p1_rewards)),
        "stock_diff": int(info["me"]["stocks"] - info["opp"]["stocks"]),
        "timeout": int(timed_out),
    }
    return out_trajs, stats


def train(
    source: str | Path,
    output: Path,
    games: int,
    max_ticks: int,
    lr: float,
    gamma: float,
    seed: int,
    project: str | None,
    stage: str = "battlefield",
    *,
    fighter: str | None = None,
    algorithm: str = "ppo",
    rollout_games: int = 2,
    ppo_epochs: int = 4,
    gae_lambda: float = 0.95,
    clip_eps: float = 0.2,
    kl_coef: float = 0.05,
    vf_coef: float = 0.5,
    ent_coef: float = 0.0,
    target_kl: float | None = 0.05,
    chunk_len: int = 128,
    batch_chunks: int = 16,
    temperature: float = 1.0,
    unfreeze_last: bool = False,
    unfreeze_all: bool = False,
    anchor_opponent_prob: float = 0.25,
    opponent_checkpoint: str | Path | None = None,
    opponent_fighter: str | None = None,
    stocks: int = 1,
    workers: int = 1,
    recycle_every: int = 150,
    device: str = "auto",
    game_version: str | None = None,
) -> None:
    if output.exists():
        raise FileExistsError(f"Choose a new output path: {output}")
    if (
        games < 1
        or max_ticks < 1
        or stocks < 1
        or rollout_games < 1
        or recycle_every < 0
        or not 1 <= workers <= len(WORKER_PORTS)
        or not 0 <= gamma <= 1
        or not 0 <= gae_lambda <= 1
        or not 0 <= anchor_opponent_prob <= 1
        or clip_eps <= 0
        or kl_coef < 0
        or vf_coef < 0
        or ent_coef < 0
        or temperature <= 0
        or not math.isfinite(lr)
        or lr <= 0
    ):
        raise ValueError("Invalid self-play hyperparameters")
    if algorithm not in {"ppo", "reinforce"}:
        raise ValueError("algorithm must be 'ppo' or 'reinforce'")
    if algorithm == "reinforce" and (opponent_checkpoint is not None or workers != 1):
        raise ValueError("External opponent checkpoints and multi-worker rollouts require --algorithm ppo")

    torch.set_num_threads(1)
    source_path, source_rec = bc.resolve_checkpoint(source)
    saved = torch.load(source_path, map_location="cpu", weights_only=True)
    resolved_fighter = fighter or bc.checkpoint_fighters(saved)[0]
    parent_label = source_rec.id if source_rec is not None else source_path.name

    if opponent_checkpoint is not None:
        opp_path, _ = bc.resolve_checkpoint(opponent_checkpoint)
        opp_saved = torch.load(opp_path, map_location="cpu", weights_only=True)
        resolved_opp_fighter = opponent_fighter or bc.checkpoint_fighters(opp_saved)[0]
    else:
        opp_saved = saved
        resolved_opp_fighter = opponent_fighter or resolved_fighter

    model, context, stage = bc.restore_model(
        saved, stage, resolved_opp_fighter, resolved_fighter, game_version=game_version
    )
    if not isinstance(model, bc.GRUPolicy) or not model.fixed_settings:
        raise ValueError("Self-play requires a fixed-settings GRU or TransformerLike policy")

    if algorithm == "reinforce":
        configure_trainable(model)
        optimizer = torch.optim.Adam([p for p in model.parameters() if p.requires_grad], lr=lr)
        config = dict(
            algorithm="head-reinforce",
            architecture=saved["architecture"],
            games=games,
            max_ticks=max_ticks,
            stocks=stocks,
            lr=lr,
            gamma=gamma,
            seed=seed,
            stage=stage,
            fighter=resolved_fighter,
            opponent=resolved_opp_fighter,
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        total_ticks = updates = 0
        with bc.tracking_run(project, config) as run:
            for game in range(games):
                traces: list[Trajectory] = [[], []]
                players = {}
                for i, trace in enumerate(traces):
                    act, _, builder = bc.make_player(
                        saved, model, context, stage, temperature, seed + 2 * game + i, trajectory=trace
                    )
                    players[i + 1] = bc.PolicyBot(resolved_fighter, act, observation_builder=builder)
                rewards = []
                with closing(
                    bc.SSF2Env(
                        players=players,
                        stage=stage,
                        lives=stocks,
                        lockstep=True,
                        lockstep_mode="synchronous",
                        coalesce_inputs=True,
                        state_transport="binary-v3",
                        step_timeout=20,
                        max_episode_frames=max_ticks,
                        game_version=game_version,
                    )
                ) as env:
                    _, info = env.reset()
                    while True:
                        _, _, done, capped, next_info = env.step()
                        rewards.append(reward(info, next_info))
                        info = next_info
                        if done or capped:
                            break
                metrics = update(model, optimizer, traces, rewards, gamma)
                updates += metrics["updated"]
                total_ticks += len(rewards)
                metrics.update(
                    game=game + 1,
                    ticks=len(rewards),
                    total_ticks=total_ticks,
                    p1_reward=sum(rewards),
                    stock_diff=info["me"]["stocks"] - info["opp"]["stocks"],
                    timeout=int(capped and not done),
                )
                print(metrics, flush=True)
                if run is not None:
                    run.log(metrics)
            if not updates:
                raise RuntimeError("No reward signal; increase --max-ticks or --games")
            result = {
                **saved,
                "weights": model.state_dict(),
                "self_play": dict(config, updates=updates, ticks=total_ticks, parent=parent_label),
            }
            result.pop("holdout_bce", None)
            with output.open("xb") as stream:
                torch.save(result, stream)
            print(f"Saved {output}", flush=True)
        return

    # PPO + GAE + Value Critic + BC-KL path
    backend = bc.training_device(device)
    anchor = copy.deepcopy(model).to(backend).eval()
    anchor.requires_grad_(False)
    cpu_anchor = copy.deepcopy(model).cpu().eval()
    cpu_anchor.requires_grad_(False)

    if opponent_checkpoint is not None:
        ext_opp_model, opp_context, _ = bc.restore_model(
            opp_saved, stage, resolved_fighter, resolved_opp_fighter, game_version=game_version
        )
        ext_opp_model.cpu().eval()
        ext_opp_model.requires_grad_(False)
    else:
        ext_opp_model = cpu_anchor
        opp_context = context

    backbone_trainable = configure_trainable(model, unfreeze_last=unfreeze_last, unfreeze_all=unfreeze_all)
    critic = ValueCritic(model.hidden_size)
    prior_sp = saved.get("self_play")
    if isinstance(prior_sp, dict) and isinstance(prior_sp.get("critic_weights"), dict):
        critic.load_state_dict(prior_sp["critic_weights"])

    model.to(backend)
    critic.to(backend)
    rollout_model = copy.deepcopy(model).cpu().eval()
    rollout_model.requires_grad_(False)

    trainable_params = [p for p in (*model.parameters(), *critic.parameters()) if p.requires_grad]
    optimizer = torch.optim.Adam(trainable_params, lr=lr)

    config = dict(
        algorithm="ppo-bckl",
        architecture=saved["architecture"],
        games=games,
        rollout_games=rollout_games,
        ppo_epochs=ppo_epochs,
        max_ticks=max_ticks,
        stocks=stocks,
        lr=lr,
        gamma=gamma,
        gae_lambda=gae_lambda,
        clip_eps=clip_eps,
        kl_coef=kl_coef,
        vf_coef=vf_coef,
        ent_coef=ent_coef,
        target_kl=target_kl,
        unfreeze_last=unfreeze_last,
        unfreeze_all=unfreeze_all,
        anchor_opponent_prob=anchor_opponent_prob if opponent_checkpoint is None else 1.0,
        seed=seed,
        stage=stage,
        fighter=resolved_fighter,
        opponent=resolved_opp_fighter,
        workers=workers,
        device=str(backend),
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    total_ticks = updates = games_done = 0

    dummy_players = {
        1: bc.CPU(resolved_fighter, 9),
        2: bc.CPU(resolved_opp_fighter, 9),
    }

    with bc.tracking_run(project, config) as run, ExitStack() as stack:
        envs: list[bc.SSF2Env] = []
        worker_ctxs: dict[int, object] = {}
        env_runs: list[int] = []
        actual_workers = min(workers, games, rollout_games)

        def _make_single_env() -> bc.SSF2Env:
            return bc.SSF2Env(
                players=dummy_players,
                stage=stage,
                lives=stocks,
                lockstep=True,
                lockstep_mode="synchronous",
                coalesce_inputs=True,
                state_transport="binary-v3",
                step_timeout=20,
                max_episode_frames=max_ticks,
                game_version=game_version,
                visible=False,
            )

        def _make_worker_env(port: int) -> bc.SSF2Env:
            return bc.SSF2Env(
                port=port,
                auto_launch=False,
                players=dummy_players,
                stage=stage,
                lives=stocks,
                lockstep=True,
                lockstep_mode="synchronous",
                coalesce_inputs=True,
                state_transport="binary-v3",
                step_timeout=20,
                max_episode_frames=max_ticks,
                game_version=game_version,
            )

        if actual_workers == 1:
            envs.append(_make_single_env())
            env_runs.append(0)
            stack.callback(lambda: envs[0].close())
        else:
            bc.stop_game()
            for wid in range(actual_workers):
                port = WORKER_PORTS[wid]
                ctx = launch_worker(port, game_version=game_version, visible=False)
                ctx.__enter__()
                worker_ctxs[wid] = ctx
                stack.callback(lambda idx=wid: worker_ctxs[idx].__exit__(None, None, None))
                envs.append(_make_worker_env(port))
                env_runs.append(0)
                stack.callback(lambda idx=wid: envs[idx].close())

        def _recycle_env(wid: int) -> None:
            envs[wid].close()
            if actual_workers == 1:
                bc.stop_game()
                envs[0] = _make_single_env()
            else:
                port = WORKER_PORTS[wid]
                worker_ctxs[wid].__exit__(None, None, None)
                new_ctx = launch_worker(port, game_version=game_version, visible=False)
                new_ctx.__enter__()
                worker_ctxs[wid] = new_ctx
                envs[wid] = _make_worker_env(port)
            env_runs[wid] = 0

        while games_done < games:
            batch_n = min(rollout_games, games - games_done)
            specs = []
            for idx in range(batch_n):
                g_num = games_done + idx
                if opponent_checkpoint is not None:
                    both_learners = False
                    learner_seat = 1 if (g_num % 2 == 0) else 2
                elif rng.random() < anchor_opponent_prob:
                    both_learners = False
                    learner_seat = 1 if (rng.integers(0, 2) == 0) else 2
                else:
                    both_learners = True
                    learner_seat = 1
                specs.append((g_num, both_learners, learner_seat))

            batch_trajs: list[RolloutTrajectory] = []
            batch_stats: list[dict] = []

            if len(envs) == 1:
                for g_num, both_learners, learner_seat in specs:
                    if recycle_every > 0 and env_runs[0] >= recycle_every:
                        _recycle_env(0)
                    trajs, st = _collect_one_match(
                        envs[0],
                        saved=saved,
                        learner_model=rollout_model,
                        learner_context=context,
                        learner_fighter=resolved_fighter,
                        opp_saved=opp_saved,
                        opp_model=ext_opp_model,
                        opp_context=opp_context,
                        opp_fighter=resolved_opp_fighter,
                        stage=stage,
                        seed_base=seed + 2 * g_num,
                        both_learners=both_learners,
                        learner_seat=learner_seat,
                        temperature=temperature,
                        game_version=game_version,
                    )
                    env_runs[0] += 1
                    batch_trajs.extend(trajs)
                    batch_stats.append(st)
            else:
                def _worker_collect(args_tuple):
                    env_idx, (g_num, both_learners, learner_seat) = args_tuple
                    if recycle_every > 0 and env_runs[env_idx] >= recycle_every:
                        _recycle_env(env_idx)
                    res = _collect_one_match(
                        envs[env_idx],
                        saved=saved,
                        learner_model=rollout_model,
                        learner_context=context,
                        learner_fighter=resolved_fighter,
                        opp_saved=opp_saved,
                        opp_model=ext_opp_model,
                        opp_context=opp_context,
                        opp_fighter=resolved_opp_fighter,
                        stage=stage,
                        seed_base=seed + 2 * g_num,
                        both_learners=both_learners,
                        learner_seat=learner_seat,
                        temperature=temperature,
                        game_version=game_version,
                    )
                    env_runs[env_idx] += 1
                    return res

                for start in range(0, len(specs), len(envs)):
                    sub_specs = specs[start : start + len(envs)]
                    with ThreadPoolExecutor(max_workers=len(sub_specs)) as pool:
                        for trajs, st in pool.map(_worker_collect, enumerate(sub_specs)):
                            batch_trajs.extend(trajs)
                            batch_stats.append(st)

            metrics = ppo_update(
                model,
                critic,
                anchor if kl_coef > 0 else None,
                optimizer,
                batch_trajs,
                gamma=gamma,
                gae_lambda=gae_lambda,
                clip_eps=clip_eps,
                kl_coef=kl_coef,
                vf_coef=vf_coef,
                ent_coef=ent_coef,
                ppo_epochs=ppo_epochs,
                chunk_len=chunk_len,
                batch_chunks=batch_chunks,
                temperature=temperature,
                target_kl=target_kl,
                backbone_trainable=backbone_trainable,
            )
            rollout_model.load_state_dict({k: v.detach().cpu() for k, v in model.state_dict().items()})
            games_done += batch_n
            updates += metrics["updated"]
            step_ticks = sum(s["ticks"] for s in batch_stats)
            total_ticks += step_ticks
            metrics.update(
                games_done=games_done,
                rollout_games=batch_n,
                trajectories=len(batch_trajs),
                ticks=step_ticks,
                total_ticks=total_ticks,
                mean_p1_reward=float(np.mean([s["p1_reward"] for s in batch_stats])),
                timeouts=sum(s["timeout"] for s in batch_stats),
            )
            print(metrics, flush=True)
            if run is not None:
                run.log(metrics)

        cpu_weights = {k: v.detach().cpu() for k, v in model.state_dict().items()}
        cpu_critic = {k: v.detach().cpu() for k, v in critic.state_dict().items()}
        result = {
            **saved,
            "weights": cpu_weights,
            "self_play": dict(
                config,
                updates=updates,
                ticks=total_ticks,
                parent=parent_label,
                critic_weights=cpu_critic,
            ),
        }
        result.pop("holdout_bce", None)
        with output.open("xb") as stream:
            torch.save(result, stream)
        print(f"Saved {output}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="parent registry ID (e.g. marth-bc003) or .pt path")
    parser.add_argument("output", type=Path)
    parser.add_argument("--algorithm", choices=["ppo", "reinforce"], default="ppo")
    parser.add_argument("--games", type=int, default=10)
    parser.add_argument("--rollout-games", type=int, default=2, help="games collected per PPO update")
    parser.add_argument("--ppo-epochs", type=int, default=4, help="PPO optimization passes per rollout")
    parser.add_argument("--stage", default="battlefield")
    parser.add_argument("--fighter", help="character ID (default: checkpoint fighter)")
    parser.add_argument("--opponent-checkpoint", help="optional fixed opponent registry ID or .pt path")
    parser.add_argument("--opponent-fighter", help="opponent character ID (default: opponent checkpoint fighter)")
    parser.add_argument("--anchor-opponent-prob", type=float, default=0.25,
                        help="probability of facing the frozen BC anchor instead of mirror self-play")
    parser.add_argument("--stocks", type=int, default=1, help="stocks per match (default: 1)")
    parser.add_argument("--max-ticks", type=int, default=3600)
    parser.add_argument("--lr", type=float, default=3e-5)
    parser.add_argument("--gamma", type=float, default=0.99)
    parser.add_argument("--gae-lambda", type=float, default=0.95)
    parser.add_argument("--clip-eps", type=float, default=0.2)
    parser.add_argument("--kl-coef", type=float, default=0.05, help="KL penalty weight toward frozen BC policy")
    parser.add_argument("--vf-coef", type=float, default=0.5, help="value critic loss weight")
    parser.add_argument("--ent-coef", type=float, default=0.0, help="entropy bonus weight")
    parser.add_argument("--target-kl", type=float, default=0.05, help="early-stop PPO epochs above 1.5x target KL (0 disables)")
    parser.add_argument("--temperature", type=float, default=1.0)
    unfreeze = parser.add_mutually_exclusive_group()
    unfreeze.add_argument("--unfreeze-last", action="store_true", help="also fine-tune the top recurrent block/layer")
    unfreeze.add_argument("--unfreeze-all", action="store_true", help="fine-tune the entire recurrent network")
    parser.add_argument("--workers", type=int, choices=range(1, len(WORKER_PORTS) + 1), default=1,
                        help="parallel AIR worker processes for PPO rollouts (1-4)")
    parser.add_argument("--recycle-every", type=int, default=150,
                        help="restart each AIR rollout worker after N matches to bound Flash heap growth (0 disables)")
    parser.add_argument("--device", choices=["auto", "cuda", "mps", "cpu"], default="auto")
    parser.add_argument("--game-version", help="optional game build version (e.g. 1.4.0.1 or hayven-1.6)")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--wandb-project")
    args = parser.parse_args()
    try:
        train(
            args.source,
            args.output,
            args.games,
            args.max_ticks,
            args.lr,
            args.gamma,
            args.seed,
            args.wandb_project,
            args.stage,
            fighter=args.fighter,
            algorithm=args.algorithm,
            rollout_games=args.rollout_games,
            ppo_epochs=args.ppo_epochs,
            gae_lambda=args.gae_lambda,
            clip_eps=args.clip_eps,
            kl_coef=args.kl_coef,
            vf_coef=args.vf_coef,
            ent_coef=args.ent_coef,
            target_kl=args.target_kl if args.target_kl > 0 else None,
            temperature=args.temperature,
            unfreeze_last=args.unfreeze_last,
            unfreeze_all=args.unfreeze_all,
            anchor_opponent_prob=args.anchor_opponent_prob,
            opponent_checkpoint=args.opponent_checkpoint,
            opponent_fighter=args.opponent_fighter,
            stocks=args.stocks,
            workers=args.workers,
            recycle_every=args.recycle_every,
            device=args.device,
            game_version=args.game_version,
        )
    finally:
        bc.stop_game()


if __name__ == "__main__":
    main()
