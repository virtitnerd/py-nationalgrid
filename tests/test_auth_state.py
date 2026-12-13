"""Tests for export_auth_state / restore_auth_state and the business fallback."""

import json
import time
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest
import pytest_asyncio
from yarl import URL

from py_nationalgrid.auth import NationalGridAuth, NationalGridBusinessAuth
from py_nationalgrid.client import NationalGridClient
from py_nationalgrid.config import NationalGridConfig
from py_nationalgrid.exceptions import CannotConnectError
from py_nationalgrid.helpers import create_cookie_jar

HOUR = 3600


def _config() -> NationalGridConfig:
    return NationalGridConfig(username="user@example.com", password="s3cret-pw")


def _state(**overrides: Any) -> dict[str, Any]:
    now = time.time()
    state: dict[str, Any] = {
        "version": 1,
        "access_token": "tok",
        "expires_at": now + HOUR,
        "sub": "sub-1",
        "business": {"id_token": "btok", "expires_at": now + HOUR},
        "cookies": [
            {
                "name": "x-ms-cpim-sso",
                "value": "abc",
                "domain": "login.nationalgrid.com",
                "path": "/",
                "expires": now + HOUR,
            }
        ],
    }
    state.update(overrides)
    return state


@pytest_asyncio.fixture
async def session() -> Any:
    s = aiohttp.ClientSession(cookie_jar=create_cookie_jar())
    yield s
    await s.close()


def _cookie_values(sess: aiohttp.ClientSession, url: str) -> dict[str, str]:
    return {k: m.value for k, m in sess.cookie_jar.filter_cookies(url).items()}  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_round_trip(session: aiohttp.ClientSession) -> None:
    src = NationalGridClient(config=_config(), session=session)
    src._access_token = "tok"
    src._token_expires_at = time.time() + HOUR
    src._business_id_token = "btok"
    src._business_token_expires_at = time.time() + HOUR
    src._login_data["sub"] = "sub-1"
    session.cookie_jar.update_cookies({"sso": "v1"}, URL("https://login.nationalgrid.com/"))
    exported = src.export_auth_state()
    assert json.loads(json.dumps(exported)) == exported
    assert exported["version"] == 1
    assert exported["access_token"] == "tok"
    assert exported["sub"] == "sub-1"
    assert exported["business"]["id_token"] == "btok"
    assert [c["name"] for c in exported["cookies"]] == ["sso"]
    assert exported["cookies"][0]["domain"] == "login.nationalgrid.com"

    fresh = aiohttp.ClientSession(cookie_jar=create_cookie_jar())
    try:
        dst = NationalGridClient(config=_config(), session=fresh)
        assert await dst.restore_auth_state(exported) is True
        assert dst._access_token == "tok"
        assert dst._token_expires_at == exported["expires_at"]
        assert dst._business_id_token == "btok"
        assert dst._login_data["sub"] == "sub-1"
        assert _cookie_values(fresh, "https://login.nationalgrid.com/") == {"sso": "v1"}
    finally:
        await fresh.close()


@pytest.mark.asyncio
async def test_restore_sets_sub_and_cookies_with_attrs(session: aiohttp.ClientSession) -> None:
    client = NationalGridClient(config=_config(), session=session)
    assert await client.restore_auth_state(_state()) is True
    assert client._login_data["sub"] == "sub-1"
    got = _cookie_values(session, "https://login.nationalgrid.com/authorize")
    assert got == {"x-ms-cpim-sso": "abc"}
    assert _cookie_values(session, "https://example.org/") == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        None,
        "nope",
        {},
        {"version": 2, "access_token": "t", "expires_at": time.time() + HOUR},
        {"version": 1, "access_token": 5, "expires_at": time.time() + HOUR},
        {"version": 1, "access_token": "t", "expires_at": "soon"},
        {"version": 1, "access_token": "t", "expires_at": True},
        {"version": 1, "access_token": "t", "expires_at": time.time() - 10},
        {"version": 1, "access_token": "t", "expires_at": time.time() + 60},
    ],
)
async def test_restore_rejects_bad_state(bad: Any) -> None:
    client = NationalGridClient(config=_config())
    try:
        assert await client.restore_auth_state(bad) is False
        assert client._access_token is None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_restore_ignores_bad_optional_parts(session: aiohttp.ClientSession) -> None:
    client = NationalGridClient(config=_config(), session=session)
    state = _state(
        sub=5,
        business={"id_token": "b", "expires_at": time.time() + 10},
        cookies=[
            "junk",
            {"name": "a"},
            {"name": "a", "value": "v", "domain": "evil.com", "path": "/", "expires": None},
            {
                "name": "old",
                "value": "v",
                "domain": "login.nationalgrid.com",
                "path": "/",
                "expires": time.time() - 5,
            },
        ],
    )
    assert await client.restore_auth_state(state) is True
    assert "sub" not in client._login_data
    assert client._business_id_token is None
    assert _cookie_values(session, "https://login.nationalgrid.com/") == {}


