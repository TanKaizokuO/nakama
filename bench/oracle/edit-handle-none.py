import strings


def test_none():
    assert strings.normalize(None) == ""


def test_existing():
    assert strings.normalize("  AbC ") == "abc"
