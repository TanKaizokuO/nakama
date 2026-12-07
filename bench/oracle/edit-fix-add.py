import calc


def test_add():
    assert calc.add(2, 3) == 5
    assert calc.add(-1, 1) == 0


def test_sub_unchanged():
    assert calc.sub(5, 3) == 2
