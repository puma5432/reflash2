import numpy as np
import pytest

torch = pytest.importorskip("torch")
import behavioral_clone as bc
import hayven_train as hayven


def test_hayven_rollback_and_nonpeach_targets(tmp_path):
    import json
    import struct
    import zlib
    from ssf2_rl.game.controls import ATTACK, RIGHT, LEFT

    path = tmp_path / "match.ssfrec"
    players = [dict(character=c, human=True, exist=True) for c in ("peach", "sheik")]
    header = json.dumps(dict(formatVersion=2, gameplayHz=30, frameCount=4, playerCount=4,
                             matchSettings=dict(stage="battlefield"), playerSettings=players)).encode()
    raw = struct.pack(">H", len(header)) + header + struct.pack(">4sII", b"INPT", 4, 4)
    for mask in (0, RIGHT, ATTACK, LEFT):
        raw += struct.pack(">4I", LEFT, mask, 0, 0)
    raw += struct.pack(">4sI4sI", b"CHKP", 0, b"VERI", 5)
    for tick, pos in ((1, 1), (2, 9), (2, 20), (3, 30), (4, 40)):
        raw += struct.pack(">II17f", tick, 17, 2, *([0] * 8), pos, 0, 0, 0, 0, 3, 1, 4)
    path.write_bytes(zlib.compress(raw))
    players, stage, inputs, states = hayven.decode(path)
    (slot, (x, y, prev, _)), = hayven.examples(players, stage, inputs, states)
    assert slot == 1
    assert x[1, 0].item() == pytest.approx(.05)
    np.testing.assert_array_equal(y.numpy(), bc.encode_inputs(np.array([RIGHT, ATTACK, LEFT])))
    np.testing.assert_array_equal(prev, bc.encode_inputs(np.array([0, RIGHT, ATTACK])))
    players[0]["character"] = "lloyd"
    assert [slot for slot, _ in hayven.examples(players, stage, inputs, states)] == [0, 1]
    players[1]["character"] = "peach"
    assert [slot for slot, _ in hayven.examples(players, stage, inputs, states)] == [0]
    path.write_bytes(zlib.compress(raw[:-1]))
    with pytest.raises(ValueError, match="length"):
        hayven.decode(path)


def test_resume_matches_uninterrupted_training(tmp_path):
    x = torch.randn(165, bc.OBS_DIM)
    y = torch.zeros(165, len(bc.BITS))
    pair = x, y, y.bool().numpy(), "battlefield"

    def run(name, epochs, **kwargs):
        torch.manual_seed(9)
        output = tmp_path / name
        bc.train_gru([pair], pair, ["a"], "b", output, epochs, hidden_size=8,
                     batch_size=1, eval_every=2, save_best=True, **kwargs)
        return torch.load(output, weights_only=True)["weights"]

    expected = run("full.pt", 3)
    run("split.pt", 1, save_latest=True)
    actual = run("split.pt", 3, resume=tmp_path / "split.latest.pt")
    assert all(torch.equal(actual[key], value) for key, value in expected.items())
    with pytest.raises(ValueError, match="matching"):
        run("wrong.pt", 4, resume=tmp_path / "split.latest.pt", stateful=True)


