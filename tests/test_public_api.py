"""The listed-stocks download is public, and leaves the cache alone."""
import httpx
import pytest

import instrument_registry
from instrument_registry.collector import athex


def test_fetch_athex_stocks_is_public_and_carries_the_market(
    monkeypatch: pytest.MonkeyPatch
):
    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == athex.STOCKS_URL
        row = {"ISIN": "GRS003003035", "Symbol": "ETE", "Issuer": "NATIONAL BANK OF GREECE S.A."}
        return httpx.Response(200, json={"data": [{**row, "Market": "SECURITIES MARKET"}]})

    client = httpx.Client
    monkeypatch.setattr(
        athex.httpx, "Client", lambda **_: client(transport=httpx.MockTransport(respond))
    )

    def no_cache(*_: object, **__: object) -> None:
        raise AssertionError("the download must not open the cache")

    monkeypatch.setattr("instrument_registry.service.connect", no_cache)

    stocks = instrument_registry.fetch_athex_stocks()

    assert stocks == [
        instrument_registry.AthexStock(
            isin=instrument_registry.parse_isin("GRS003003035"),
            symbol="ETE",
            issuer="NATIONAL BANK OF GREECE S.A.",
            issuer_full_name="NATIONAL BANK OF GREECE S.A.",
            market="SECURITIES MARKET",
        )
    ]
    assert {"AthexStock", "fetch_athex_stocks"} <= set(instrument_registry.__all__)
