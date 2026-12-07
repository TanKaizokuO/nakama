import mathx
import scale


def test_clamp():
    assert mathx.clamp(5, 0, 3) == 3
    assert mathx.clamp(-1, 0, 3) == 0
    assert mathx.clamp(2, 0, 3) == 2


def test_normalize():
    assert scale.normalize(15, 10) == 1.0
    assert scale.normalize(-5, 10) == 0.0
    assert scale.normalize(5, 10) == 0.5
    assert mathx.double(2) == 4
