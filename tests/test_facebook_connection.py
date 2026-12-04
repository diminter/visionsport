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



class FakeSocket:
    """Feed wire-format responses through http.client and urllib without a network."""

    def __init__(self, response):
        self.response = response

    def sendall(self, data):
        pass

    def makefile(self, mode):
        return io.BytesIO(self.response)

    def close(self):
        pass


def run_urllib_check(monkeypatch, *responses):
    from http.client import HTTPSConnection
    from urllib.request import HTTPSHandler, build_opener

    replies = iter(responses)
    calls = []

    class Connection(HTTPSConnection):
        def connect(self):
            self.sock = FakeSocket(next(replies))

    class Handler(HTTPSHandler):
        def https_open(self, request):
            calls.append((request, request.timeout))
            return self.do_open(Connection, request)

    monkeypatch.setattr("publishers.facebook.build_opener", lambda *handlers: build_opener(*handlers, Handler()))
    config = FacebookConfig.from_env(ENV)
    return check_connection(config, FacebookClient(config), now=NOW), calls


def wire_response(status, body=b"", headers=()):
    lines = [f"HTTP/1.1 {status} Test", f"Content-Length: {len(body)}", *headers]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def test_default_urllib_transport_sends_bodyless_get_with_timeout(monkeypatch):
    result, calls = run_urllib_check(
        monkeypatch,
        wire_response(200, json.dumps({"data": TOKEN}).encode()),
        wire_response(200, json.dumps(PAGE).encode()),
    )
    assert result.passed
    assert result.stage == "CONNECTION_COMPLETE"
    assert len(calls) == 2
    for request, timeout in calls:
        assert request.get_method() == "GET"
        assert request.data is None
        assert timeout == 10.0


def test_real_urllib_http_error_preserves_validated_metadata(monkeypatch):
    body = json.dumps({"error": {"code": 190, "error_subcode": 463, "message": ENV["FACEBOOK_PAGE_TOKEN"]}}).encode()
    result, _ = run_urllib_check(monkeypatch, wire_response(400, body))
    summary = result.summary()
    assert "Last attempted stage: TOKEN_INSPECTION" in summary
    assert "Error classification: authentication" in summary
    assert "Exception type: HTTPError" in summary
    assert "HTTP status: 400" in summary
    assert "Meta API error code: 190" in summary
    assert "Meta API error subcode: 463" in summary
    assert ENV["FACEBOOK_PAGE_TOKEN"] not in summary


@pytest.mark.parametrize(
    ("response", "classification", "status"),
    [
        (wire_response(200), "empty_response", 200),
        (wire_response(403), "access_denied", 403),
        (wire_response(400, b"not-json"), "api_error", 400),
        (wire_response(400, b'{"error":{"code":190.0,"error_subcode":true}}'), "api_error", 400),
        (wire_response(400, b'{"error":{"code":"secret","error_subcode":2147483648}}'), "api_error", 400),
    ],
)
def test_empty_and_malformed_urllib_responses(monkeypatch, response, classification, status):
    result, _ = run_urllib_check(monkeypatch, response)
    assert not result.passed
    assert result.diagnostic.classification == classification
    assert result.diagnostic.status == status
    assert result.diagnostic.meta_code is None
    assert result.diagnostic.meta_subcode is None


@pytest.mark.parametrize("location", ["https://example.invalid/fake-page-token", "https://[fake-page-token"])
def test_urllib_blocks_redirect_without_following_location(monkeypatch, location):
    result, calls = run_urllib_check(
        monkeypatch, wire_response(302, headers=(f"Location: {location}",)),
    )
    assert len(calls) == 1
    assert result.diagnostic.classification == "redirect"
    assert result.diagnostic.status == 302
    assert "example.invalid" not in result.summary()
    assert "fake-page-token" not in result.summary()


@pytest.mark.parametrize(("status", "classification"), [(200, "response_read_error"), (429, "rate_limited")])
def test_truncated_chunked_body_preserves_status(monkeypatch, status, classification):
    response = f"HTTP/1.1 {status} Test\r\nTransfer-Encoding: chunked\r\n\r\n5\r\na".encode()
    result, _ = run_urllib_check(monkeypatch, response)
    assert result.diagnostic.status == status
    assert result.diagnostic.classification == classification
    assert result.diagnostic.exception_type == "IncompleteRead"


def test_secondary_error_closing_http_error_keeps_original_status():
    class Body(io.BytesIO):
        def close(self):
            super().close()
            raise RuntimeError("fake-app-secret")

    response = HTTPError("https://example.invalid", 403, "", {}, Body(b'{"error":{"code":200}}'))
    result, _ = run_check(response)
    assert result.diagnostic.classification == "access_denied"
    assert result.diagnostic.status == 403
    assert result.diagnostic.meta_code == 200
    assert result.diagnostic.exception_type == "RuntimeError"
    assert "fake-app-secret" not in result.summary()


@pytest.mark.parametrize(
    ("replies", "stage", "exception_type"),
    [
        ((TypeError("fake-page-token"),), "TOKEN_INSPECTION", "TypeError"),
        (({"data": {}},), "TOKEN_VALIDATION", "ConnectionValidationError"),
        (({"data": {**TOKEN, "scopes": 4}},), "PERMISSION_VALIDATION", "ConnectionValidationError"),
        (({"data": TOKEN}, RuntimeError("fake-app-secret")), "PAGE_LOOKUP", "RuntimeError"),
        (({"data": TOKEN}, {}), "PAGE_VALIDATION", "ConnectionValidationError"),
    ],
)
def test_last_attempted_stage_and_safe_exception_type(replies, stage, exception_type):
    result, _ = run_check(*replies)
    assert not result.passed
    assert result.stage == stage
    assert result.diagnostic.exception_type == exception_type
    assert "fake-" not in result.summary()


def test_cli_sanitizes_unexpected_initialization_failure(monkeypatch, capsys):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    def fail(_config):
        raise type("fake_secret_in_type", (RuntimeError,), {})("fake-app-secret")

    monkeypatch.setattr("agents.facebook_connection.FacebookClient", fail)
    assert main() == 1
    output = capsys.readouterr()
    assert "Last attempted stage: CLIENT_INITIALIZATION" in output.out
    assert "Error classification: unexpected_error" in output.out
    assert "Exception type: Exception" in output.out
    assert "Next step:" in output.out
    assert "fake" not in output.out + output.err


def test_cli_reports_configuration_stage_without_credentials(monkeypatch, capsys):
    for key in ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert main() == 1
    output = capsys.readouterr()
    assert "Last attempted stage: CONFIG_VALIDATION" in output.out
    assert "Error classification: configuration_error" in output.out


def test_invalid_token_metadata_includes_safe_nested_error_codes():
    result, _ = run_check({"data": {"is_valid": False, "error": {
        "code": 190, "subcode": 463, "message": "fake-page-token",
    }}})
    assert result.stage == "TOKEN_VALIDATION"
    assert result.diagnostic.classification == "invalid_token"
    assert result.diagnostic.meta_code == 190
    assert result.diagnostic.meta_subcode == 463
    assert "fake-page-token" not in result.summary()
