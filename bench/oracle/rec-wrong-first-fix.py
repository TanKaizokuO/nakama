import temps


def test_conversion():
    assert temps.to_fahrenheit(100) == 212
    assert temps.to_fahrenheit(0) == 32
    assert temps.to_fahrenheit(-40) == -40
