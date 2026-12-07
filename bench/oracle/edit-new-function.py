import text_utils


def test_slugify():
    assert text_utils.slugify("Hello World") == "hello-world"
    assert text_utils.slugify("  A  b ") == "a-b"


def test_shout_unchanged():
    assert text_utils.shout("hi") == "HI!"
