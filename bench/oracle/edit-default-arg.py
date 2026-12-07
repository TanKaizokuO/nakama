import client


def test_default():
    assert client.connect("h") == ("h", 5432)


def test_explicit():
    assert client.connect("h", 1) == ("h", 1)
