import hashlib
import ssl
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from tinvest_cli import api
from tinvest_cli.api import (
    INTERVALS,
    PROD_URL,
    ROOT_CA_SHA256,
    TinkoffClient,
    auto_interval,
    build_ssl_context,
    bundled_root_ca,
    interval_label,
)
from tinvest_cli.errors import ApiError

START = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _digests(context: ssl.SSLContext) -> set[str]:
    return {hashlib.sha256(der).hexdigest() for der in context.get_ca_certs(binary_form=True)}


def test_request_shape(client, fake):
    assert client.get_accounts() == fake.accounts
    assert fake.calls == [("GetAccounts", {}, "Bearer t.good")]


def test_requests_go_to_the_official_contract_url_with_bearer_token():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(url=str(request.url), auth=request.headers["authorization"], accept=request.headers["accept"])
        return httpx.Response(200, json={"accounts": []})

    with TinkoffClient("t.abc", transport=httpx.MockTransport(handler)) as client:
        client.get_accounts()
    assert seen["url"] == PROD_URL + "/tinkoff.public.invest.api.contract.v1.UsersService/GetAccounts"
    assert seen["auth"] == "Bearer t.abc"
    assert seen["accept"] == "application/json"


def test_unauthorized_maps_to_a_hint(client, fake):
    fake.token = "t.other"
    with pytest.raises(ApiError) as info:
        client.get_accounts()
    error = info.value
    assert (error.status, error.code, error.method) == (401, "40003", "GetAccounts")
    assert "токен не найден или не активен" in error.message
    assert error.hint and "ti login" in error.hint


def test_retries_transient_server_errors(client, fake):
    fake.failures = [(503, {"code": 14, "message": "unavailable"}), (500, {"code": 13, "message": "internal"})]
    assert client.get_accounts() == fake.accounts
    assert len(fake.calls) == 3


def test_gives_up_after_retries(client, fake):
    fake.failures = [(503, {"code": 14, "message": "unavailable"})] * 3
    with pytest.raises(ApiError) as info:
        client.get_accounts()
    assert info.value.status == 503
    assert len(fake.calls) == 3


def test_client_errors_are_not_retried(client, fake):
    assert client.get_instrument("BBG00ZZZZZZ9", "INSTRUMENT_ID_TYPE_FIGI") is None  # 50002
    with pytest.raises(ApiError) as info:
        client.get_portfolio("9", "RUB")
    assert info.value.code == "50004" and "счёт не найден" in info.value.message
    assert len(fake.calls) == 2


def test_unknown_url_reports_http_status_and_hints_at_base_url(client, fake):
    with pytest.raises(ApiError) as info:
        client.call("UsersService", "GetNope")
    assert info.value.status == 404  # the gateway answers an unknown URL with an empty body
    assert info.value.hint and "--base-url" in info.value.hint
    fake.failures = [(415, {})]
    with pytest.raises(ApiError) as info:
        client.get_accounts()
    assert info.value.status == 415 and "--base-url" in info.value.hint


def test_certificate_failure_is_retried_then_explained():
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ConnectError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
            "self signed certificate in certificate chain (_ssl.c:1032)"
        )

    with (
        TinkoffClient("t.good", transport=httpx.MockTransport(handler), backoff=0) as client,
        pytest.raises(ApiError) as info,
    ):
        client.get_accounts()
    assert len(attempts) == 3
    assert "сертификат" in info.value.message.lower() and "НУЦ" in info.value.hint


def test_timeout_and_generic_connect_errors():
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow")

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    for handler, expected in ((slow, "истекло время ожидания"), (refused, "Не удалось подключиться к api.test")):
        with (
            TinkoffClient("t.good", base_url="https://api.test/rest", transport=httpx.MockTransport(handler)) as client,
            pytest.raises(ApiError, match=expected),
        ):
            client.get_accounts()


def test_candles_are_split_into_allowed_ranges(client, fake):
    end = START + timedelta(days=3)
    candles = client.get_candles("BBG004730N88", START, end, "1m")
    requests = [body for method, body, _ in fake.calls if method == "GetCandles"]
    assert len(requests) == 4  # a minute range is capped at a day per request
    assert all(body["interval"] == "CANDLE_INTERVAL_1_MIN" for body in requests)
    assert all(body["instrumentId"] == "BBG004730N88" for body in requests)
    assert requests[0]["from"] == "2026-12-01T00:00:00Z" and requests[-1]["to"] == "2026-12-04T00:00:00Z"
    times = [candle["time"] for candle in candles]
    assert times == sorted(set(times))  # sorted, and the window overlap did not duplicate anything
    assert len(candles) > 0


def test_long_range_is_fetched_in_one_request_for_daily_candles(client, fake):
    client.get_candles("BBG004730N88", START - timedelta(days=400), START, "1d")
    assert len([1 for method, _, _ in fake.calls if method == "GetCandles"]) == 1


def test_last_prices_are_batched(client, fake):
    # 120 identifiers do not match any quoted instrument, but must still go out in batches of 50
    assert client.get_last_prices([f"BBG{i:09d}" for i in range(120)]) == []
    requests = [body for method, body, _ in fake.calls if method == "GetLastPrices"]
    assert [len(body["instrumentId"]) for body in requests] == [50, 50, 20]


def test_bundled_root_is_pinned():
    pem = bundled_root_ca()
    assert pem.startswith("-----BEGIN CERTIFICATE-----") and pem.count("BEGIN CERTIFICATE") == 1
    assert hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest() == ROOT_CA_SHA256


def test_tampered_bundle_is_rejected(monkeypatch):
    monkeypatch.setattr(api, "ROOT_CA_SHA256", "00" * 32)
    with pytest.raises(ApiError, match="повреждён"):
        bundled_root_ca()


def test_ssl_context_verifies_and_trusts_russian_root_next_to_public_cas():
    context = build_ssl_context()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert len(_digests(context)) > 100  # the regular public roots are still there
    assert ROOT_CA_SHA256 in _digests(context)


def test_bundled_root_can_be_switched_off():
    assert ROOT_CA_SHA256 not in _digests(build_ssl_context(use_bundled_ca=False))


def test_ca_file_is_loaded(tmp_path):
    bundle = tmp_path / "corp.pem"
    bundle.write_text(bundled_root_ca(), encoding="ascii")
    assert ROOT_CA_SHA256 in _digests(build_ssl_context(str(bundle), use_bundled_ca=False))
    broken = tmp_path / "broken.pem"
    broken.write_text("not a certificate", encoding="ascii")
    with pytest.raises(ApiError):
        build_ssl_context(str(broken), use_bundled_ca=False)


def test_auto_interval():
    assert auto_interval(timedelta(hours=5)) == "5m"
    assert auto_interval(timedelta(days=1)) == "5m"
    assert auto_interval(timedelta(days=7)) == "15m"
    assert auto_interval(timedelta(days=30)) == "1h"
    assert auto_interval(timedelta(days=365)) == "1d"
    assert auto_interval(timedelta(days=365 * 8)) == "1w"
    assert auto_interval(timedelta(days=365 * 20)) == "1mo"


@pytest.mark.parametrize("key", sorted(INTERVALS))
def test_every_interval_has_api_name_and_sane_limits(key):
    spec = INTERVALS[key]
    assert spec.api.startswith("CANDLE_INTERVAL_")
    assert timedelta(0) < spec.delta < spec.max_range
    assert interval_label(key)


def test_request_body_skips_absent_fields(client, fake):
    client.find_instruments("SBER")
    assert fake.calls[-1][:2] == ("FindInstrument", {"query": "SBER"})
