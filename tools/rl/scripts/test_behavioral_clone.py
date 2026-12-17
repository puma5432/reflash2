import numpy as np
import pytest

torch = pytest.importorskip("torch")
import behavioral_clone as bc


@pytest.mark.parametrize("fixed", [False, True])
def test_residual_head(fixed):
    model = bc.GRUPolicy(True, hidden_size=16, fixed_settings=fixed, residual_head=True,
                         motion_size=4, geometry=True, context_dim=3)
    head = model.dependencies
    previous = torch.randint(2, (2, 4, len(bc.BITS))).float()
    x = torch.cat((torch.zeros(2, 4, len(bc.MOVE_FEATURES) + 8), previous, torch.ones(2, 4, 3)), -1)
    base, _ = model(x)
    expected = previous[..., bc.GAMEPLAY_COLUMNS] if fixed else previous
    torch.testing.assert_close(base[..., head.width:], expected)
    with torch.no_grad():
        head.updates.normal_()
    targets = torch.zeros_like(expected)
    logits = head(base, targets)
    changed = targets.clone()
    changed[..., head.order[1]] = 1
    other = head(base, changed)
    torch.testing.assert_close(logits[..., head.order[:2]], other[..., head.order[:2]])
    assert not torch.equal(logits[..., head.order[2]], other[..., head.order[2]])
    generated = model.generate(base)
    assert torch.equal(generated, (head(base, generated) >= 0).float())
    logits.sum().backward()
    assert head.updates.grad.abs().sum() > 0
    assert model.head.weight.grad.abs().sum() > 0


@pytest.mark.parametrize("residual", [False, True])
def test_tracked_gru_roundtrip(tmp_path, monkeypatch, residual):
    from unittest.mock import MagicMock
    import sys
    sdk = MagicMock()
    monkeypatch.setitem(sys.modules, "wandb", sdk)
    x = torch.zeros(4, bc.OBS_DIM)
    y = torch.zeros(4, len(bc.BITS))
    pair = x, y, y.bool().numpy(), "battlefield"
    cp = tmp_path / "model.pt"
    bc.train_gru([pair], pair, ["train"], "test", cp, 2, autoregressive=True,
                 fixed_settings=True, hidden_size=32, layers=3, wandb_project="test",
                 residual_head=residual)
    run = sdk.init.return_value.__enter__.return_value
    rows = [call.args[0] for call in run.log.call_args_list]
    assert [r["epoch"] for r in rows] == [1, 2]
    assert all(r["train/bce"] > 0 and r["holdout/bce"] > 0 for r in rows)
    assert rows[-1]["holdout/new_press_hits"] == 0
    sdk.init.return_value.__exit__.assert_called_once()
    assert torch.load(cp, weights_only=True)["weights"]["gru.weight_hh_l2"].shape == (96, 32)
    predict, _ = bc.load_policy(cp)
    assert isinstance(predict(x[0].numpy()), int)


def test_tx_like_streaming_and_lane_selection():
    net = bc.TransformerLike(7, 16, 3)
    x = torch.randn(3, 9, 7)
    full, final = net(x)
    prefix, state = net(x[:, :4])
    lanes = [2, 0]
    steps = []
    state = state[:, lanes].detach()
    for tick in x[lanes, 4:].split(1, dim=1):
        out, state = net(tick, state)
        steps.append(out)
    torch.testing.assert_close(prefix, full[:, :4])
    torch.testing.assert_close(torch.cat(steps, 1), full[lanes, 4:])
    torch.testing.assert_close(state, final[:, lanes])
    full.square().mean().backward()
    for block in net.blocks:
        assert block.lstm.weight_hh_l0.grad.abs().sum() > 0
        assert block.ff[-1].weight.grad.abs().sum() > 0


def test_tx_like_checkpoint(tmp_path):
    path = tmp_path / "tx.pt"
    y = torch.zeros(83, len(bc.BITS))
    pair = torch.randn(83, bc.OBS_DIM), y, y.bool().numpy(), "battlefield"
    bc.train_gru([pair], pair, ["a"], "b", path, 1, tx_like=True, stateful=True,
                 fixed_settings=True, hidden_size=16, layers=3, autoregressive=True)
    assert torch.load(path, weights_only=True)["architecture"] == "tx_like"
    act, _ = bc.load_policy(path)
    assert isinstance(act(pair[0][0].numpy()), int)


