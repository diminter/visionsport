import io
import json
from unittest.mock import mock_open
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pytest

from agents.facebook_connection import check_connection, main
from config.facebook import FacebookConfig, FacebookConfigurationError
from publishers.facebook import FacebookClient

ENV = {
    "FACEBOOK_APP_ID": "111",
    "FACEBOOK_APP_SECRET": "fake-app-secret",
    "FACEBOOK_PAGE_ID": "222",
    "FACEBOOK_PAGE_TOKEN": "fake-page-token",
    "FACEBOOK_GRAPH_API_VERSION": "v28.1",
}
NOW = 1_800_000_000
TOKEN = {
    "is_valid": True,
    "type": "PAGE",
    "app_id": ENV["FACEBOOK_APP_ID"],
    "expires_at": NOW + 100,
    "data_access_expires_at": 0,
    "scopes": ["pages_read_engagement", "pages_manage_posts"],
}
PAGE = {"id": ENV["FACEBOOK_PAGE_ID"], "name": "Vision Sport"}


def run_check(*replies):
    config = FacebookConfig.from_env(ENV)
    calls = []
    remaining = iter(replies)

    def transport(request, timeout):
        calls.append((request, timeout))
        reply = next(remaining)
        if isinstance(reply, Exception):
            raise reply
        return io.BytesIO(json.dumps(reply).encode() if not isinstance(reply, bytes) else reply)

    result = check_connection(config, FacebookClient(config, transport=transport), now=NOW)
    return result, calls


def test_success_inspects_token_and_reads_page():
    result, calls = run_check({"data": TOKEN}, PAGE)
    assert result.passed
    assert (result.page_id, result.page_name) == (PAGE["id"], "Vision Sport")
    assert result.available_scopes == frozenset(TOKEN["scopes"])
    assert "Publishing capability: not tested" in result.summary()
    assert len(calls) == 2

    (inspect, inspect_timeout), (page, page_timeout) = calls
    assert inspect_timeout == page_timeout == 10.0
    assert inspect.get_method() == page.get_method() == "GET"
    for request in (inspect, page):
        parts = urlsplit(request.full_url)
        assert (parts.scheme, parts.netloc) == ("https", "graph.facebook.com")
    assert urlsplit(inspect.full_url).path == "/v28.1/debug_token"
    assert parse_qs(urlsplit(inspect.full_url).query) == {"input_token": [ENV["FACEBOOK_PAGE_TOKEN"]]}
    assert inspect.get_header("Authorization") == "Bearer 111|fake-app-secret"
    assert urlsplit(page.full_url).path == "/v28.1/me"
    assert parse_qs(urlsplit(page.full_url).query) == {"fields": ["id,name"]}
    assert page.get_header("Authorization") == "Bearer fake-page-token"


@pytest.mark.parametrize("key", list(ENV)[:4])
def test_missing_credentials(key):
    with pytest.raises(FacebookConfigurationError, match=key):
        FacebookConfig.from_env({**ENV, key: " "})


def test_version_defaults_and_rejects_path_injection():
    assert FacebookConfig.from_env({key: value for key, value in ENV.items() if key != "FACEBOOK_GRAPH_API_VERSION"}).api_version == "v27.0"
    with pytest.raises(FacebookConfigurationError, match="FACEBOOK_GRAPH_API_VERSION"):
        FacebookConfig.from_env({**ENV, "FACEBOOK_GRAPH_API_VERSION": "v27.0/../me"})


def test_wrong_page_id():
    result, _ = run_check({"data": TOKEN}, {**PAGE, "id": "333"})
    assert result.token_verified and not result.passed
    assert "different Page" in result.summary()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"is_valid": False}, "invalid"),
        ({"expires_at": NOW}, "expired"),
        ({"data_access_expires_at": NOW - 1}, "expired"),
        ({"type": "USER"}, "Page token"),
        ({"app_id": "333"}, "different app"),
        ({"expires_at": True}, "invalid token expiration"),
    ],
)
def test_token_validation_failure(change, message):
    result, calls = run_check({"data": {**TOKEN, **change}})
    assert not result.token_verified and not result.passed
    assert message in result.summary()
    assert len(calls) == 1


def test_zero_expiration_is_supported():
    result, _ = run_check({"data": {**TOKEN, "expires_at": 0}}, PAGE)
    assert result.passed


@pytest.mark.parametrize("response", [PAGE, HTTPError("https://example.invalid", 403, "", {}, None)])
def test_missing_permissions_are_reported_separately(response):
    result, _ = run_check({"data": {**TOKEN, "scopes": []}}, response)
    assert result.token_verified and not result.passed
    assert result.missing_permissions == ("pages_manage_posts", "pages_read_engagement")
    assert "Missing permissions:" in result.summary()
    assert result.page_verified == (response is PAGE)


@pytest.mark.parametrize(
    ("status", "code", "message"),
    [(401, None, "rejected a credential"), (403, None, "denied access"),
     (429, None, "rate limited"), (400, 190, "rejected a credential"),
     (400, 4, "rate limited")],
)
def test_http_errors(status, code, message):
    body = io.BytesIO(json.dumps({"error": {"code": code}}).encode())
    result, _ = run_check(HTTPError("https://example.invalid", status, "", {}, body))
    assert not result.passed
    assert message in result.summary()


@pytest.mark.parametrize("response", [TimeoutError(), URLError(TimeoutError())])
def test_timeout(response):
    result, _ = run_check(response)
    assert not result.passed
    assert "timed out" in result.summary()


@pytest.mark.parametrize("response", [b"not-json", [], {"data": {"is_valid": "true"}}, {"data": {**TOKEN, "scopes": "pages_manage_posts"}}])
def test_invalid_api_response(response):
    result, _ = run_check(response)
    assert not result.passed
    assert "Meta returned" in result.summary()


def test_cli_redacts_credentials_from_errors(monkeypatch, capsys, caplog):
    summary_file = mock_open()
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", "summary.md")
    monkeypatch.setattr("agents.facebook_connection.open", summary_file, raising=False)

    def transport(request, _timeout):
        header = request.get_header("Authorization")
        body = io.BytesIO(json.dumps({"error": {"message": header}}).encode())
        raise HTTPError(request.full_url, 401, header, {}, body)

    monkeypatch.setattr("agents.facebook_connection.FacebookClient", lambda config: FacebookClient(config, transport=transport))
    assert main() == 1

    output = capsys.readouterr()
    summary_file.assert_called_once_with("summary.md", "a", encoding="utf-8")
    summary_text = summary_file().write.call_args.args[0]
    assert output.out == summary_text
    assert "rejected a credential" in summary_text
    for secret in ("fake-page-token", "fake-app-secret", "Bearer", "input_token", "graph.facebook.com"):
        assert secret not in summary_text + output.err + caplog.text
    assert "fake-" not in repr(FacebookConfig.from_env(ENV))


def test_remote_page_name_and_scopes_are_never_rendered():
    result, _ = run_check(
        {"data": {**TOKEN, "scopes": [*TOKEN["scopes"], "fake-page-token"]}},
        {**PAGE, "name": "fake-app-secret"},
    )
    assert result.passed
    assert "fake-" not in result.summary()
    assert "fake-" not in repr(result)
