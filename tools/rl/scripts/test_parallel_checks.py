import pytest

pytest.importorskip("torch")
from parallel_checks import descriptor


def test_worker_descriptors_are_distinct_and_leave_original_untouched(tmp_path):
    source = tmp_path / "application.xml"
    original = b"<application><id>original</id><visible>true</visible></application>"
    source.write_bytes(original)
    for index in range(3):
        xml = descriptor(source, index, False)
        assert f"<id>com.mcleodgaming.ssf2{index + 2}</id>".encode() in xml
        assert b"<visible>false</visible>" in xml
    assert b"<visible>true</visible>" in descriptor(source, 0, True)
    assert source.read_bytes() == original
    with pytest.raises(ValueError):
        descriptor(source, 3, False)