def test_best_checkpoint_preserves_earlier_epoch_without_tracking(tmp_path, monkeypatch):
    cp = tmp_path / "model.pt"
    x = torch.zeros(4, bc.OBS_DIM)
    y = torch.zeros(4, len(bc.BITS))
    pair = x, y, y.bool().numpy(), "battlefield"
    original = torch.nn.BCEWithLogitsLoss.forward
    losses = iter([0.4, 0.2, 0.3])

    def controlled_loss(self, logits, targets):
        if torch.is_inference_mode_enabled():
            return torch.tensor(next(losses))
        return original(self, logits, targets)

    monkeypatch.setattr(torch.nn.BCEWithLogitsLoss, "forward", controlled_loss)
    bc.train_gru([pair], pair, ["train"], "test", cp, 3, hidden_size=16, save_best=True)
    best_path = tmp_path / "model.best.pt"
    best = torch.load(best_path, weights_only=True)
    final = torch.load(cp, weights_only=True)
    assert best["epochs"] == 2 and best["holdout_bce"] == pytest.approx(0.2)
    assert final["epochs"] == 3 and final["holdout_bce"] == pytest.approx(0.3)
    assert not torch.equal(best["weights"]["head.bias"], final["weights"]["head.bias"])
    bc.load_policy(best_path)


def test_motion_vocabulary_cache_and_embeddings(tmp_path):
    from types import SimpleNamespace
    frame = {"chars": [{"id": 1, "animation": "idle", "move": None, "frameNum": 8},
                       {"id": 2, "animation": "fair", "move": "fair", "frameNum": 3}]}
    assert bc.motion_row(frame, 2) == ("fair", "idle", "fair", "", 3, 8)
    vocab = {"": 1}
    assert bc.motion_ids(["fair", "idle"], vocab, True) == [2, 3]
    assert bc.motion_ids(["idle", "unseen", ""], vocab, False) == [3, 0, 1]
    assert "unseen" not in vocab
    x = torch.zeros(3, len(bc.MOVE_FEATURES))
    x[:, -6:] = torch.tensor([2, 3, 2, 1, 3/60, 8/60])
    y = torch.zeros(3, len(bc.BITS))
    path = tmp_path / "motions.npz"
    bc.save_capture(path, (x, y, y.bool().numpy(), "battlefield"), motion=list(vocab))
    labels = []
    replay = SimpleNamespace(frame_count=4, match_settings=SimpleNamespace(stage="battlefield"))
    pairs = bc.load_capture(path, replay, embed_states=True, motion=labels)
    assert labels == list(vocab)
    torch.testing.assert_close(pairs[0], x)
    model = bc.GRUPolicy(True, motion_size=4)
    logits, _ = model(bc.sequence_inputs(pairs)[None])
    logits.sum().backward()
    assert model.motion_embedding.weight.grad.abs().sum(1).nonzero().flatten().tolist() == [1, 2, 3]
    del frame["chars"][0]["move"]
    with pytest.raises(ValueError, match="rebuild"):
        bc.motion_row(frame, 2)


def test_mirror_offset_stage_and_directional_labels():
    x = torch.zeros(2, len(bc.STATE_FEATURES))
    x[:, 0] = .25
    x[:, 16] = 1.5
    x[:, 2] = .1
    x[:, 4] = 1
    x[:, 20] = -1
    x[:, 32] = 1
    x[:, 35] = 1
    x[:, -2:] = 9
    names = [bc.BIT_NAMES[b] for b in bc.BITS]
    prev = np.zeros((2, len(names)), dtype=bool)
    prev[:, names.index("LEFT")] = True
    y = torch.zeros(2, len(names))
    y[:, names.index("C_RIGHT")] = 1
    pairs = x, y, prev, "waitingroom"
    mx, my, mp, stage = bc.mirror_replay(pairs)
    assert mx[0, 0].item() == pytest.approx((150.6 + 661.8 - 100) / 400)
    assert mx[0, 2].item() == pytest.approx(-.1)
    assert mx[0, [4, 20, 32, 35, 38]].tolist() == [-1, 1, -1, 1, 9]
    assert mp[:, names.index("RIGHT")].all() and my[:, names.index("C_LEFT")].all()
    g = bc.ledge_features(x, stage)
    assert g.shape == (2, 8) and g[0, 3] == 1 and g[0, 7] == 0
    torch.testing.assert_close(bc.ledge_features(mx, stage), g[:, [1, 0, 2, 3, 5, 4, 6, 7]])
    restored = bc.mirror_replay((mx, my, mp, stage))
    torch.testing.assert_close(restored[0], x)
    torch.testing.assert_close(restored[1], y)
    np.testing.assert_array_equal(restored[2], prev)
    with pytest.raises(ValueError, match="Mirroring"):
        bc.mirror_replay((x, y, prev, "smashville"))


