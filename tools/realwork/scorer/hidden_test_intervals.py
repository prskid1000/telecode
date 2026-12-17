"""Hidden tests for the `intervals.py` task (never shown to the model). Score = passed / total * 10."""
import importlib.util

import pytest


def _mod():
    import os
    path = os.environ.get("INTERVALS_PY", "intervals.py")
    spec = importlib.util.spec_from_file_location("intervals_under_test", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def S():
    return _mod().IntervalSet


def test_empty(S):
    s = S()
    assert list(s) == []
    assert s.total_length() == 0
    assert not s.contains(0)


def test_single(S):
    s = S(); s.add(1, 5)
    assert list(s) == [(1, 5)]
    assert s.contains(1) and s.contains(4.9) and not s.contains(5)


def test_merge_overlap(S):
    s = S(); s.add(1, 5); s.add(3, 8)
    assert list(s) == [(1, 8)]


def test_merge_touching(S):
    s = S(); s.add(1, 3); s.add(3, 6)
    assert list(s) == [(1, 6)]


def test_disjoint_sorted(S):
    s = S(); s.add(10, 12); s.add(1, 2); s.add(5, 6)
    assert list(s) == [(1, 2), (5, 6), (10, 12)]


def test_bridge_many(S):
    s = S()
    for a in range(0, 20, 4):
        s.add(a, a + 1)
    s.add(0, 17)
    assert list(s) == [(0, 17)]


def test_empty_add_ignored(S):
    s = S(); s.add(3, 3)
    assert list(s) == []


def test_reversed_add_raises(S):
    s = S()
    with pytest.raises(ValueError):
        s.add(5, 1)


def test_remove_middle(S):
    s = S(); s.add(0, 10); s.remove(3, 5)
    assert list(s) == [(0, 3), (5, 10)]


def test_remove_edges(S):
    s = S(); s.add(0, 10); s.remove(0, 2); s.remove(8, 10)
    assert list(s) == [(2, 8)]


def test_remove_across(S):
    s = S(); s.add(0, 3); s.add(5, 8); s.add(10, 12); s.remove(2, 11)
    assert list(s) == [(0, 2), (11, 12)]


def test_remove_all(S):
    s = S(); s.add(1, 4); s.remove(0, 9)
    assert list(s) == [] and s.total_length() == 0


def test_remove_nothing(S):
    s = S(); s.add(1, 4); s.remove(5, 9)
    assert list(s) == [(1, 4)]


def test_total_length(S):
    s = S(); s.add(0, 2); s.add(5, 9); s.add(1, 3)
    assert s.total_length() == 7


def test_floats(S):
    s = S(); s.add(0.5, 1.5); s.add(1.25, 2.0)
    assert list(s) == [(0.5, 2.0)]
    assert abs(s.total_length() - 1.5) < 1e-9


def test_contains_gaps(S):
    s = S(); s.add(0, 1); s.add(2, 3)
    assert s.contains(0) and not s.contains(1) and not s.contains(1.5) and s.contains(2)


def test_iter_is_fresh(S):
    s = S(); s.add(0, 1)
    a = list(s); s.add(5, 6)
    assert a == [(0, 1)] and list(s) == [(0, 1), (5, 6)]


def test_many_random_against_reference(S):
    import random
    rnd = random.Random(7)
    s = S(); cover = set()
    for _ in range(300):
        a = rnd.randrange(0, 200); b = a + rnd.randrange(0, 15)
        if rnd.random() < 0.7:
            s.add(a, b); cover |= set(range(a, b))
        else:
            s.remove(a, b); cover -= set(range(a, b))
    assert s.total_length() == len(cover)
    for x in range(0, 220):
        assert s.contains(x) == (x in cover), x
