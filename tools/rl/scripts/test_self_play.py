import pytest

torch = pytest.importorskip("torch")
import self_play as sp
import evaluate_mirrors as mirrors


def test_mirror_pairs_swap_seeds_and_players(tmp_path, monkeypatch):
    import csv
    from unittest.mock import MagicMock

    monkeypatch.setattr(torch, "load", lambda path, **kw: path.name)
    monkeypatch.setattr(sp.bc, "restore_model", lambda *args: (MagicMock(), None, args[1]))
    monkeypatch.setattr(sp.bc, "make_player",
                        lambda name, model, ctx, stage, temp, seed: ((name, seed), stage, None))
    monkeypatch.setattr(sp.bc, "PolicyBot", lambda char, act, **kw: act)
    games = []

    def match(players, stage, limit):
        games.append((players[1], players[2], stage))
        return dict(result="p1", ticks=1)

    monkeypatch.setattr(mirrors, "match", match)
    out = tmp_path / "scores.csv"
    mirrors.evaluate(tmp_path / "a", tmp_path / "b", out, "waitingroom", 2, 100, 10)
    assert games[0] == (("a", 100), ("b", 101), "waitingroom")
    assert games[1] == (("b", 101), ("a", 100), "waitingroom")
    assert games[2][0] == ("a", 102)
    with out.open() as stream:
        assert [r["candidate_slot"] for r in csv.DictReader(stream)] == ["1", "2", "1", "2"]


def test_zero_sum_and_damage_reset():
    a = dict(me=dict(stocks=1, damage=10), opp=dict(stocks=1, damage=150))
    b = dict(me=dict(stocks=1, damage=30), opp=dict(stocks=0, damage=0))
    assert sp.reward(a, b) == pytest.approx(.8)
    torch.testing.assert_close(sp.returns([0., 1.], .5), torch.tensor([[.5, 1.], [-.5, -1.]]))


@pytest.mark.parametrize("tx_like", [False, True])
@pytest.mark.parametrize("residual,lstm", [(False, False), (True, False), (False, True)])
def test_shared_update(residual, lstm, tx_like):
    bc = sp.bc
    model = bc.GRUPolicy(hidden_size=16, fixed_settings=True, autoregressive=True,
                         residual_head=residual, lstm_head=lstm, tx_like=tx_like)
    model.requires_grad_(False)
    model.head.requires_grad_(True)
    model.dependencies.requires_grad_(True)
    saved = dict(settings_mask=0, bits=bc.GAME_BITS.tolist(), features=bc.FEATURE_NAMES)
    traces = [[], []]
    for i, trace in enumerate(traces):
        act, _, _ = bc.make_player(saved, model, torch.empty(0), "battlefield", 1.,
                                   i, trajectory=trace)
        for _ in range(4):
            act(torch.zeros(bc.OBS_DIM).numpy())
        assert not trace[0][0][-len(bc.BITS):].any()
        torch.testing.assert_close(trace[1][0][-len(bc.BITS):][bc.GAMEPLAY_COLUMNS], trace[0][1])
    old = model.head.weight.detach().clone()
    optimizer = torch.optim.Adam(model.parameters())
    assert not sp.update(model, optimizer, traces, [0.] * 4, .99)["updated"]
    assert sp.update(model, optimizer, traces, [0., 0., 0., 1.], .99)["grad_norm"] > 0
    assert not torch.equal(old, model.head.weight)


