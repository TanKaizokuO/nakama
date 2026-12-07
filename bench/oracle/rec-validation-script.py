import json


def test_data_consistent():
    data = json.load(open("data.json"))
    assert data["count"] == len(data["items"])
    assert data["items"][:2] == ["a", "b"]