@pytest.mark.asyncio
async def test_restored_token_skips_login(
    session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    login = AsyncMock(return_value=("new", "id", 3600))
    monkeypatch.setattr(NationalGridAuth, "async_login", login)
    client = NationalGridClient(config=_config(), session=session)
    await client.restore_auth_state(_state())
    assert await client._get_access_token(session) == "tok"
    login.assert_not_called()


@pytest.mark.asyncio
async def test_business_fallback_one_interactive_login(
    session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    consumer = AsyncMock(return_value=("fresh", "id", 3600))
    business = AsyncMock(
        side_effect=[CannotConnectError("Failed to obtain authorization code"), ("a", "bid", 3600)]
    )
    monkeypatch.setattr(NationalGridAuth, "async_login", consumer)
    monkeypatch.setattr(NationalGridBusinessAuth, "async_login", business)
    client = NationalGridClient(config=_config(), session=session)
    await client.restore_auth_state(_state(business=None))

    assert await client._get_business_id_token() == "bid"
    assert consumer.await_count == 1
    assert business.await_count == 2
    assert client._access_token == "fresh"
    assert client._consumer_restored is False


@pytest.mark.asyncio
async def test_business_fallback_second_failure_propagates(
    session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    consumer = AsyncMock(return_value=("fresh", "id", 3600))
    business = AsyncMock(side_effect=CannotConnectError("Failed to obtain authorization code"))
    monkeypatch.setattr(NationalGridAuth, "async_login", consumer)
    monkeypatch.setattr(NationalGridBusinessAuth, "async_login", business)
    client = NationalGridClient(config=_config(), session=session)
    await client.restore_auth_state(_state(business=None))

    with pytest.raises(CannotConnectError):
        await client._get_business_id_token()
    assert consumer.await_count == 1
    assert business.await_count == 2


@pytest.mark.asyncio
async def test_no_fallback_after_interactive_login(
    session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    consumer = AsyncMock(return_value=("fresh", "id", 3600))
    business = AsyncMock(side_effect=CannotConnectError("Failed to obtain authorization code"))
    monkeypatch.setattr(NationalGridAuth, "async_login", consumer)
    monkeypatch.setattr(NationalGridBusinessAuth, "async_login", business)
    client = NationalGridClient(config=_config(), session=session)

    with pytest.raises(CannotConnectError):
        await client._get_business_id_token()
    assert consumer.await_count == 1
    assert business.await_count == 1


@pytest.mark.asyncio
async def test_export_excludes_tokens_within_buffer(session: aiohttp.ClientSession) -> None:
    client = NationalGridClient(config=_config(), session=session)
    client._access_token = "tok"
    client._token_expires_at = time.time() + 100
    client._business_id_token = "btok"
    client._business_token_expires_at = time.time() + 100
    exported = client.export_auth_state()
    assert "access_token" not in exported
    assert "business" not in exported
    assert exported["cookies"] == []


@pytest.mark.asyncio
async def test_export_without_session_has_no_cookies() -> None:
    client = NationalGridClient(config=_config())
    client._access_token = "tok"
    client._token_expires_at = time.time() + HOUR
    exported = client.export_auth_state()
    assert exported["cookies"] == []
    assert exported["access_token"] == "tok"


@pytest.mark.asyncio
async def test_export_never_contains_credentials(session: aiohttp.ClientSession) -> None:
    client = NationalGridClient(config=_config(), session=session)
    client._access_token = "tok"
    client._token_expires_at = time.time() + HOUR
    dumped = json.dumps(client.export_auth_state())
    assert "s3cret-pw" not in dumped
    assert "user@example.com" not in dumped


def _morsel(name: str, domain: str, expires: str = "") -> Any:
    from http.cookies import Morsel

    morsel: Morsel[str] = Morsel()
    morsel.set(name, "v", "v")
    morsel["domain"] = domain
    morsel["path"] = "/"
    morsel["expires"] = expires
    return morsel


@pytest.mark.asyncio
async def test_export_skips_foreign_and_expired_cookies() -> None:
    from email.utils import formatdate
    from types import SimpleNamespace

    client = NationalGridClient(config=_config())
    future = formatdate(time.time() + HOUR, usegmt=True)
    past = formatdate(time.time() - HOUR, usegmt=True)
    client._session = SimpleNamespace(  # type: ignore[assignment]
        closed=False,
        cookie_jar=[
            _morsel("keep", "login.nationalgrid.com", future),
            _morsel("session", ".nationalgridus.com"),
            _morsel("foreign", "example.com", future),
            _morsel("stale", "login.nationalgrid.com", past),
            _morsel("garbled", "login.nationalgrid.com", "not a date"),
        ],
    )

    cookies = {c["name"]: c for c in client.export_auth_state()["cookies"]}

    assert set(cookies) == {"keep", "session", "garbled"}
    assert cookies["keep"]["expires"] == pytest.approx(time.time() + HOUR, abs=5)
    assert cookies["session"]["domain"] == "nationalgridus.com"
    assert cookies["session"]["expires"] is None
    assert cookies["garbled"]["expires"] is None


class _ExplodingState(dict):  # type: ignore[type-arg]
    def get(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("boom")


@pytest.mark.asyncio
async def test_restore_never_raises_on_unreadable_state() -> None:
    client = NationalGridClient(config=_config())

    assert await client.restore_auth_state(_ExplodingState()) is False
