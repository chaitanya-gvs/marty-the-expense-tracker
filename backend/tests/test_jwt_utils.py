"""HS256 session tokens: round trip, and compatibility with ones already issued."""
import time

import pytest

from src.utils import jwt_utils
from src.utils.settings import get_settings


SECRET = "test-secret-that-is-at-least-32-bytes-long"


@pytest.fixture(autouse=True)
def _jwt_settings(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", SECRET)
    monkeypatch.setenv("AUTH_USERNAME", "someone")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_round_trip():
    assert jwt_utils.verify_access_token(jwt_utils.create_access_token()) == "someone"


def test_token_issued_by_python_jose_still_verifies():
    # Made with python-jose 3.5.0: {"sub": "someone", "exp": 4102444800}
    token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJzb21lb25lIiwiZXhwIjo0MTAyNDQ0ODAwfQ.hccydMlIe5vUl3vd7w8d57-GNMqFiTvG2NQvVEbMAmQ"
    assert jwt_utils.verify_access_token(token) == "someone"


@pytest.mark.parametrize(
    "claims, key, algorithm",
    [
        ({"sub": "someone", "exp": int(time.time()) - 60}, SECRET, "HS256"),
        ({"sub": "someone"}, "another-secret-that-is-at-least-32-bytes", "HS256"),
        ({"sub": "someone"}, "", "none"),
    ],
    ids=["expired", "wrong-key", "unsigned"],
)
def test_rejects_bad_tokens(claims, key, algorithm):
    token = jwt_utils.jwt.encode(claims, key or None, algorithm=algorithm)
    assert jwt_utils.verify_access_token(token) is None


def test_rejects_garbage():
    assert jwt_utils.verify_access_token("not-a-token") is None