def test_colab_export(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from zipfile import ZipFile

    paths = [tmp_path / name for name in ("train.ssfrec", "test.ssfrec")]
    for path in paths:
        path.write_bytes(path.name.encode())
    replay = SimpleNamespace(match_settings=SimpleNamespace(stage="battlefield"))
    monkeypatch.setattr(bc.SSFRec, "from_path", lambda path: replay)
    monkeypatch.setattr(bc, "marth_match", lambda *_: [(0, "lloyd")])
    monkeypatch.setattr(bc, "SSF2Env", lambda **kwargs: SimpleNamespace(close=lambda: None))
    y = torch.zeros(4, len(bc.BITS))
    pair = torch.zeros(4, bc.OBS_DIM), y, y.bool().numpy(), "battlefield"
    monkeypatch.setattr(bc, "collect", lambda *args, **kwargs: pair)
    output = tmp_path / "ssf2.zip"
    bc.train(paths[:1], paths[1], output, cache_dir=tmp_path / "cache", colab_zip=True, stateful=True)
    with ZipFile(output) as archive:
        config = json.loads(archive.read("training.json"))
        assert "--stateful" in config["flags"]
        assert [archive.read(p) for p in config["replays"]] == [p.read_bytes() for p in reversed(paths)]
        assert "ssf2_rl/__init__.py" in archive.namelist()
        assert "behavioral_clone.py" in archive.namelist()
        assert len([p for p in archive.namelist() if p.endswith(".npz")]) == 2


def test_cpu_marth_selection(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    path = tmp_path / "mirror.ssfrec"
    human = SimpleNamespace(exist=True, human=True, character="marth")
    cpu = SimpleNamespace(exist=True, human=False, character="marth")
    empty = SimpleNamespace(exist=True, human=False, character=None)
    replay = MagicMock(spec=bc.SSFRec)
    replay.player_settings = [cpu, empty, human]
    assert bc.marth_match(replay, path) == [(2, "marth")]
    replay.player_settings = [human, cpu]
    assert bc.marth_match(replay, path) == [(0, "marth")]
    replay.player_settings = [human, human]
    assert bc.marth_match(replay, path) == [(0, "marth"), (1, "marth")]
    for players in ([cpu, cpu], [human, cpu, cpu]):
        replay.player_settings = players
        with pytest.raises(ValueError, match="at least one human Marth"):
            bc.marth_match(replay, path)


def test_mirror_capture_uses_each_players_controls(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    players = [SimpleNamespace(exist=True, human=True, character="marth") for _ in range(2)]
    streams = [[0, 1, 1, 0, 0, 1], [0, 2, 2, 0, 0, 2]]
    replay = SimpleNamespace(player_settings=players, optimized=False, frame_count=6,
                             controls_for_player=lambda slot: streams[slot],
                             match_settings=SimpleNamespace(stage="battlefield"))
    monkeypatch.setattr(bc.SSFRec, "from_path", lambda _: replay)
    frames = [{"frame": i, "chars": [{}, {}]} for i in range(1, 7)]

    class Episode:
        def __init__(self):
            self.frames = frames

        def __len__(self):
            return len(self.frames)

        def to_bc_dataset(self, player_id):
            return (np.full((6, bc.OBS_DIM), player_id, dtype=np.float32),
                    np.array(streams[player_id - 1]))

    env = MagicMock(spec=bc.SSF2Env)
    env.replay_ssfrec.return_value = Episode()
    for slot in (0, 1):
        x, y, previous, _ = bc.collect(env, tmp_path / "mirror.ssfrec", slot=slot)
        assert x[:, 0].tolist() == [slot + 1] * 5
        expected = bc.encode_inputs(np.array(streams[slot]))
        np.testing.assert_array_equal(y.numpy(), expected[1:])
        np.testing.assert_array_equal(previous, expected[:-1])


def test_mirror_cache_export_and_training_split(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from zipfile import ZipFile

    mirror, holdout = (tmp_path / name for name in ("mirror.ssfrec", "holdout.ssfrec"))
    mirror.write_bytes(b"mirror")
    holdout.write_bytes(b"holdout")
    human = SimpleNamespace(exist=True, human=True, character="marth")
    lloyd = SimpleNamespace(exist=True, human=True, character="lloyd")
    def replay(players):
        return SimpleNamespace(player_settings=players, frame_count=5,
                               match_settings=SimpleNamespace(stage="battlefield"))
    monkeypatch.setattr(bc.SSFRec, "from_path",
                        lambda path: replay([human, human] if path == mirror else [human, lloyd]))
    monkeypatch.setattr(bc, "SSF2Env", lambda **kwargs: SimpleNamespace(close=lambda: None))
    calls = []

    def collect(env, path, *, slot, **kwargs):
        calls.append((path, slot))
        y = torch.zeros(4, len(bc.BITS))
        return torch.full((4, bc.OBS_DIM), float(slot + 1)), y, y.bool().numpy(), "battlefield"

    monkeypatch.setattr(bc, "collect", collect)
    archive_path = tmp_path / "export.zip"
    cache = tmp_path / "cache"
    bc.train([mirror], holdout, archive_path, mixed_opponents=True, cache_dir=cache, colab_zip=True)
    assert calls == [(mirror, 0), (mirror, 1), (holdout, 0)]
    with ZipFile(archive_path) as archive:
        config = json.loads(archive.read("training.json"))
        assert len(config["replays"]) == 2
        assert len([name for name in archive.namelist() if name.endswith(".npz")]) == 3

    def train_gru(training, validation, names, holdout_name, checkpoint, epochs, **kwargs):
        assert [x[0, 0].item() for x, *_ in training] == [1, 2]
        assert validation[0][0, 0].item() == 1
        assert names == [mirror.name] and holdout_name == holdout.name
        assert kwargs["opponents"] == ["marth", "marth"]

    monkeypatch.setattr(bc, "train_gru", train_gru)
    monkeypatch.setattr(bc, "SSF2Env", lambda **kwargs: pytest.fail("cache-only launched game"))
    bc.train([mirror], holdout, tmp_path / "model.pt", mixed_opponents=True, cache_dir=cache,
             cache_only=True, gru_epochs=1, match_context=True)
    with pytest.raises(ValueError, match="duplicate training replay"):
        bc.train([holdout], holdout, tmp_path / "duplicate.pt", mixed_opponents=True)


def test_multiversion_directory_discovery_and_version_switching(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from ssf2_rl.game.launcher import descriptor_version

    xml = tmp_path / "application.xml"
    xml.write_text("<application><versionNumber>001.310.002</versionNumber></application>")
    assert descriptor_version(xml) == "1.3.1.2"
    xml.write_text("<application><versionNumber>001.400.001</versionNumber></application>")
    assert descriptor_version(xml) == "1.4.0.1"

    dir_old = tmp_path / "replays_1312"
    dir_new = tmp_path / "replays_1401"
    dir_old.mkdir()
    dir_new.mkdir()
    holdout = dir_new / "00_holdout.ssfrec"
    r_old = dir_old / "01_old_fd.ssfrec"
    r_afk = dir_old / "02_afk.ssfrec"
    r_unavail = dir_old / "03_1400.ssfrec"
    r_new = dir_new / "04_new_bf.ssfrec"
    for p in (holdout, r_old, r_afk, r_unavail, r_new):
        p.write_bytes(p.name.encode())

    human = SimpleNamespace(exist=True, human=True, character="marth")
    lloyd = SimpleNamespace(exist=True, human=True, character="lloyd")
    fox = SimpleNamespace(exist=True, human=True, character="fox")

    def fake_replay(path):
        streams = {
            r_afk: [0, 6],
        }
        stream = streams.get(path, [0, 2, int(bc.GAME_BITS[0]), 2, 0, 2])
        ver = "1.4.0.0" if path == r_unavail else ("1.3.1.2" if path.parent == dir_old else "1.4.0.1")
        stage = "finaldestination" if path == r_old else "battlefield"
        opp = lloyd if path == holdout else fox
        return SimpleNamespace(
            version=ver,
            player_settings=[human, opp],
            optimized=True,
            frame_count=6,
            controls_for_player=lambda slot, s=stream: s,
            match_settings=SimpleNamespace(stage=stage),
        )

    monkeypatch.setattr(bc.SSFRec, "from_path", fake_replay)
    monkeypatch.setattr(bc, "has_payload", lambda ver: ver in {"1.3.1.2", "1.4.0.1"})
    launched_versions = []

    def fake_env(**kwargs):
        launched_versions.append(kwargs.get("game_version"))
        return SimpleNamespace(version=kwargs.get("game_version"), close=lambda: None)

    monkeypatch.setattr(bc, "SSF2Env", fake_env)
    monkeypatch.setattr(bc, "stop_game", lambda: None)
    captured_versions = []

    def fake_collect(env, path, *, slot, **kwargs):
        captured_versions.append((env.version, path.name, slot))
        stage = "finaldestination" if path == r_old else "battlefield"
        y = torch.zeros(5, len(bc.BITS))
        val = 1.0 if path == r_old else (2.0 if path == r_new else 3.0)
        return torch.full((5, len(bc.STATE_FEATURES)), val), y, y.bool().numpy(), stage

    monkeypatch.setattr(bc, "collect", fake_collect)
    seen_training = {}

    def fake_train_gru(training, validation, names, holdout_name, checkpoint, epochs, **kwargs):
        seen_training["vals"] = [x[0, 0].item() for x, *_ in training]
        seen_training["val_holdout"] = validation[0][0, 0].item()
        seen_training["names"] = names

    monkeypatch.setattr(bc, "train_gru", fake_train_gru)
    cache = tmp_path / "cache"
    bc.train([dir_old, dir_new], holdout, tmp_path / "mixed.pt",
             mixed_opponents=True, cache_dir=cache, gru_epochs=1,
             embed_states=True, geometry=True, mirror=True, fixed_settings=True)
    # Uncached captures group 1.3.1.2 together then 1.4.0.1 (r_new + holdout), launching once per version.
    assert launched_versions == ["1.3.1.2", "1.4.0.1"]
    assert captured_versions == [
        ("1.3.1.2", r_old.name, 0),
        ("1.4.0.1", r_new.name, 0),
        ("1.4.0.1", holdout.name, 0),
    ]
    assert seen_training["vals"] == [1.0, 2.0]
    assert seen_training["val_holdout"] == 3.0
    assert seen_training["names"] == [r_old.name, r_new.name]

    # Version filter selects only 1.3.1.2 from cache without launching any game.
    monkeypatch.setattr(bc, "SSF2Env", lambda **kwargs: pytest.fail("should use cache"))
    bc.train([dir_old, dir_new], holdout, tmp_path / "old_only.pt",
             mixed_opponents=True, cache_dir=cache, cache_only=True, gru_epochs=1,
             embed_states=True, geometry=True, mirror=True, fixed_settings=True,
             versions=("1.3.1.2",))
    assert seen_training["names"] == [r_old.name]


def test_random_cpu_uses_unknown_context():
    vocab = bc.match_vocab([("battlefield", "random"), ("battlefield", "marth")])
    assert vocab["opponents"] == ["marth"]
    assert bc.match_features(vocab, "battlefield", "random").tolist() == [1., 0.]


@pytest.mark.parametrize("fixed", [False, True])
@pytest.mark.parametrize("lstm", [False, True])
def test_conditioned_head(fixed, lstm):
    model = bc.GRUPolicy(True, hidden_size=16, fixed_settings=fixed, residual_head=not lstm,
                         lstm_head=lstm,
                         motion_size=4, geometry=True, context_dim=3)
    head = model.dependencies
    previous = torch.randint(2, (2, 4, len(bc.BITS))).float()
    x = torch.cat((torch.zeros(2, 4, len(bc.MOVE_FEATURES) + 8), previous, torch.ones(2, 4, 3)), -1)
    base, _ = model(x)
    expected = previous[..., bc.GAMEPLAY_COLUMNS] if fixed else previous
    torch.testing.assert_close(base[..., head.width:], expected)
    if not lstm:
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
    updates = head.cell.weight_hh if lstm else head.updates
    assert updates.grad.abs().sum() > 0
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


@pytest.mark.parametrize("lstm", [False, True])
def test_tx_like_checkpoint(tmp_path, lstm):
    path = tmp_path / "tx.pt"
    y = torch.zeros(83, len(bc.BITS))
    pair = torch.randn(83, bc.OBS_DIM), y, y.bool().numpy(), "battlefield"
    bc.train_gru([pair], pair, ["a"], "b", path, 1, tx_like=True, stateful=True,
                 fixed_settings=True, hidden_size=16, layers=3, autoregressive=not lstm,
                 lstm_head=lstm)
    assert torch.load(path, weights_only=True)["architecture"] == "tx_like"
    act, _ = bc.load_policy(path)
    assert isinstance(act(pair[0][0].numpy()), int)


def test_conflicting_heads():
    with pytest.raises(ValueError, match="mutually exclusive"):
        bc.GRUPolicy(lstm_head=True, residual_head=True)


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
    x[:, bc.FEATURE_NAMES.index("opp_proj_active")] = 1
    x[:, bc.FEATURE_NAMES.index("opp_proj_dx")] = .5
    x[:, bc.FEATURE_NAMES.index("opp_proj_dy")] = -.25
    x[:, bc.FEATURE_NAMES.index("opp_proj_vx")] = -.4
    x[:, bc.FEATURE_NAMES.index("me_proj_dx")] = -.75
    x[:, bc.FEATURE_NAMES.index("me_proj_vx")] = .8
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
    assert mx[0, [4, 20, 32, 35, bc.OBS_DIM]].tolist() == [-1, 1, -1, 1, 9]
    assert mx[0, bc.FEATURE_NAMES.index("opp_proj_dx")].item() == pytest.approx(-.5)
    assert mx[0, bc.FEATURE_NAMES.index("opp_proj_dy")].item() == pytest.approx(-.25)
    assert mx[0, bc.FEATURE_NAMES.index("opp_proj_vx")].item() == pytest.approx(.4)
    assert mx[0, bc.FEATURE_NAMES.index("me_proj_dx")].item() == pytest.approx(.75)
    assert mx[0, bc.FEATURE_NAMES.index("me_proj_vx")].item() == pytest.approx(-.8)
    assert mp[:, names.index("RIGHT")].all() and my[:, names.index("C_LEFT")].all()
    g = bc.ledge_features(x, stage)
    assert g.shape == (2, 8) and g[0, 3] == 1 and g[0, 7] == 0
    torch.testing.assert_close(bc.ledge_features(mx, stage), g[:, [1, 0, 2, 3, 5, 4, 6, 7]])
    restored = bc.mirror_replay((mx, my, mp, stage))
    torch.testing.assert_close(restored[0], x)
    torch.testing.assert_close(restored[1], y)
    np.testing.assert_array_equal(restored[2], prev)
    with pytest.raises(ValueError, match="Mirroring"):
        bc.mirror_replay((x, y, prev, "towerofsalvation"))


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
    assert model.gru.input_size == bc.OBS_DIM + 32 + 18
    assert logits.shape == (1, 1, 18)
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


@pytest.mark.parametrize("bits", [bc.LEGACY_BITS, bc.LEGACY_19_BITS.tolist(), bc.BITS.tolist()])
def test_existing_mlp_checkpoint(tmp_path, bits):
    model = bc.make_model(len(bits))
    path = tmp_path / "legacy.pt"
    torch.save(dict(bits=bits, features=bc.FEATURE_NAMES, stage="battlefield",
                    weights=model.state_dict()), path)
    predict, _ = bc.load_policy(path)
    obs = np.zeros(bc.OBS_DIM, dtype=np.float32)
    assert predict(obs) == sum(bit for bit, score in zip(bits, model(bc.features(obs))) if score >= 0)


def test_shield2_merge_unclipped_rel_and_legacy_19bit_recurrent_compat(tmp_path):
    from types import SimpleNamespace
    from ssf2_rl.game.controls import JUMP, JUMP2, JUMP3, SHIELD, SHIELD2

    encoded = bc.encode_inputs(np.array([SHIELD2, JUMP2 | JUMP3]))
    shield_col = int(np.flatnonzero(bc.BITS == SHIELD)[0])
    jump_col = int(np.flatnonzero(bc.BITS == JUMP)[0])
    assert SHIELD2 not in set(bc.BITS.tolist())
    assert encoded.shape == (2, 18)
    assert encoded[0, shield_col] and encoded[1, jump_col]

    # Legacy 19-column v1-states-unclipped cache folds SHIELD2 -> SHIELD and unclips rel_dx/dist.
    cache_dir = tmp_path / "v1-states-unclipped"
    cache_dir.mkdir()
    cache_file = cache_dir / "legacy.npz"
    x = np.zeros((3, len(bc.STATE_FEATURES)), dtype=np.float32)
    x[:, bc.FEATURE_NAMES.index("me_x")] = 150.0 / 400.0
    x[:, bc.FEATURE_NAMES.index("opp_x")] = 650.0 / 400.0
    x[:, bc.FEATURE_NAMES.index("rel_dx")] = 1.0  # Previously clipped at 400px.
    x[:, bc.FEATURE_NAMES.index("rel_dist")] = 1.0
    y19 = np.zeros((3, len(bc.LEGACY_19_BITS)), dtype=np.float32)
    y19[1, -1] = 1.0  # SHIELD2 column in 19-bit layout.
    prev19 = np.zeros((3, len(bc.LEGACY_19_BITS)), dtype=bool)
    prev19[2, -1] = True
    np.savez(cache_file, x=x, y=y19, previous=prev19, stage="waitingroom")

    replay = SimpleNamespace(frame_count=4, match_settings=SimpleNamespace(stage="waitingroom"))
    lx, ly, lprev, stage = bc.load_capture(cache_file, replay, embed_states=True)
    assert stage == "waitingroom"
    assert ly.shape == (3, 18) and lprev.shape == (3, 18)
    assert ly[1, shield_col].item() == 1.0 and lprev[2, shield_col]
    assert lx[0, bc.FEATURE_NAMES.index("rel_dx")].item() == pytest.approx(1.25)
    assert lx[0, bc.FEATURE_NAMES.index("rel_dist")].item() == pytest.approx(1.25)

    # Also verify live unclip_positions recomputes rel_dx, rel_dy, rel_dist.
    obs = np.zeros(bc.OBS_DIM, dtype=np.float32)
    bc.unclip_positions(obs, {"chars": [{"id": 1, "x": 150.0, "y": 0.0},
                                        {"id": 2, "x": 650.0, "y": -500.0}]}, 1)
    assert obs[bc.FEATURE_NAMES.index("rel_dx")] == pytest.approx(1.25)
    assert obs[bc.FEATURE_NAMES.index("rel_dy")] == pytest.approx(-1.25)
    assert obs[bc.FEATURE_NAMES.index("rel_dist")] == pytest.approx(np.hypot(1.25, -1.25))

    # Legacy 16-gameplay-bit / 19-input-bit tx_like checkpoint still loads and steps.
    legacy_model = bc.GRUPolicy(
        True,
        autoregressive=True,
        fixed_settings=True,
        hidden_size=16,
        layers=2,
        geometry=True,
        tx_like=True,
        lstm_head=True,
        input_bits=bc.LEGACY_19_BITS,
    )
    legacy_cp = tmp_path / "legacy_tx.pt"
    torch.save(
        dict(
            architecture="tx_like",
            autoregressive=True,
            lstm_head=True,
            hidden_size=16,
            layers=2,
            geometry=True,
            settings_mask=0,
            features=bc.STATE_FEATURES,
            bits=bc.LEGACY_GAME_BITS.tolist(),
            stage="waitingroom",
            weights=legacy_model.state_dict(),
        ),
        legacy_cp,
    )
    act, loaded_stage = bc.load_policy(legacy_cp, temperature=1.0, seed=0)
    assert loaded_stage == "waitingroom"
    assert isinstance(act(np.zeros(len(bc.STATE_FEATURES), dtype=np.float32)), int)


def test_peach_and_multifighter_training_isolate_cache_keys(tmp_path, monkeypatch):
    from hashlib import sha256
    from types import SimpleNamespace

    shared = tmp_path / "peach_vs_marth.ssfrec"
    holdout = tmp_path / "peach_holdout.ssfrec"
    shared.write_bytes(b"shared_match")
    holdout.write_bytes(b"peach_holdout")
    digest = sha256(b"shared_match").hexdigest()

    peach = SimpleNamespace(exist=True, human=True, character="peach")
    marth = SimpleNamespace(exist=True, human=True, character="marth")
    ryu = SimpleNamespace(exist=True, human=True, character="ryu")

    def fake_replay(path):
        players = [peach, marth] if path == shared else [peach, ryu]
        return SimpleNamespace(
            version="1.4.0.1",
            player_settings=players,
            optimized=True,
            frame_count=5,
            controls_for_player=lambda slot: [0, 2, int(bc.GAME_BITS[0]), 3],
            match_settings=SimpleNamespace(stage="battlefield"),
        )

    monkeypatch.setattr(bc.SSFRec, "from_path", fake_replay)
    monkeypatch.setattr(bc, "SSF2Env", lambda **kwargs: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(bc, "stop_game", lambda: None)

    cache = tmp_path / "cache"
    ver_dir = f"v{bc.CACHE_VERSION}"
    # Pre-seed a single-Marth capture at {digest}.npz with marker value 99.0 to ensure Peach never collides with it.
    y = torch.zeros(4, len(bc.BITS))
    bc.save_capture(
        cache / ver_dir / f"{digest}.npz",
        (torch.full((4, bc.OBS_DIM), 99.0), y, y.bool().numpy(), "battlefield"),
    )

    captured_slots = []

    def fake_collect(env, path, *, slot, **kwargs):
        captured_slots.append((path.name, slot))
        val = float(slot + 1)
        return torch.full((4, bc.OBS_DIM), val), y.clone(), y.bool().numpy(), "battlefield"

    monkeypatch.setattr(bc, "collect", fake_collect)
    peach_cp = tmp_path / "peach.pt"
    bc.train(
        [shared],
        holdout,
        peach_cp,
        mixed_opponents=True,
        cache_dir=cache,
        gru_epochs=1,
        hidden_size=16,
        fighters=("peach",),
    )
    # Peach captured slot 0 into {digest}-p1.npz rather than reading Marth's {digest}.npz!
    assert (shared.name, 0) in captured_slots
    assert (cache / ver_dir / f"{digest}-p1.npz").is_file()
    saved = torch.load(peach_cp, weights_only=True)
    assert saved["fighters"] == ["peach"]
    act, _ = bc.load_policy(peach_cp)
    assert isinstance(act(np.zeros(bc.OBS_DIM, dtype=np.float32)), int)
    with pytest.raises(ValueError, match="not trained to play marth"):
        bc.load_policy(peach_cp, fighter="marth")

    # Joint multi-fighter training (--fighter peach --fighter marth --match-context) uses both cached perspectives.
    joint_cp = tmp_path / "joint.pt"
    bc.train(
        [shared],
        holdout,
        joint_cp,
        mixed_opponents=True,
        cache_dir=cache,
        cache_only=True,
        gru_epochs=1,
        hidden_size=16,
        match_context=True,
        fighters=("peach", "marth"),
    )
    joint_saved = torch.load(joint_cp, weights_only=True)
    assert joint_saved["fighters"] == ["marth", "peach"]
    for fighter_name in ("peach", "marth"):
        fn, _ = bc.load_policy(joint_cp, fighter=fighter_name)
        assert isinstance(fn(np.zeros(bc.OBS_DIM, dtype=np.float32)), int)


def test_v2_combat_and_nearest_projectile_features():
    frame = {
        "frame": 10,
        "paused": 0,
        "chars": [
            {
                "id": 1, "x": 100.0, "y": 200.0, "nxs": 0.0, "nys": 0.0,
                "facing": 1, "damage": 20.0, "stocks": 4, "ground": 1,
                "jumpCount": 1, "maxJump": 6, "shieldPower": 100.0, "shielding": 0,
                "hitstun": 0, "atkFrame": 1, "atkExec": 5.0, "atkIASA": 1,
                "hitLag": 8.0, "invincible": 0, "intangible": 1, "holdingItem": 1,
                "hanging": 0, "dead": 0, "controls": 0,
            },
            {
                "id": 2, "x": 300.0, "y": 200.0, "nxs": 0.0, "nys": 0.0,
                "facing": 0, "damage": 40.0, "stocks": 3, "ground": 0,
                "jumpCount": 2, "maxJump": 2, "shieldPower": 80.0, "shielding": 0,
                "hitstun": 1, "atkFrame": 0, "atkExec": 0.0, "atkIASA": 0,
                "hitLag": 0.0, "invincible": 1, "intangible": 0, "holdingItem": 0,
                "hanging": 0, "dead": 0, "controls": 0,
            },
        ],
        "projs": [
            {"owner": 2, "x": 500.0, "y": 200.0, "xs": -10.0, "ys": 0.0},
            {"owner": 2, "x": 180.0, "y": 160.0, "xs": -15.0, "ys": 5.0},
            {"owner": 1, "x": 260.0, "y": 200.0, "xs": 12.5, "ys": -2.5},
        ],
    }
    obs = bc.bc_observation(frame, 1)
    assert obs.shape == (bc.OBS_DIM,)
    idx = bc.FEATURE_NAMES.index
    assert obs[idx("me_intangible")] == 1.0 and obs[idx("me_invincible")] == -1.0
    assert obs[idx("me_hitlag")] == pytest.approx(8.0 / 20.0)
    assert obs[idx("me_iasa")] == 1.0
    assert obs[idx("me_jumps_left")] == pytest.approx(5.0 / 5.0)
    assert obs[idx("me_holding_item")] == 1.0
    assert obs[idx("opp_invincible")] == 1.0 and obs[idx("opp_jumps_left")] == 0.0
    # Picks the closer enemy projectile at (180, 160) relative to P1 at (100, 200).
    assert obs[idx("opp_proj_active")] == 1.0
    assert obs[idx("opp_proj_dx")] == pytest.approx(80.0 / 400.0)
    assert obs[idx("opp_proj_dy")] == pytest.approx(-40.0 / 400.0)
    assert obs[idx("opp_proj_vx")] == pytest.approx(-15.0 / 25.0)
    # Own projectile at (260, 200) is measured relative to opponent at (300, 200).
    assert obs[idx("me_proj_active")] == 1.0
    assert obs[idx("me_proj_dx")] == pytest.approx(-40.0 / 400.0)
    assert obs[idx("me_proj_vx")] == pytest.approx(12.5 / 25.0)


def test_hayven_v2_ssfrec_veri_and_control_canonicalization(tmp_path):
    import json
    import struct
    import zlib
    from ssf2_rl import Episode, SSFRec, load_hayven_veri, verify_hayven_episode
    from ssf2_rl.game.controls import ATTACK, AUTO_DASH, C_DOWN, C_LEFT, C_RIGHT, C_UP, DOWN, RIGHT, TAP_JUMP, UP

    header = {
        "version": "1.4.0.1",
        "formatVersion": 2,
        "buildNumber": 624,
        "protocolVersion": 85,
        "gameplayHz": 30,
        "gameMode": 17,
        "randSeed": 42,
        "frameCount": 4,
        "playerCount": 4,
        "name": "puma5432 (Peach) vs Rival (Kirby)",
        "timestamp": "Tue Dec 29 22:00:00 GMT-0500 2026",
        "matchSettings": {"stage": "draculascastle", "lives": 4, "hazards": False, "randSeed": 42},
        "itemSettings": {"frequency": 0, "items": {}},
        "playerSettings": [
            {"exist": True, "human": True, "character": "peach", "name": "puma5432", "lives": 4},
            {"exist": True, "human": True, "character": "kirby", "name": "Rival", "lives": 4},
        ],
    }
    header_bytes = json.dumps(header).encode("utf-8")
    # Row 0 is padding; rows 1..3 are ticks 1..3 (tick 4 clamps to row 3).
    p1_inpt = [
        0,
        bc.C_FIRM_BIT | TAP_JUMP,
        bc.C_FIRM_BIT | TAP_JUMP | RIGHT,
        bc.C_FIRM_BIT | TAP_JUMP | ATTACK,
    ]
    p2_inpt = [
        0,
        bc.TILT_STICK_BIT | AUTO_DASH | C_UP,          # grounded tilt-stick -> UP | ATTACK
        bc.TILT_STICK_BIT | AUTO_DASH | bc.S_ATTACK_BIT | DOWN,  # S_ATTACK + DOWN -> C_DOWN smash
        bc.TILT_STICK_BIT | AUTO_DASH | (1 << 25),     # C_ALT_RIGHT in hitstun -> C_RIGHT
    ]
    inpt = bytearray(struct.pack(">4sII", b"INPT", 4, 4))
    for f in range(4):
        inpt += struct.pack(">IIII", p1_inpt[f], p2_inpt[f], 0, 0)
    chkp = struct.pack(">4sI", b"CHKP", 0)
    veri = bytearray(struct.pack(">4sI", b"VERI", 3))
    for vf, (s1, s2) in enumerate(((0, 5), (1, 14), (10, 20)), start=2):
        vals = [2.0, -50.0, 0.0, 0.0, 0.0, 0.0, float(s1), 1.0, 4.0, 50.0, 0.0, 0.0, 0.0, 12.0, float(s2), 0.0, 4.0]
        veri += struct.pack(f">II{len(vals)}f", vf, len(vals), *vals)
    payload = zlib.compress(struct.pack(">H", len(header_bytes)) + header_bytes + bytes(inpt) + chkp + bytes(veri))
    rec_path = tmp_path / "hayven_match.ssfrec"
    rec_path.write_bytes(payload)

    decoded = SSFRec.from_path(rec_path)
    assert decoded.version == "hayven-1.6"
    assert decoded.frame_count == 3
    assert decoded.characters == ("peach", "kirby")
    assert bc.fighter_matches(decoded, rec_path, ("all",), player_names=("PUMA5432",)) == [(0, "peach", "kirby")]
    assert len(load_hayven_veri(rec_path)) == 3

    frames = [
        {
            "frame": 1,
            "chars": [
                {"id": 1, "x": -50.0, "y": 0.0, "state": 0, "stocks": 4, "ground": 1, "hitstun": 0, "facing": 1},
                {"id": 2, "x": 50.0, "y": 0.0, "state": 5, "stocks": 4, "ground": 1, "hitstun": 0, "facing": 0},
            ],
        },
        {
            "frame": 2,
            "chars": [
                {"id": 1, "x": -50.0, "y": 0.0, "state": 1, "stocks": 4, "ground": 1, "hitstun": 0, "facing": 1},
                {"id": 2, "x": 50.0, "y": 0.0, "state": 14, "stocks": 4, "ground": 1, "hitstun": 0, "facing": 0},
            ],
        },
        {
            "frame": 3,
            "chars": [
                {"id": 1, "x": -50.0, "y": 0.0, "state": 10, "stocks": 4, "ground": 1, "hitstun": 0, "facing": 1},
                {"id": 2, "x": 50.0, "y": 0.0, "state": 20, "stocks": 4, "ground": 0, "hitstun": 1, "facing": 0},
            ],
        },
    ]
    episode = Episode(frames, header["matchSettings"])
    verify_hayven_episode(episode, rec_path)

    p2_saved = bc.saved_controls(decoded, 1, rec_path)
    eng, vanilla = bc.canonicalize_hayven_controls(p2_saved, frames, 2)
    # Tick 1: grounded TILT_STICK + C_UP -> engine sees C_UP, vanilla label translates to UP | ATTACK.
    assert eng[0] == (AUTO_DASH | C_UP)
    assert vanilla[0] == (AUTO_DASH | UP | ATTACK)
    # Tick 2: S_ATTACK + DOWN -> C_DOWN smash in both engine and vanilla labels.
    assert eng[1] == (AUTO_DASH | DOWN | C_DOWN)
    assert vanilla[1] == (AUTO_DASH | DOWN | C_DOWN)
    # Tick 3: C_ALT_RIGHT during hitstun -> C_RIGHT.
    assert eng[2] == (AUTO_DASH | C_RIGHT)
    assert vanilla[2] == (AUTO_DASH | C_RIGHT)

    # Also verify draculascastle & rainbowroute ledges + mirroring work cleanly.
    for stage_id in ("draculascastle", "rainbowroute"):
        fake_pairs = (
            torch.zeros((5, len(bc.STATE_FEATURES)), dtype=torch.float32),
            torch.zeros((5, len(bc.BITS)), dtype=torch.float32),
            np.zeros((5, len(bc.BITS)), dtype=bool),
            stage_id,
        )
        assert bc.ledge_features(fake_pairs[0], stage_id).shape == (5, 8)
        mirrored = bc.mirror_replay(fake_pairs)
        assert mirrored[3] == stage_id


def test_init_from_and_lr_finetune_with_vocab_expansion(tmp_path):
    base_cp = tmp_path / "base.pt"
    ft_cp = tmp_path / "finetuned.pt"
    x = torch.zeros(24, bc.OBS_DIM)
    y = torch.zeros(24, len(bc.BITS))
    p1 = (x, y, y.bool().numpy(), "battlefield")
    p2 = (x, y, y.bool().numpy(), "draculascastle")
    bc.train_gru(
        [p1],
        p1,
        ["train1.ssfrec"],
        "hold1.ssfrec",
        base_cp,
        1,
        opponents=["kirby"],
        tx_like=True,
        hidden_size=32,
        layers=1,
        lr=0.0005,
        primary_fighter="peach",
        validation_match=("peach", "kirby"),
    )
    bc.train_gru(
        [p2],
        p2,
        ["train2.ssfrec"],
        "hold2.ssfrec",
        ft_cp,
        1,
        opponents=["tails"],
        tx_like=True,
        hidden_size=32,
        layers=1,
        init_from=base_cp,
        lr=0.0001,
        primary_fighter="peach",
        validation_match=("peach", "tails"),
    )
    ft_saved = torch.load(ft_cp, weights_only=True)
    assert ft_saved["match_vocab"]["stages"] == ["battlefield", "draculascastle"]
    assert ft_saved["match_vocab"]["opponents"] == ["kirby", "tails"]
    assert ft_saved["fighters"] == ["peach"]


def test_lazy_window_store_matches_eager_sequence_windows():
    from ssf2_rl.bc import LazyWindowStore

    g = torch.Generator().manual_seed(7)
    x1 = torch.randn((115, len(bc.STATE_FEATURES)), generator=g)
    x1[:, -2:] = torch.randint(0, 10, (115, 2), generator=g).float()
    y1 = (torch.rand((115, len(bc.BITS)), generator=g) > 0.7).float()
    prev1 = (torch.rand((115, len(bc.BITS)), generator=g) > 0.7).numpy()

    x2 = torch.randn((65, len(bc.STATE_FEATURES)), generator=g)
    x2[:, -2:] = torch.randint(0, 10, (65, 2), generator=g).float()
    y2 = (torch.rand((65, len(bc.BITS)), generator=g) > 0.7).float()
    prev2 = (torch.rand((65, len(bc.BITS)), generator=g) > 0.7).numpy()

    p1 = (x1.clone(), y1.clone(), prev1.copy(), "battlefield")
    p2 = (x2.clone(), y2.clone(), prev2.copy(), "towerofsalvation")
    contexts = [torch.tensor([1.0, 0.0]), torch.tensor([0.0, 1.0]), torch.tensor([1.0, 0.0])]

    eager_list = [p1, p2, bc.mirror_replay(p1)]
    eager_geo = [
        (torch.cat((x, bc.ledge_features(x, st)), dim=-1), y, pr, st)
        for x, y, pr, st in eager_list
    ]
    exp_x, exp_y, exp_valid = bc.sequence_windows(eager_geo, 80, contexts, gameplay_only=True)

    store = LazyWindowStore(
        [(x1.clone(), y1.clone(), prev1.copy(), "battlefield"), (x2.clone(), y2.clone(), prev2.copy(), "towerofsalvation")],
        length=80,
        mirror=True,
        geometry=True,
        contexts=contexts,
        gameplay_only=True,
    )
    assert store.xs[0].dtype == torch.float16
    assert len(store) == len(exp_x)
    assert store.total_pairs == int(exp_valid.sum())
    got_x, got_y, got_valid = store.fetch(torch.arange(len(store)))
    assert got_x.dtype == torch.float32
    assert torch.equal(got_valid, exp_valid)
    assert torch.equal(got_y, exp_y)
    torch.testing.assert_close(got_x, exp_x, rtol=1e-3, atol=1e-3)

    padded_x, padded_y, padded_valid = store.fetch(torch.tensor([0, 2]), pad_to=8)
    assert padded_x.shape == (8, 80, got_x.shape[-1])
    assert padded_y.shape == (8, 80, got_y.shape[-1])
    assert padded_valid.shape == (8, 80)
    assert torch.equal(padded_x[:2], got_x[[0, 2]])
    assert torch.equal(padded_valid[:2], got_valid[[0, 2]])
    assert not padded_valid[2:].any()


def test_mps_constant_batch_padding_and_inplace_dataset_pop(tmp_path):
    g = torch.Generator().manual_seed(11)

    def make_pair(n: int) -> tuple[torch.Tensor, torch.Tensor, np.ndarray, str]:
        x = torch.randn((n, len(bc.STATE_FEATURES)), generator=g)
        x[:, -2:] = torch.randint(0, 10, (n, 2), generator=g).float()
        y = (torch.rand((n, len(bc.BITS)), generator=g) > 0.7).float()
        prev = (torch.rand((n, len(bc.BITS)), generator=g) > 0.7).numpy()
        return x, y, prev, "battlefield"

    # Varying lengths (95, 170, 50) ensure recurrent_batches shrinks active lanes across steps.
    seqs = [make_pair(95), make_pair(170), make_pair(50)]
    holdout = make_pair(40)

    train_list_cpu = [(x.clone(), y.clone(), pr.copy(), st) for x, y, pr, st in seqs]
    torch.manual_seed(99)
    cpu_cp = tmp_path / "cpu.pt"
    bc.train_gru(
        train_list_cpu,
        holdout,
        ["a.ssfrec", "b.ssfrec", "c.ssfrec"],
        "h.ssfrec",
        cpu_cp,
        2,
        tx_like=True,
        lstm_head=True,
        autoregressive=True,
        stateful=True,
        geometry=True,
        hidden_size=32,
        layers=1,
        batch_size=8,
        device=torch.device("cpu"),
    )
    assert train_list_cpu == []

    if torch.backends.mps.is_available():
        train_list_mps = [(x.clone(), y.clone(), pr.copy(), st) for x, y, pr, st in seqs]
        torch.manual_seed(99)
        mps_cp = tmp_path / "mps.pt"
        bc.train_gru(
            train_list_mps,
            holdout,
            ["a.ssfrec", "b.ssfrec", "c.ssfrec"],
            "h.ssfrec",
            mps_cp,
            2,
            tx_like=True,
            lstm_head=True,
            autoregressive=True,
            stateful=True,
            geometry=True,
            hidden_size=32,
            layers=1,
            batch_size=8,
            device=torch.device("mps"),
        )
        assert train_list_mps == []
        cpu_saved = torch.load(cpu_cp, map_location="cpu", weights_only=True)
        mps_saved = torch.load(mps_cp, map_location="cpu", weights_only=True)
        assert mps_saved["holdout_bce"] == pytest.approx(cpu_saved["holdout_bce"], rel=1e-3, abs=1e-4)


def test_platform_features_version_context_and_motion_vocab_init_transfer(tmp_path):
    # 1) Platform geometry: Battlefield top platform [-62.5, 67.1] at y=-48.5 vs Final Destination (none).
    obs = torch.zeros((2, bc.OBS_DIM), dtype=torch.float32)
    obs[0, bc.FEATURE_NAMES.index("me_x")] = 0.0 / 400.0
    obs[0, bc.FEATURE_NAMES.index("me_y")] = -48.5 / 400.0
    obs[0, bc.FEATURE_NAMES.index("opp_x")] = -300.0 / 400.0
    obs[0, bc.FEATURE_NAMES.index("opp_y")] = 43.8 / 400.0

    fd_plat = bc.platform_features(obs, "finaldestination")
    assert fd_plat.shape == (2, bc.PLATFORM_DIM)
    assert torch.count_nonzero(fd_plat) == 0

    bf_plat = bc.platform_features(obs, "battlefield")
    assert bf_plat.shape == (2, bc.PLATFORM_DIM)
    # Row 0 me is centered on top platform: has_plat=1, dl>0, dr>0, dy==0, aligned==1.
    assert bf_plat[0, 0].item() == 1.0
    assert bf_plat[0, 1].item() == pytest.approx(62.5 / 400.0, abs=1e-5)
    assert bf_plat[0, 2].item() == pytest.approx(67.1 / 400.0, abs=1e-5)
    assert bf_plat[0, 3].item() == pytest.approx(0.0, abs=1e-5)
    assert bf_plat[0, 4].item() == 1.0
    # Row 0 opp at x=-300 is outside left platform [-189.2, -58.9]: dl<0, aligned==0.
    assert bf_plat[0, 5].item() == 1.0
    assert bf_plat[0, 6].item() < 0.0
    assert bf_plat[0, 9].item() == 0.0

    # Version-aware Dracula's Castle ledges & platforms.
    assert bc.stage_ledges("draculascastle", "hayven-1.6") == (-277.75, 277.8, 0.15)
    assert bc.stage_ledges("draculascastle", "1.4.0.1") == (-47.25, 528.95, 20.6)
    assert bc.stage_platforms("draculascastle", "1.3.1.2")[0][2] == pytest.approx(-62.1)

    # 2) Top-K capped motion_vocab & semantic motion_embedding transfer across --init-from.
    capped = bc.fit_motion_vocab({"fair": 50, "nair": 30, "taunt": 2, "": 100}, max_vocab=3)
    assert capped == {"": 1, "fair": 2, "nair": 3}
    assert bc.motion_ids(["", "fair", "taunt", "unseen"], capped, False) == [1, 2, 0, 0]

    def make_move_pair(stage: str, move_id: int) -> tuple[torch.Tensor, torch.Tensor, np.ndarray, str]:
        x = torch.zeros((20, len(bc.MOVE_FEATURES)), dtype=torch.float32)
        x[:, -6:-2] = float(move_id)
        y = torch.zeros((20, len(bc.BITS)), dtype=torch.float32)
        return x, y, np.zeros((20, len(bc.BITS)), dtype=bool), stage

    univ_cp = tmp_path / "universal.pt"
    univ_vocab = {"": 1, "fair": 2, "zair": 3}
    p_peach = make_move_pair("battlefield", 2)
    p_marth = make_move_pair("dreamland", 3)
    bc.train_gru(
        [p_peach, p_marth],
        make_move_pair("battlefield", 2),
        ["p1.ssfrec", "p2.ssfrec"],
        "hold.ssfrec",
        univ_cp,
        1,
        opponents=["fox", "falco"],
        fighters=["peach", "marth"],
        versions=["1.3.1.2", "hayven-1.6"],
        holdout_version="1.4.0.1",
        version_context=True,
        geometry=True,
        platforms=True,
        fixed_settings=True,
        tx_like=True,
        lstm_head=True,
        motion_vocab=univ_vocab,
        hidden_size=32,
        layers=1,
        validation_match=("peach", "fox"),
    )
    # Stamp a distinctive sentinel vector onto 'zair' (row 3 in universal_cp) with lr tiny on specialist fine-tune.
    univ_payload = torch.load(univ_cp, weights_only=True)
    assert univ_payload["platforms"] is True
    assert univ_payload["game_version"] == "1.4.0.1"
    assert univ_payload["match_vocab"]["versions"] == ["1.3.1.2", "hayven-1.6"]
    sentinel = torch.linspace(10.0, 25.0, bc.EMBED_DIM)
    univ_payload["weights"]["motion_embedding.weight"][3] = sentinel
    torch.save(univ_payload, univ_cp)

    # Specialist Samus checkpoint where 'zair' is ID 2 instead of ID 3 and adds version 1.4.0.1.
    spec_cp = tmp_path / "samus_spec.pt"
    spec_vocab = {"": 1, "zair": 2}
    # Use unused ID 1 ('') in training inputs so row 2 ('zair') receives zero gradient and stays exact!
    bc.train_gru(
        [make_move_pair("battlefield", 1)],
        make_move_pair("battlefield", 1),
        ["s1.ssfrec"],
        "shold.ssfrec",
        spec_cp,
        1,
        opponents=["sheik"],
        primary_fighter="samus",
        validation_match=("samus", "sheik"),
        versions=["1.4.0.1"],
        holdout_version="1.4.0.1",
        version_context=True,
        geometry=True,
        platforms=True,
        fixed_settings=True,
        tx_like=True,
        lstm_head=True,
        motion_vocab=spec_vocab,
        hidden_size=32,
        layers=1,
        init_from=univ_cp,
        lr=1e-8,
    )
    spec_saved = torch.load(spec_cp, weights_only=True)
    assert spec_saved["fighters"] == ["samus"]
    assert spec_saved["match_vocab"]["versions"] == ["1.3.1.2", "1.4.0.1", "hayven-1.6"]
    assert spec_saved["match_vocab"]["fighters"] == ["marth", "peach"]
    torch.testing.assert_close(spec_saved["weights"]["motion_embedding.weight"][2], sentinel, atol=1e-5, rtol=1e-5)

    bot = bc.load_bot(spec_cp, opponent="sheik", stage="battlefield", game_version="1.4.0.1", temperature=0.0)
    frame = {
        "frame": 1,
        "paused": 0,
        "chars": [
            {"id": 1, "x": 0.0, "y": -48.5, "nxs": 0.0, "nys": 0.0, "facing": 1, "damage": 0.0, "stocks": 4,
             "ground": 1, "jumpCount": 0, "shieldPower": 100.0, "shielding": 0, "hitstun": 0, "atkFrame": 0,
             "atkExec": 0.0, "hanging": 0, "dead": 0, "controls": 0, "state": 0,
             "animation": "stand", "move": "", "frameNum": 3},
            {"id": 2, "x": 80.0, "y": 43.8, "nxs": 0.0, "nys": 0.0, "facing": 0, "damage": 12.0, "stocks": 4,
             "ground": 1, "jumpCount": 0, "shieldPower": 100.0, "shielding": 0, "hitstun": 0, "atkFrame": 0,
             "atkExec": 0.0, "hanging": 0, "dead": 0, "controls": 0, "state": 5,
             "animation": "zair", "move": "zair", "frameNum": 7},
        ],
    }
    assert isinstance(bot.act(frame, 1), int)


def test_mmap_shards_and_manifest_cli_end_to_end(tmp_path):
    import json
    from pathlib import Path
    import zipfile

    rng = np.random.default_rng(123)
    raw_bool = rng.integers(0, 2, size=(97, len(bc.BITS)), dtype=np.int8).astype(bool)
    packed = bc.pack_bool_bits(raw_bool)
    assert packed.dtype == np.uint32 and packed.shape == (97,)
    assert np.array_equal(bc.unpack_bool_bits(packed, len(bc.BITS)), raw_bool)

    replays_dir = Path(__file__).resolve().parents[3] / "notebooks" / "data" / "toy"
    sample_files = sorted(replays_dir.glob("*.ssfrec"))[:2]
    if len(sample_files) < 2:
        pytest.skip("Expected at least two toy .ssfrec files")
    r_train, r_hold = sample_files[0], sample_files[1]
    rep_t = bc.SSFRec.from_path(r_train)
    rep_h = bc.SSFRec.from_path(r_hold)
    t_matches = bc.fighter_matches(rep_t, r_train, ("all",))
    h_matches = bc.fighter_matches(rep_h, r_hold, ("all",))
    t_slot, t_fighter, _ = t_matches[0]
    h_slot, h_fighter, _ = h_matches[0]

    cache = tmp_path / "cache"
    ver_sub = cache / f"v{bc.CACHE_VERSION}-states-unclipped"
    ver_sub.mkdir(parents=True)

    for path, rep, m_list in ((r_train, rep_t, t_matches), (r_hold, rep_h, h_matches)):
        n = rep.frame_count - 1
        x = torch.zeros((n, len(bc.STATE_FEATURES)), dtype=torch.float32)
        y = torch.zeros((n, len(bc.BITS)), dtype=torch.bool)
        prev = np.zeros((n, len(bc.BITS)), dtype=bool)
        digest = bc.sha256(path.read_bytes()).hexdigest()
        for slot, f_name, _ in m_list:
            bc.save_capture(ver_sub / f"{digest}-p{slot + 1}.npz", (x, y, prev, str(rep.match_settings.stage)))
            if f_name == "marth":
                bc.save_capture(ver_sub / f"{digest}.npz", (x, y, prev, str(rep.match_settings.stage)))

    # Export a --colab-zip --sharded archive, extract it, and train via --manifest with 1 positional arg!
    zip_out = tmp_path / "sharded-export.zip"
    bc.main([
        "train", str(r_train), str(r_hold), str(zip_out),
        "--fighter", f"{t_fighter},{h_fighter}",
        "--mixed-opponents", "--match-context", "--version-context",
        "--embed-states", "--geometry", "--platforms", "--fixed-settings",
        "--stateful", "--tx-like", "--lstm-head",
        "--hidden-size", "32", "--layers", "1",
        "--cache-dir", str(cache), "--cache-only",
        "--colab-zip", "--sharded",
    ])
    work = tmp_path / "extracted"
    with zipfile.ZipFile(zip_out) as zf:
        zf.extractall(work)
    manifest = json.loads((work / "training.json").read_text())
    assert manifest["shards"] == "shards"
    assert "--platforms" in manifest["flags"]
    assert "--version-context" in manifest["flags"]

    trained_cp = tmp_path / "from_manifest.pt"
    bc.main([
        "train", str(trained_cp),
        "--manifest", str(work / "training.json"),
        "--gru-epochs", "1",
        "--batch-size", "4",
        "--device", "cpu",
    ])
    saved = torch.load(trained_cp, weights_only=True)
    assert saved["platforms"] is True
    assert "versions" in saved["match_vocab"]


def test_model_registry_registration_selectors_and_bot_appearance(tmp_path):
    from pathlib import Path

    reg_file = tmp_path / "models" / "registry.json"

    def write_dummy_ckpt(name: str, seed_val: int, bce: float) -> Path:
        torch.manual_seed(seed_val)
        m = bc.GRUPolicy(
            True,
            fixed_settings=True,
            geometry=True,
            platforms=True,
            tx_like=True,
            hidden_size=16,
            layers=1,
            context_dim=3,
        )
        p = tmp_path / name
        torch.save(
            dict(
                architecture="tx_like",
                epochs=5,
                weights=m.state_dict(),
                holdout_bce=bce,
                hidden_size=16,
                layers=1,
                autoregressive=False,
                residual_head=False,
                lstm_head=False,
                match_vocab={"stages": ["battlefield"], "opponents": ["fox"], "versions": ["1.4.0.1"]},
                features=bc.STATE_FEATURES,
                bits=bc.GAME_BITS.tolist(),
                stage="battlefield",
                settings_mask=0,
                geometry=True,
                platforms=True,
                train_replays=["a.ssfrec", "b.ssfrec"],
                holdout_replay="h.ssfrec",
            ),
            p,
        )
        return p

    c1 = write_dummy_ckpt("raw1.pt", 1, 0.060)
    c2 = write_dummy_ckpt("raw2.pt", 2, 0.048)

    r1 = bc.register_model(c1, slug="v2-first", notes="first run", registry_path=reg_file)
    assert r1.id == "marth-bc001" and r1.tag == "BC001" and r1.costume == 0
    assert (tmp_path / "models" / "bc" / "marth-bc001-v2-first.pt").is_file()

    # Duplicate SHA-256 is rejected so accidental re-uploads cannot pollute versions!
    with pytest.raises(ValueError, match="identical SHA-256"):
        bc.register_model(c1, slug="dup", registry_path=reg_file)

    r2 = bc.register_model(c2, slug="v2-second", parent="marth-bc001", registry_path=reg_file)
    assert r2.id == "marth-bc002" and r2.tag == "BC002" and r2.costume == 1

    rows = bc.list_models("marth", print_table=False, registry_path=reg_file)
    assert [r.id for r in rows] == ["marth-bc001", "marth-bc002"]

    _, rec_latest = bc.resolve_checkpoint("marth:latest", registry_path=reg_file)
    _, rec_best = bc.resolve_checkpoint("marth:best", registry_path=reg_file)
    _, rec_tag = bc.resolve_checkpoint("BC001", registry_path=reg_file)
    assert rec_latest is not None and rec_latest.id == "marth-bc002"
    assert rec_best is not None and rec_best.id == "marth-bc002"
    assert rec_tag is not None and rec_tag.id == "marth-bc001"

    bot = bc.load_bot("marth-bc002", opponent="fox", stage="battlefield", registry_path=reg_file)
    assert bot.name == "marth-bc002"
    assert bot.tag == "BC002"
    assert bot.costume == 1
    assert "tag=BC002" in bot.describe() and "costume=1" in bot.describe()

    bot_override = bc.load_bot("marth-bc002", costume=4, tag="CUSTOM", registry_path=reg_file)
    assert bot_override.costume == 4 and bot_override.tag == "CUSTOM"

    # Unregistered file stems in models/bc/ AND resumable .latest.pt snapshots both resolve & load cleanly.
    latest_snap = tmp_path / "models" / "bc" / "marth-bc004-v2-move-embeddings.pt"
    torch.manual_seed(9)
    m_snap = bc.GRUPolicy(
        True,
        fixed_settings=True,
        geometry=True,
        platforms=True,
        tx_like=True,
        hidden_size=16,
        layers=1,
        context_dim=3,
    )
    torch.save(
        dict(
            signature=dict(
                architecture="tx_like",
                hidden_size=16,
                layers=1,
                fixed_settings=True,
                embed_states=True,
                geometry=True,
                platforms=True,
                vocab={"stages": ["battlefield"], "opponents": ["fox"], "versions": ["1.4.0.1"]},
                names=["a.ssfrec"],
                holdout="h.ssfrec",
                holdout_version="1.4.0.1",
                version_context=True,
            ),
            epoch=12,
            weights=m_snap.state_dict(),
            optimizer={},
            rng=torch.get_rng_state(),
            scaler=None,
            best_loss=0.055,
        ),
        latest_snap,
    )
    bot_from_stem = bc.load_bot(
        "marth-bc004-v2-move-embeddings",
        opponent="fox",
        stage="battlefield",
        registry_path=reg_file,
    )
    assert bot_from_stem.character == "marth"
    assert bot_from_stem.tag == "BC004"


def test_stream_packed_recurrent_batches_and_vectorized_transform_batch(tmp_path, monkeypatch):
    from ssf2_rl.bc import LazyWindowStore

    # 1) Stream-packed recurrent_batches: 8 sequences of varying window counts across 3 lanes.
    lengths = [1, 4, 2, 5, 1, 3, 2, 3]
    torch.manual_seed(7)
    batches = list(bc.recurrent_batches(lengths, batch_size=3))
    seen = [int(w) for b, _ in batches for w in b.tolist()]
    assert sorted(seen) == list(range(sum(lengths)))
    # Early batches stay 100% packed at width 3 while queue has sequences; -1 marks lane refills.
    assert [len(b) for b, _ in batches[:5]] == [3, 3, 3, 3, 3]
    assert any(lanes is not None and -1 in lanes for _, lanes in batches)

    # 2) Verify carry is zeroed on -1 refill lanes and preserved on continuing lanes in train_gru.
    g = torch.Generator().manual_seed(42)
    observed_carries: list[tuple[list[int] | None, torch.Tensor | None, torch.Tensor]] = []
    orig_forward = bc.GRUPolicy.forward

    def trace_forward(self, inputs, hidden=None):
        out, nxt = orig_forward(self, inputs, hidden)
        if self.training:
            observed_carries.append((None, None if hidden is None else hidden.detach().clone(), nxt.detach().clone()))
        return out, nxt

    monkeypatch.setattr(bc.GRUPolicy, "forward", trace_forward)

    def make_move_seq(n: int, stage: str) -> tuple[torch.Tensor, torch.Tensor, np.ndarray, str]:
        x = torch.randn((n, len(bc.MOVE_FEATURES)), generator=g)
        x[:, bc.OBS_DIM : bc.OBS_DIM + 2] = torch.randint(0, 15, (n, 2), generator=g).float()
        x[:, -6:-2] = torch.randint(1, 4, (n, 4), generator=g).float()
        x[:, -2:] = torch.rand((n, 2), generator=g)
        y = (torch.rand((n, len(bc.BITS)), generator=g) > 0.8).float()
        y[:, ~bc.GAMEPLAY_COLUMNS] = 0.0
        prev = np.zeros((n, len(bc.BITS)), dtype=bool)
        return x, y, prev, stage

    seqs = [
        make_move_seq(60, "battlefield"),
        make_move_seq(170, "finaldestination"),
        make_move_seq(90, "draculascastle"),
        make_move_seq(80, "draculascastle"),
    ]
    versions = ["1.4.0.1", "1.3.1.2", "1.4.0.1", "hayven-1.6"]

    # Verify vectorized LazyWindowStore matches row-by-row reference with moves + platforms + versioned ledges!
    store = LazyWindowStore(
        [(x.clone(), y.clone(), pr.copy(), st) for x, y, pr, st in seqs],
        length=80,
        mirror=True,
        geometry=True,
        platforms=True,
        versions=versions,
        gameplay_only=True,
    )
    bx, by, bvalid = store.fetch(torch.arange(len(store)))
    for row_idx in range(len(store)):
        base_idx, _, start, span, is_mir = store.table[row_idx]
        ox, oy, opr, ost = seqs[base_idx]
        ver = versions[base_idx]
        sub_x, sub_y, sub_pr = ox[start : start + span].to(torch.float16).to(torch.float32), oy[start : start + span], opr[start : start + span]
        sub_x[:, -6:-2] = ox[start : start + span, -6:-2]
        if is_mir:
            sub_x, sub_y, sub_pr, _ = bc.mirror_replay((sub_x, sub_y, sub_pr, ost), ver)
        ref = torch.cat(
            (
                sub_x,
                bc.ledge_features(sub_x, ost, ver),
                bc.platform_features(sub_x, ost, ver),
                torch.from_numpy(sub_pr).float(),
            ),
            dim=-1,
        )
        torch.testing.assert_close(bx[row_idx, :span], ref, rtol=1e-4, atol=1e-4)
        assert not bx[row_idx, span:].any()

    recorded_plan: list[tuple[torch.Tensor, list[int] | None]] = []
    orig_rb = bc.recurrent_batches

    def capture_rb(lengths_arg, batch_size_arg=32):
        items = list(orig_rb(lengths_arg, batch_size_arg))
        recorded_plan.extend(items)
        return iter(items)

    monkeypatch.setattr("ssf2_rl.bc.trainer.recurrent_batches", capture_rb)
    bc.train_gru(
        [(x.clone(), y.clone(), pr.copy(), st) for x, y, pr, st in seqs],
        make_move_seq(50, "battlefield"),
        ["a", "b", "c", "d"],
        "h",
        tmp_path / "packed.pt",
        1,
        opponents=["fox", "falco", "marth", "peach"],
        versions=versions,
        holdout_version="1.4.0.1",
        version_context=True,
        mirror=True,
        geometry=True,
        platforms=True,
        fixed_settings=True,
        stateful=True,
        tx_like=True,
        lstm_head=True,
        motion_vocab={"": 1, "fair": 2, "bair": 3},
        hidden_size=16,
        layers=1,
        batch_size=2,
        device=torch.device("cpu"),
    )
    assert len(observed_carries) == len(recorded_plan)
    for step_i in range(1, len(recorded_plan)):
        _, lanes = recorded_plan[step_i]
        assert lanes is not None
        prev_final = observed_carries[step_i - 1][2]
        cur_in_hidden = observed_carries[step_i][1]
        assert cur_in_hidden is not None
        for dst, src in enumerate(lanes):
            if src == -1:
                assert torch.count_nonzero(cur_in_hidden[:, dst]) == 0
            else:
                torch.testing.assert_close(cur_in_hidden[:, dst], prev_final[:, src])




