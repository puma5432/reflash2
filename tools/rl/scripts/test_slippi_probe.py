from pathlib import Path

import pytest

onnx = pytest.importorskip("onnx")
torch = pytest.importorskip("torch")
from onnx.reference import ReferenceEvaluator

import slippi_probe as probe


def test_new_presses_exclude_holds_and_releases():
    prev = torch.tensor([[True, True, False, False], [False, False, True, True]])
    target = torch.tensor([[1., 0., 1., 0.], [0., 1., 0., 1.]])
    torch.testing.assert_close(probe.press_weights(prev, target, 5),
                               torch.tensor([[1., 1., 5., 1.], [1., 5., 1., 1.]]))
    scores = torch.tensor([[10., 9., 3., 4.], [1., 2., 8., 7.]])
    assert probe.ranked_hits(scores, prev, target, 2) == 1
    with pytest.raises(ValueError, match="budget"):
        probe.ranked_hits(scores, prev, target, 5)


def test_transferred_core_matches_onnx():
    path = Path(__file__).resolve().parents[3] / "models/marth_d18_ditto_v3.onnx"
    if not path.exists():
        pytest.skip("Requires the Marth d18 ditto v3 export")
    tx = probe.policy().tx
    assert tx is not None
    probe.transfer(tx, path)
    model = onnx.load(path)
    graph = model.graph
    # Isolate the three blocks between the Melee input and controller projections.
    nodes = list(graph.node[347:449])
    used = {key for node in nodes for key in node.input}
    nodes = [n for n in graph.node if n.op_type == "Cast" and n.output[0] in used] + nodes
    used = {key for node in nodes for key in node.input}
    rng = torch.Generator().manual_seed(7)
    x = torch.randn(2, 512, generator=rng)
    states = torch.randn(6, 2, 512, generator=rng)
    feeds = {"out_0": x.numpy()}
    for i in range(3):
        feeds[f"where_out_{2*i}"] = states[2*i+1].numpy()
        feeds[f"where_out_{2*i+1}"] = states[2*i].numpy()
    outputs = ["add_out_23", "mul_out_10", "add_out_4", "mul_out_14",
               "add_out_12", "mul_out_18", "add_out_20"]

    def info(name):
        return onnx.helper.make_tensor_value_info(name, onnx.TensorProto.FLOAT, [2, 512])

    core = onnx.helper.make_graph(nodes, "core", list(map(info, feeds)), list(map(info, outputs)),
                                  [t for t in graph.initializer if t.name in used])
    reference = onnx.helper.make_model(core, opset_imports=list(model.opset_import))
    expected = ReferenceEvaluator(reference).run(None, feeds)
    actual = []
    x = x[:, None]
    for i, block in enumerate(tx.blocks):
        x, state = block(x, states[2*i:2*i+2])
        actual.extend(state.unbind())
    for value, target in zip([x[:, 0], *actual], expected, strict=True):
        torch.testing.assert_close(value, torch.from_numpy(target), atol=1e-4, rtol=1e-4)


def test_captures_supports_single_human_marth_mirror_and_rejects_non_mirror(tmp_path):
    import json
    import struct
    import zlib
    from zipfile import ZipFile
    from ssf2_rl import bc

    archive = tmp_path / "probe.zip"

    def encode_ssfrec(opp_char: str) -> bytes:
        payload = json.dumps(
            dict(
                version="1.4.0.1",
                compatibleVersions=[],
                optimized=True,
                frameCount=4,
                gameMode=1,
                matchSettings=dict(stage="waitingroom"),
                itemSettings=dict(items={}, frequency=0),
                playerSettings=[
                    dict(character="marth", human=True, exist=True),
                    dict(character=opp_char, human=False, exist=True),
                ],
                controlsData=[[0, 4], [0, 4]],
            )
        ).encode("utf-8")
        return zlib.compress(struct.pack(">H", len(payload)) + payload)

    mirror_bytes = encode_ssfrec("marth")
    other_bytes = encode_ssfrec("lloyd")
    from hashlib import sha256

    d_mirror = sha256(mirror_bytes).hexdigest()
    x = torch.zeros(3, len(bc.STATE_FEATURES))
    y = torch.zeros(3, len(bc.BITS))
    npz_path = tmp_path / "cap.npz"
    bc.save_capture(npz_path, (x, y, y.bool().numpy(), "waitingroom"))
    with ZipFile(archive, "w") as z:
        z.writestr("replays/0/mirror.ssfrec", mirror_bytes)
        z.writestr(f"cache/v1-states-unclipped/{d_mirror}.npz", npz_path.read_bytes())
        z.writestr("replays/1/lloyd.ssfrec", other_bytes)

    (loaded,) = probe.captures(archive, [0])
    assert loaded[0].shape == (3, len(bc.STATE_FEATURES) + 8)
    with pytest.raises(ValueError, match="not a Marth mirror"):
        probe.captures(archive, [1])
