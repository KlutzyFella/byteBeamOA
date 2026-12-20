import pytest

from dispatcher.core import backoff, classify, sign

# Computed with receiver/app/verify.py::sign.
VECTOR = "sha256=dd7d7f181ab16b6a866c5520809a700fff1815d99307b7bc29943b341c14ce26"


def test_sign_matches_receiver_vector():
    body = b'{"event":"alert.opened","alert":{"alert_id":7}}'
    assert sign("s3cret", "1766052000", body) == VECTOR


def test_backoff_grows_and_caps():
    top = lambda lo, hi: hi
    assert [backoff(n, 1, 30, top) for n in range(7)] == [1, 2, 4, 8, 16, 30, 30]


def test_backoff_jitter_bounds():
    assert backoff(2, 1, 30, lambda lo, hi: lo) == 2.0
    assert backoff(2, 1, 30, lambda lo, hi: hi) == 4.0
    for n in range(10):
        assert 0.5 * min(2**n, 30) <= backoff(n, 1, 30) <= min(2**n, 30)


@pytest.mark.parametrize("status,expected", [
    (200, "delivered"), (204, "delivered"), (299, "delivered"),
    (408, "retry"), (429, "retry"), (500, "retry"), (503, "retry"),
    (400, "permanent"), (401, "permanent"), (404, "permanent"), (302, "permanent"),
])
def test_classify(status, expected):
    assert classify(status) == expected
