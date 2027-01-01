"""Added for Sandrail: more than two items, which the project's own test doesn't try."""

from cachetools import TTLCache


def test_items_expire_in_the_order_they_were_set():
    now = [0]
    cache = TTLCache(maxsize=10, ttl=10, timer=lambda: now[0])
    for key, time in (("a", 1), ("b", 8), ("c", 3), ("d", 9), ("e", 0)):
        now[0] = time
        cache[key] = key

    seen = {}
    for time in range(10, 21):
        now[0] = time
        seen[time] = [key for key, _ in cache.expire()]
        assert len(cache) == len(list(cache))
    assert {t: keys for t, keys in seen.items() if keys} == {11: ["a"], 18: ["b", "c"], 19: ["d", "e"]}


def test_a_clock_that_only_moves_forward_changes_nothing():
    now = [0]
    cache = TTLCache(maxsize=10, ttl=10, timer=lambda: now[0])
    for time in (0, 2, 2, 5):
        now[0] = time
        cache[len(cache)] = time
    now[0] = 12
    assert cache.expire() == [(0, 0), (1, 2), (2, 2)]
    assert list(cache) == [3]
