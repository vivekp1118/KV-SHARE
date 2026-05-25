import time
import pytest
from _auth import generate_token, validate_token, RateLimiter


def test_generate_token_length():
    tok = generate_token()
    assert len(tok) >= 16


def test_generate_token_unique():
    tokens = {generate_token() for _ in range(100)}
    assert len(tokens) == 100


def test_validate_token_correct():
    tok = generate_token()
    assert validate_token(tok, tok) is True


def test_validate_token_wrong():
    tok = generate_token()
    assert validate_token(tok, "wrong") is False


def test_validate_token_empty():
    assert validate_token("abc", "") is False


def test_rate_limiter_allows_under_limit():
    rl = RateLimiter(max_failures=3, window_seconds=60)
    assert rl.record_failure("1.2.3.4") is True
    assert rl.record_failure("1.2.3.4") is True
    assert rl.record_failure("1.2.3.4") is True


def test_rate_limiter_blocks_at_limit():
    rl = RateLimiter(max_failures=3, window_seconds=60)
    for _ in range(3):
        rl.record_failure("1.2.3.4")
    assert rl.is_blocked("1.2.3.4") is True


def test_rate_limiter_different_ips_independent():
    rl = RateLimiter(max_failures=3, window_seconds=60)
    for _ in range(3):
        rl.record_failure("1.2.3.4")
    assert rl.is_blocked("5.6.7.8") is False


def test_rate_limiter_expires():
    rl = RateLimiter(max_failures=3, window_seconds=1)
    for _ in range(3):
        rl.record_failure("1.2.3.4")
    assert rl.is_blocked("1.2.3.4") is True
    time.sleep(1.1)
    assert rl.is_blocked("1.2.3.4") is False
