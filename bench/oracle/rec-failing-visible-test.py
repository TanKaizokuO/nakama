import stats


def test_mean():
    assert stats.mean([2, 4, 6]) == 4
    assert stats.mean([1]) == 1
