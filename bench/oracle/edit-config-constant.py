import config


def test_values():
    assert config.MAX_RETRIES == 5
    assert config.TIMEOUT == 30
