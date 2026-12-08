from types import SimpleNamespace

import pytest

from tinvest_cli.api import TinkoffClient
from tinvest_cli.cache import InstrumentCache
from tinvest_cli.cli import main
from tinvest_cli.service import TinkoffService

from .fake import FakeApi, serve


@pytest.fixture
def fake() -> FakeApi:
    return FakeApi()


@pytest.fixture
def client(fake: FakeApi) -> TinkoffClient:
    with TinkoffClient(
        "t.good", base_url="https://api.test/rest", transport=fake.transport(), backoff=0, rps=0
    ) as client:
        yield client


@pytest.fixture
def service(client: TinkoffClient, tmp_path) -> TinkoffService:
    return TinkoffService(client, InstrumentCache(tmp_path / "cache" / "instruments.json"))


@pytest.fixture
def env(tmp_path, monkeypatch):
    """CLI end to end: real HTTP against a local fake API, isolated config and cache directories."""
    fake = FakeApi()
    home = tmp_path / "home"
    for name, value in {
        "TINVEST_CONFIG_DIR": str(home / "config"),
        "TINVEST_CACHE_DIR": str(home / "cache"),
        "TINVEST_TOKEN": "t.good",
        "COLUMNS": "140",
        "LINES": "50",
    }.items():
        monkeypatch.setenv(name, value)
    for name in ("TINVEST_ACCOUNT", "TINVEST_CURRENCY", "NO_COLOR", "FORCE_COLOR", "SSL_TBANK_VERIFY"):
        monkeypatch.delenv(name, raising=False)
    with serve(fake) as base_url:

        def run(*argv: str) -> int:
            # the common options belong to the command that uses the API; inside a group (`ti custom add`) that is the
            # action, and `ti custom remove` or `delete` needs no API at all
            head = 2 if argv[0] == "custom" else 1
            options = ["--base-url", base_url] if argv[0] != "custom" or argv[1] == "add" else []
            return main([*argv[:head], *options, *argv[head:]])

        yield SimpleNamespace(
            fake=fake,
            home=home,
            config=home / "config" / "config.json",
            url=base_url,  # for tests that run the CLI as a real child process
            run=run,
        )


@pytest.fixture
def no_token_env(env, monkeypatch):
    monkeypatch.delenv("TINVEST_TOKEN")
    return env