def test_geometry_train_and_reload(tmp_path):
    x = torch.zeros(10, len(bc.STATE_FEATURES))
    bc.unclip_positions(x[0].numpy(), {"chars": [{"id": 1, "x": 700, "y": 200},
                                               {"id": 2, "x": 120, "y": 500}]}, 2)
    assert x[0, 16] == 1.75 and x[0, 1] == 1.25
    y = torch.zeros(10, len(bc.BITS))
    pair = x, y, y.bool().numpy(), "waitingroom"
    cp = tmp_path / "geo.pt"
    bc.train_gru([pair], pair, ["train"], "test", cp, 1, opponents=["lloyd"],
                 mirror=True, geometry=True, stateful=True, fixed_settings=True)
    predict, stage = bc.load_policy(cp)
    assert stage == "waitingroom" and isinstance(predict(x[0].numpy()), int)
    with pytest.raises(ValueError, match="ledges"):
        bc.load_policy(cp, stage="unknown")


def test_stateful_training_and_fixed_settings(tmp_path, monkeypatch):
    def replay(n, setting):
        prev = np.zeros((n, len(bc.BITS)), dtype=bool)
        prev[:, bc.BITS == setting] = True
        return torch.zeros(n, bc.OBS_DIM), torch.tensor(prev).float(), prev, "battlefield"

    calls = []
    forward = bc.GRUPolicy.forward

    def trace(self, inputs, hidden=None):
        output, final = forward(self, inputs, hidden)
        if self.training:
            calls.append((inputs, hidden, final.detach()))
        return output, final

    monkeypatch.setattr(bc.GRUPolicy, "forward", trace)
    checkpoint = tmp_path / "fixed.pt"
    setting = int(bc.SETTING_BITS[0])
    holdout = replay(200, 0)
    bc.train_gru([replay(81, setting), replay(10, 0)], holdout, ["a", "b"], "c",
                 checkpoint, 2, stateful=True, fixed_settings=True, autoregressive=True)
    assert len(calls) == 4
    for first, second in zip(calls[::2], calls[1::2]):
        assert first[1] is None
        lane = int(first[0][:, 0, bc.OBS_DIM:].sum(1).argmax())
        assert not second[1].requires_grad
        torch.testing.assert_close(second[1], first[2][:, lane:lane + 1])
    predict, _ = bc.load_policy(checkpoint, temperature=1)
    for _ in range(20):
        assert predict(np.zeros(bc.OBS_DIM, np.float32)) & int(bc.SETTING_BITS.sum()) == setting
    holdout[1][-1, ~bc.GAMEPLAY_COLUMNS] = 1
    with pytest.raises(ValueError, match="constant"):
        bc.controller_profile(holdout)


def test_causal_buttons_and_generation():
    head = bc.ButtonDependencies()
    with torch.no_grad():
        head.weights.fill_(4)
    base = torch.full((2, 3, len(bc.BITS)), -2.)
    base[..., head.order[0]] = 1
    teacher = torch.zeros_like(base)
    teacher[..., head.order[1]] = 1
    logits = head(base, teacher)
    assert torch.equal(logits[..., head.order[:2]], base[..., head.order[:2]])
    assert (logits[..., head.order[2:]] > 0).all()
    generated = head.generate(base, 0, None)
    assert generated.bool().all()
    assert torch.equal(generated, (head(base, generated) >= 0).float())


def test_context_is_train_only_and_handles_unknowns():
    vocab = bc.match_vocab([("dreamland", "fox"), ("battlefield", "lloyd")])
    assert vocab == {"stages": ["battlefield", "dreamland"], "opponents": ["fox", "lloyd"]}
    assert bc.match_features(vocab, "dreamland", "lloyd").tolist() == [0, 1, 0, 1]
    assert bc.match_features(vocab, "unknown", "fox").tolist() == [0, 0, 1, 0]


def test_combined_policy_uses_selected_match_and_feedback(tmp_path):
    vocab = bc.match_vocab([("dreamland", "fox"), ("battlefield", "lloyd")])
    model = bc.GRUPolicy(True, autoregressive=True, context_dim=4)
    with torch.no_grad():
        model.dependencies.weights.fill_(-1.)
    path = tmp_path / "combined.pt"
    torch.save(dict(architecture="gru", autoregressive=True, match_vocab=vocab,
                    features=bc.STATE_FEATURES, bits=bc.BITS.tolist(), stage="battlefield",
                    weights=model.state_dict()), path)
    predict, stage = bc.load_policy(path, 1., 7, stage="dreamland", opponent="fox")
    assert stage == "dreamland"
    obs = np.zeros(len(bc.STATE_FEATURES), dtype=np.float32)
    previous = torch.zeros(len(bc.BITS))
    generator = torch.Generator().manual_seed(7)
    hidden = None
    with torch.no_grad():
        for _ in range(5):
            inputs = torch.cat((bc.features(obs), previous, torch.tensor([0., 1., 1., 0.])))
            logits, hidden = model(inputs[None, None], hidden)
            previous = model.generate(logits[0, 0], 1., generator)
            assert predict(obs) == int(bc.BITS[previous.bool().numpy()].sum())


