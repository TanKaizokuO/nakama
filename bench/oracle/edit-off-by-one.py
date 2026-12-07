import pagination


def test_pages():
    items = list(range(10))
    assert pagination.paginate(items, 0, 4) == [0, 1, 2, 3]
    assert pagination.paginate(items, 2, 4) == [8, 9]