def test_cross_character_evaluation_swaps_fighters_with_seats(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    checkpoints = {
        "peach.pt": {"fighters": ["peach"]},
        "marth.pt": {"fighters": ["marth"]},
    }
    monkeypatch.setattr(torch, "load", lambda path, **kw: checkpoints[path.name])
    restored = []

    def fake_restore(saved, stage, opponent, fighter="marth"):
        restored.append((fighter, opponent, stage))
        return MagicMock(), None, stage

    monkeypatch.setattr(sp.bc, "restore_model", fake_restore)
    monkeypatch.setattr(
        sp.bc,
        "make_player",
        lambda saved, model, ctx, stage, temp, seed: ((saved["fighters"][0], seed), stage, None),
    )
    monkeypatch.setattr(sp.bc, "PolicyBot", lambda char, act, **kw: (char, act))
    seats = []

    def fake_match(players, stage, limit):
        seats.append((players[1][0], players[2][0]))
        return dict(result="p1", ticks=10)

    monkeypatch.setattr(mirrors, "match", fake_match)
    mirrors.evaluate(tmp_path / "peach.pt", tmp_path / "marth.pt", tmp_path / "cross.csv",
                     "battlefield", 1, 50, 100)
    assert restored == [("peach", "marth", "battlefield"), ("marth", "peach", "battlefield")]
    assert seats == [("peach", "marth"), ("marth", "peach")]


def test_gae_and_analytic_bernoulli_kl_stability():
    rewards = torch.tensor([0.0, 0.5, 1.0])
    zeros = torch.zeros_like(rewards)
    adv_mc, vt_mc = sp.compute_gae(rewards, zeros, gamma=0.5, gae_lambda=1.0)
    torch.testing.assert_close(adv_mc, sp.returns([0.0, 0.5, 1.0], 0.5)[0])
    torch.testing.assert_close(vt_mc, adv_mc)

    # Timeout bootstrap propagates V(s_T) through gamma * gae_lambda.
    adv_boot, _ = sp.compute_gae(rewards, zeros, gamma=0.5, gae_lambda=0.8, bootstrap=torch.tensor(2.0))
    assert adv_boot[-1].item() == pytest.approx(1.0 + 0.5 * 2.0)

    logits = torch.tensor([[-40.0, 0.0, 2.5, 40.0]])
    assert sp.bernoulli_kl(logits, logits).item() == pytest.approx(0.0, abs=1e-6)
    shifted = logits + torch.tensor([[0.0, 1.5, -1.0, 0.0]])
    kl = sp.bernoulli_kl(shifted, logits)
    ent = sp.bernoulli_entropy(logits)
    assert torch.isfinite(kl).all() and kl.item() > 0.0
    assert torch.isfinite(ent).all() and ent.item() > 0.0


@pytest.mark.parametrize("tx_like", [False, True])
@pytest.mark.parametrize("unfreeze_last", [False, True])
def test_ppo_bckl_update_and_unfreeze_last(tx_like, unfreeze_last):
    import copy

    bc = sp.bc
    torch.manual_seed(7)
    model = bc.GRUPolicy(
        embed_states=True,
        hidden_size=16,
        layers=2,
        fixed_settings=True,
        autoregressive=True,
        lstm_head=True,
        tx_like=tx_like,
    )
    anchor = copy.deepcopy(model).eval()
    anchor.requires_grad_(False)
    backbone_trainable = sp.configure_trainable(model, unfreeze_last=unfreeze_last)
    assert backbone_trainable is unfreeze_last
    critic = sp.ValueCritic(16)
    params = [p for p in (*model.parameters(), *critic.parameters()) if p.requires_grad]
    optimizer = torch.optim.Adam(params, lr=1e-3)

    saved = dict(
        settings_mask=0,
        bits=bc.GAME_BITS.tolist(),
        features=bc.STATE_FEATURES,
    )
    trajs = []
    for seed_idx, sign in ((0, 1.0), (1, -1.0)):
        trace = []
        act, _, _ = bc.make_player(saved, model, torch.empty(0), "battlefield", 1.0, seed_idx, trajectory=trace)
        obs = torch.zeros(len(bc.STATE_FEATURES)).numpy()
        for _ in range(12):
            act(obs)
        term_in = act.peek_input(obs)
        rew = torch.linspace(0.0, sign, 12)
        trajs.append(
            sp.RolloutTrajectory(
                inputs=torch.stack([p[0] for p in trace]),
                actions=torch.stack([p[1] for p in trace]),
                rewards=rew,
                terminal_input=term_in,
            )
        )

    first_layer_param = (
        model.tx.blocks[0].lstm.weight_hh_l0 if tx_like else model.gru.weight_hh_l0
    ).detach().clone()
    top_layer_param = (
        model.tx.blocks[-1].lstm.weight_hh_l0 if tx_like else model.gru.weight_hh_l1
    ).detach().clone()
    head_before = model.head.weight.detach().clone()

    metrics = sp.ppo_update(
        model,
        critic,
        anchor,
        optimizer,
        trajs,
        ppo_epochs=3,
        chunk_len=5,
        batch_chunks=2,
        kl_coef=0.1,
        target_kl=None,
        backbone_trainable=backbone_trainable,
    )
    assert metrics["updated"] == 1
    assert metrics["ppo_epochs_ran"] == 3
    assert metrics["bc_kl"] >= 0.0
    assert not torch.equal(head_before, model.head.weight)

    first_after = model.tx.blocks[0].lstm.weight_hh_l0 if tx_like else model.gru.weight_hh_l0
    top_after = model.tx.blocks[-1].lstm.weight_hh_l0 if tx_like else model.gru.weight_hh_l1
    assert torch.equal(first_layer_param, first_after)
    if unfreeze_last:
        assert not torch.equal(top_layer_param, top_after)
    else:
        assert torch.equal(top_layer_param, top_after)


def test_load_bot_resets_recurrent_state_on_rematch(tmp_path):
    bc = sp.bc
    model = bc.GRUPolicy(hidden_size=16, fixed_settings=True, tx_like=True)
    ckpt = tmp_path / "bot.pt"
    torch.save(
        dict(
            architecture="tx_like",
            weights=model.state_dict(),
            hidden_size=16,
            layers=2,
            autoregressive=False,
            residual_head=False,
            lstm_head=False,
            match_vocab=None,
            features=bc.FEATURE_NAMES,
            bits=bc.GAME_BITS.tolist(),
            stage="battlefield",
            settings_mask=0,
        ),
        ckpt,
    )
    bot = bc.load_bot(ckpt, opponent="peach", stage="battlefield", temperature=0.0)
    frame = {
        "frame": 1,
        "paused": 0,
        "chars": [
            {"id": 1, "x": -50.0, "y": 0.0, "nxs": 0.0, "nys": 0.0, "facing": 1, "damage": 0.0, "stocks": 4,
             "ground": 1, "jumpCount": 0, "shieldPower": 100.0, "shielding": 0, "hitstun": 0, "atkFrame": 0,
             "atkExec": 0.0, "hanging": 0, "dead": 0, "controls": 0},
            {"id": 2, "x": 50.0, "y": 0.0, "nxs": 0.0, "nys": 0.0, "facing": 0, "damage": 0.0, "stocks": 4,
             "ground": 1, "jumpCount": 0, "shieldPower": 100.0, "shielding": 0, "hitstun": 0, "atkFrame": 0,
             "atkExec": 0.0, "hanging": 0, "dead": 0, "controls": 0},
        ],
    }
    first_pass = [bot.act(frame, 2) for _ in range(5)]
    bot.reset()
    second_pass = [bot.act(frame, 2) for _ in range(5)]
    assert first_pass == second_pass


def test_self_play_recycles_rollout_env_periodically(tmp_path, monkeypatch):
    import numpy as np

    bc = sp.bc
    model = bc.GRUPolicy(hidden_size=16, fixed_settings=True, tx_like=True)
    src = tmp_path / "src.pt"
    out = tmp_path / "out.pt"
    torch.save(
        dict(
            architecture="tx_like",
            weights=model.state_dict(),
            hidden_size=16,
            layers=2,
            autoregressive=False,
            residual_head=False,
            lstm_head=False,
            match_vocab=None,
            features=bc.FEATURE_NAMES,
            bits=bc.GAME_BITS.tolist(),
            stage="battlefield",
            settings_mask=0,
        ),
        src,
    )

    events: list[str] = []

    class FakeEnv:
        def __init__(self, **kwargs):
            events.append("open")
            self.players = kwargs["players"]
            self._tick = 0
            self._last_state = None

        def reset(self, *, players=None, stage=None):
            if players is not None:
                self.players = players
            self._tick = 0
            state = self._frame(0.0)
            self._last_state = state
            return np.zeros(bc.OBS_DIM, dtype=np.float32), {
                "me": {"damage": 0.0, "stocks": 1},
                "opp": {"damage": 0.0, "stocks": 1},
            }

        def _frame(self, opp_dmg: float) -> dict:
            return {
                "frame": self._tick + 1,
                "paused": 0,
                "chars": [
                    {"id": 1, "x": -20.0, "y": 0.0, "nxs": 0.0, "nys": 0.0, "facing": 1, "damage": 0.0,
                     "stocks": 1, "ground": 1, "jumpCount": 0, "shieldPower": 100.0, "shielding": 0,
                     "hitstun": 0, "atkFrame": 0, "atkExec": 0.0, "hanging": 0, "dead": 0, "controls": 0},
                    {"id": 2, "x": 20.0, "y": 0.0, "nxs": 0.0, "nys": 0.0, "facing": 0, "damage": opp_dmg,
                     "stocks": 1 if self._tick < 3 else 0, "ground": 1, "jumpCount": 0, "shieldPower": 100.0,
                     "shielding": 0, "hitstun": 0, "atkFrame": 0, "atkExec": 0.0, "hanging": 0, "dead": 0, "controls": 0},
                ],
            }

        def step(self):
            self._tick += 1
            f = self._frame(float(self._tick * 5))
            self._last_state = f
            for seat, bot in self.players.items():
                if hasattr(bot, "act"):
                    bot.act(f, seat)
            done = self._tick >= 3
            return (
                np.zeros(bc.OBS_DIM, dtype=np.float32),
                0.0,
                done,
                False,
                {
                    "me": {"damage": 0.0, "stocks": 1},
                    "opp": {"damage": float(self._tick * 5), "stocks": 0 if done else 1},
                },
            )

        def close(self):
            events.append("close")

    monkeypatch.setattr(bc, "SSF2Env", FakeEnv)
    monkeypatch.setattr(bc, "stop_game", lambda: events.append("stop"))

    sp.train(
        src,
        out,
        games=5,
        max_ticks=20,
        lr=1e-4,
        gamma=0.99,
        seed=0,
        project=None,
        rollout_games=2,
        ppo_epochs=1,
        recycle_every=2,
        device="cpu",
    )
    # 5 games with recycle_every=2: initial open + recycled before game 3 and before game 5 = 3 opens!
    assert events.count("open") == 3
    assert out.is_file()


def test_evaluate_mirrors_visible_disables_coalesce_inputs(monkeypatch):
    captured = {}

    class FakeVisibleEnv:
        def __init__(self, **kwargs):
            # Validate via real SSF2Env parameter rules that lockstep_mode='render' + coalesce_inputs don't conflict!
            if kwargs.get("coalesce_inputs") and kwargs.get("lockstep_mode") != "synchronous":
                raise ValueError("coalesce_inputs requires synchronous lockstep")
            captured.update(kwargs)

        def reset(self):
            return None, {"me": {"id": 1, "x": -50.0, "damage": 0.0, "stocks": 1},
                          "opp": {"id": 2, "x": 50.0, "damage": 0.0, "stocks": 1}}

        def step(self):
            return None, 0.0, True, False, {"me": {"id": 1, "x": -40.0, "damage": 0.0, "stocks": 1},
                                            "opp": {"id": 2, "x": 40.0, "damage": 25.0, "stocks": 0}}

        def close(self):
            pass

    monkeypatch.setattr(mirrors.bc, "SSF2Env", FakeVisibleEnv)
    res = mirrors.match({1: "p1", 2: "p2"}, "battlefield", 10, visible=True)
    assert captured["lockstep_mode"] == "render"
    assert captured["coalesce_inputs"] is False
    assert captured["visible"] is True
    assert res["result"] == "p1"


