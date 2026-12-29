from unittest.mock import Mock, call

import pytest
import requests

from opus import feed


@pytest.fixture
def http(monkeypatch):
    get, sleep = Mock(), Mock()
    monkeypatch.setattr(feed.requests, "get", get)
    monkeypatch.setattr(feed.time, "sleep", sleep)
    return get, sleep


@pytest.mark.parametrize("key", ["rds", "rdsList", "data", "items", None])
def test_read_known_payloads(http, key):
    get, sleep = http
    records = [{"dt": 1625000000000, "song": "Artist - Title"}]
    get.return_value.json.return_value = {key: records} if key else records
    assert feed.fetch_opus() == records
    get.return_value.raise_for_status.assert_called_once()
    assert get.call_args.args[0].startswith("https://www.lrt.lt/api/json/rds?station=opus&v=")
    assert get.call_args.kwargs["timeout"] == (5, 15)
    sleep.assert_not_called()


@pytest.mark.parametrize("payload", [None, "text", [None], {"rds": {}}, {"unknown": []}])
def test_unexpected_schema_is_not_an_empty_playlist(http, payload):
    get, sleep = http
    get.return_value.json.return_value = payload
    with pytest.raises(ValueError, match="list of song records"):
        feed.fetch_opus()
    sleep.assert_not_called()


def test_undecodable_response_is_not_retried(http):
    get, sleep = http
    get.return_value.json.side_effect = ValueError()
    with pytest.raises(ValueError, match="invalid JSON"):
        feed.fetch_opus()
    sleep.assert_not_called()


def error(status):
    response = requests.Response()
    response.status_code = status
    return response


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_transient_failures_are_retried_with_backoff(http, status):
    get, sleep = http
    success = Mock()
    success.json.return_value = {"rds": [{"song": "A-B"}]}
    get.side_effect = [requests.ReadTimeout(), error(status), success]
    assert feed.fetch_opus() == [{"song": "A-B"}]
    assert get.call_count == 3
    assert sleep.call_args_list == [call(1), call(2)]


def test_bounded_connection_retries(http):
    get, sleep = http
    get.side_effect = requests.ConnectionError()
    with pytest.raises(requests.ConnectionError):
        feed.fetch_opus()
    assert get.call_count == 3
    assert sleep.call_count == 2


@pytest.mark.parametrize("status", [401, 403, 404, 429, 501])
def test_rejections_are_never_retried(http, status):
    get, sleep = http
    get.return_value = error(status)
    with pytest.raises(requests.HTTPError):
        feed.fetch_opus()
    assert get.call_count == 1
    sleep.assert_not_called()