def test_action_states_follow_player_perspective():
    frame = {"chars": [{"id": 1, "state": 0}, {"id": 2, "state": 58}]}
    assert bc.action_states(frame, 2) == (58, 0)
    del frame["chars"][0]["state"]
    with pytest.raises(ValueError, match="rebuild"):
        bc.action_states(frame, 2)


def test_both_state_embeddings_learn_and_reload(tmp_path):
    model = bc.GRUPolicy(embed_states=True)
    obs = np.zeros(len(bc.STATE_FEATURES), dtype=np.float32)
    obs[-2:] = [0, 58]
    inputs = torch.cat((bc.features(obs), torch.zeros(len(bc.BITS))))
    logits, _ = model(inputs[None, None])
    assert model.gru.input_size == 38 + 32 + 19
    assert logits.shape == (1, 1, 19)
    logits.sum().backward()
    grad = model.state_embedding.weight.grad
    assert grad.shape == (59, 16)
    assert grad.abs().sum(1).nonzero().flatten().tolist() == [0, 58]
    path = tmp_path / "states.pt"
    torch.save(dict(architecture="gru", bits=bc.BITS.tolist(), features=bc.STATE_FEATURES,
                    stage="battlefield", weights=model.state_dict()), path)
    predict, _, builder = bc._load_player(path, 0.0, 0)
    assert builder is bc.state_observation
    assert predict(obs) == int(bc.BITS[(logits[0, 0] >= 0).numpy()].sum())


def test_windows_preserve_history_and_replay_boundaries():
    def replay(n, value):
        x = torch.full((n, bc.OBS_DIM), float(value))
        buttons = torch.zeros(n + 1, len(bc.BITS))
        buttons[1::2, 0] = 1
        return x, buttons[1:], buttons[:-1].bool().numpy(), "battlefield"

    x, y, valid = bc.sequence_windows([replay(81, 1), replay(2, 2)])
    assert x.shape == (3, 80, bc.OBS_DIM + len(bc.BITS))
    assert valid.sum(1).tolist() == [80, 1, 2]
    assert x[:, 0, 0].tolist() == [1, 1, 2]
    assert torch.equal(x[..., bc.OBS_DIM][valid], 1 - y[..., 0][valid])


@pytest.mark.parametrize("temperature", [0.0, 1.0])
def test_gru_playback_matches_stepwise_feedback(tmp_path, temperature):
    model = bc.GRUPolicy().eval()
    path = tmp_path / "policy.pt"
    torch.save(dict(architecture="gru", bits=bc.BITS.tolist(), features=bc.FEATURE_NAMES,
                    stage="battlefield", weights=model.state_dict()), path)
    predict, stage = bc.load_policy(path, temperature, 42)
    assert stage == "battlefield"
    generator = torch.Generator().manual_seed(42)
    hidden = None
    previous = torch.zeros(len(bc.BITS))
    for i in range(6):
        obs = np.full(bc.OBS_DIM, i / 10, dtype=np.float32)
        with torch.no_grad():
            logits, hidden = model(torch.cat((bc.features(obs), previous))[None, None], hidden)
            scores = logits[0, 0]
            previous = (torch.bernoulli(scores.sigmoid(), generator=generator)
                        if temperature else (scores >= 0).float())
        assert predict(obs) == int(bc.BITS[previous.bool().numpy()].sum())


@pytest.mark.parametrize("bits", [bc.LEGACY_BITS, bc.BITS.tolist()])
def test_existing_mlp_checkpoint(tmp_path, bits):
    model = bc.make_model(len(bits))
    path = tmp_path / "legacy.pt"
    torch.save(dict(bits=bits, features=bc.FEATURE_NAMES, stage="battlefield",
                    weights=model.state_dict()), path)
    predict, _ = bc.load_policy(path)
    obs = np.zeros(bc.OBS_DIM, dtype=np.float32)
    assert predict(obs) == sum(bit for bit, score in zip(bits, model(bc.features(obs))) if score >= 0)
