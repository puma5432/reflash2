import numpy as np
import pytest

torch = pytest.importorskip("torch")
import behavioral_clone as bc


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
