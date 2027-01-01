"""Added for Sandrail: keys of items that were already taken, which the project's own tests don't try."""

from more_itertools import bucket


def test_a_used_up_bucket_is_still_listed():
    buckets = bucket(["a1", "b1", "a2", "c1"], key=lambda x: x[0])
    assert list(buckets["b"]) == ["b1"]
    assert list(buckets["a"]) == ["a1", "a2"]
    assert "z" not in buckets
    assert set(buckets) == {"a", "b", "c"}
    assert list(buckets["c"]) == ["c1"]
    assert set(buckets) == {"a", "b", "c"}


def test_asking_for_a_missing_key_loses_nothing():
    buckets = bucket(["a1", "b1", "a2"], key=lambda x: x[0])
    assert "z" not in buckets
    assert list(buckets["z"]) == []
    assert list(buckets["a"]) == ["a1", "a2"]
    assert list(buckets["b"]) == ["b1"]
