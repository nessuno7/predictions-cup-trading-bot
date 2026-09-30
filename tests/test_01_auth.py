"""Authentication and error handling."""
import pytest

from supermarket_client import SuperMarket, SuperMarketError


def test_account_is_readable(sm):
    account = sm.get_account()
    assert isinstance(account, dict) and account


def test_invalid_key_is_rejected():
    bad = SuperMarket(api_key="definitely-not-a-valid-key")
    with pytest.raises(SuperMarketError) as exc:
        bad.get_account()
    assert exc.value.status == 401
    assert exc.value.code == "INVALID_API_KEY"
    assert not exc.value.retryable


def test_not_found_error_shape(sm):
    with pytest.raises(SuperMarketError) as exc:
        sm.get_market("999999999")
    assert exc.value.status in (400, 404)
    assert exc.value.code in ("NOT_FOUND", "INVALID_ID")
    assert exc.value.message


def test_api_key_has_trade_scope_or_says_so(sm, ctx):
    """A read+trade key can list orders; a read-only key must fail with a clear code."""
    try:
        sm.list_orders(status="open", limit=1)
    except SuperMarketError as e:
        assert e.code == "INSUFFICIENT_SCOPES", e
