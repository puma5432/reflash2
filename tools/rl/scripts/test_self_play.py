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
