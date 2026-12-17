import pytest

torch = pytest.importorskip("torch")
import self_play as sp


def test_zero_sum_and_damage_reset():
    a = dict(me=dict(stocks=1, damage=10), opp=dict(stocks=1, damage=150))
    b = dict(me=dict(stocks=1, damage=30), opp=dict(stocks=0, damage=0))
    assert sp.reward(a, b) == pytest.approx(.8)
    torch.testing.assert_close(sp.returns([0., 1.], .5), torch.tensor([[.5, 1.], [-.5, -1.]]))


@pytest.mark.parametrize("tx_like", [False, True])
@pytest.mark.parametrize("residual", [False, True])
def test_shared_update(residual, tx_like):
    bc = sp.bc
    model = bc.GRUPolicy(hidden_size=16, fixed_settings=True, autoregressive=True,
                         residual_head=residual, tx_like=tx_like)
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
