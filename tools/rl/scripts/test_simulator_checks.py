import pytest

from simulator_checks import compare_frames


def frame(tick):
    return dict(frame=tick, paused=0, ended=0,
                chars=[dict(id=i, x=1., controls=0, move=None) for i in (1, 2)])


def test_identity_and_first_difference():
    rows = [frame(1), frame(2), frame(3)]
    repeat = [frame(1), frame(2), frame(3)]
    repeat[1]["chars"].reverse()
    compare_frames(rows, repeat, 3)
    repeat[1]["chars"][0]["x"] += 1e-8
    repeat[2]["chars"][1]["controls"] = 1
    with pytest.raises(ValueError, match="tick 2: P2 x"):
        compare_frames(rows, repeat, 3)


def test_invalid_and_incomplete_frames():
    rows = [frame(1)]
    with pytest.raises(ValueError, match="truncated"):
        compare_frames(rows, rows, 2)
    with pytest.raises(ValueError, match="extra"):
        compare_frames(rows, rows + rows, 1)
    with pytest.raises(ValueError, match="invalid"):
        compare_frames(rows, [frame(2)], 1)
    other = frame(1)
    del other["chars"][0]["move"]
    with pytest.raises(ValueError, match="P1 move"):
        compare_frames(rows, [other], 1)
