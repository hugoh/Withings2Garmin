import json
import os
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
import requests

from withings2garmin.withings_client import WithingsClient, WithingsException


@pytest.fixture(autouse=True)
def withings_env(monkeypatch, tmp_path):
    monkeypatch.setenv("WITHINGS_CLIENT_ID", "client-id")
    monkeypatch.setenv("WITHINGS_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("WITHINGS_TOKENS_FILE", str(tmp_path / "withings_tokens.json"))
    monkeypatch.chdir(tmp_path)


def _client_with_tokens(tokens):
    with open(os.environ["WITHINGS_TOKENS_FILE"], "w") as f:
        json.dump(tokens, f)
    with patch("withings2garmin.withings_client.requests.post") as mock_post:
        mock_post.return_value = MagicMock(
            json=lambda: {
                "status": 0,
                "body": {
                    "access_token": "new-access",
                    "refresh_token": "new-refresh",
                    "userid": "u1",
                },
            }
        )
        return WithingsClient()


def test_missing_env_vars_falls_back_to_default_credentials(monkeypatch):
    # WITHINGS_CLIENT_ID/SECRET/CALLBACK_URL are optional - unset, the
    # client falls back to the shared DEFAULT_CLIENT_ID/DEFAULT_CLIENT_SECRET/
    # DEFAULT_CALLBACK_URL rather than requiring every user to register
    # their own Withings app. The callback URL must match what's actually
    # registered for that shared app, or Withings rejects the authorize
    # request with a redirect_uri mismatch.
    from withings2garmin.withings_client import (
        DEFAULT_CALLBACK_URL,
        DEFAULT_CLIENT_ID,
        DEFAULT_CLIENT_SECRET,
    )

    monkeypatch.delenv("WITHINGS_CLIENT_ID", raising=False)
    monkeypatch.delenv("WITHINGS_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("WITHINGS_CALLBACK_URL", raising=False)

    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    assert client.client_id == DEFAULT_CLIENT_ID
    assert client.client_secret == DEFAULT_CLIENT_SECRET
    assert client.callback_url == DEFAULT_CALLBACK_URL


def test_missing_credentials_raises_if_defaults_also_unset(monkeypatch):
    monkeypatch.delenv("WITHINGS_CLIENT_ID", raising=False)
    monkeypatch.delenv("WITHINGS_CLIENT_SECRET", raising=False)
    monkeypatch.setattr("withings2garmin.withings_client.DEFAULT_CLIENT_ID", "")
    monkeypatch.setattr("withings2garmin.withings_client.DEFAULT_CLIENT_SECRET", "")

    with pytest.raises(WithingsException):
        WithingsClient()


def test_explicit_env_vars_override_default_credentials():
    # withings_env fixture sets WITHINGS_CLIENT_ID/SECRET explicitly.
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    assert client.client_id == "client-id"
    assert client.client_secret == "client-secret"


def test_ensure_authenticated_prompts_for_auth_code_when_no_tokens():
    with (
        patch("builtins.input", return_value="the-auth-code"),
        patch("withings2garmin.withings_client.requests.post") as mock_post,
    ):
        mock_post.return_value = MagicMock(
            json=lambda: {
                "status": 0,
                "body": {
                    "access_token": "access",
                    "refresh_token": "refresh",
                    "userid": "u1",
                },
            }
        )
        client = WithingsClient()

    assert client.tokens["access_token"] == "access"
    assert client.tokens["auth_code"] == "the-auth-code"


def test_ensure_authenticated_reuses_saved_tokens():
    client = _client_with_tokens(
        {"access_token": "existing", "refresh_token": "existing-refresh"}
    )
    assert client.tokens["access_token"] == "new-access"


def test_get_auth_code_raises_on_empty_input():
    with patch("builtins.input", return_value="   "):
        client = WithingsClient.__new__(WithingsClient)
        client.client_id = "id"
        client.callback_url = "http://localhost/callback"
        with pytest.raises(WithingsException):
            client._get_auth_code()


def test_process_measurements_maps_known_types():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    raw = [
        {
            "grpid": 12345,
            "date": int(datetime(2024, 1, 1).timestamp()),
            "measures": [
                {"type": 1, "value": 8000, "unit": -2},  # weight 80.00
                {"type": 6, "value": 2000, "unit": -2},  # fat_ratio 20.00
            ],
        }
    ]
    processed = client._process_measurements(raw)

    assert len(processed) == 1
    assert processed[0]["grpid"] == "12345"
    assert processed[0]["measurements"]["weight"] == 80.0
    assert processed[0]["measurements"]["fat_ratio"] == 20.0


def test_process_measurements_falls_back_to_synthetic_id_when_grpid_missing(caplog):
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    raw = [
        {
            "date": int(datetime(2024, 1, 1).timestamp()),
            "measures": [{"type": 1, "value": 8000, "unit": -2}],
        }
    ]
    processed = client._process_measurements(raw)

    assert processed[0]["grpid"].startswith("synthetic:")
    assert "missing grpid" in caplog.text


def test_filter_unsynced_excludes_already_synced_grpids():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})
    client.tokens["synced_grpids"] = ["1"]

    measurements = [
        {"grpid": "1", "timestamp": datetime(2024, 1, 1), "measurements": {}},
        {"grpid": "2", "timestamp": datetime(2024, 1, 2), "measurements": {}},
    ]

    unsynced = client.filter_unsynced(measurements)

    assert [m["grpid"] for m in unsynced] == ["2"]


def test_mark_synced_persists_grpids():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    measurements = [
        {"grpid": "1", "timestamp": datetime(2024, 1, 1), "measurements": {}},
        {"grpid": "2", "timestamp": datetime(2024, 1, 2), "measurements": {}},
    ]
    client.mark_synced(measurements)

    assert client.tokens["synced_grpids"] == ["1", "2"]

    # Persisted to disk, not just in-memory.
    with open(client.tokens_file) as f:
        saved = json.load(f)
    assert saved["synced_grpids"] == ["1", "2"]


def test_mark_synced_with_no_measurements_is_a_noop():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})
    client.mark_synced([])
    assert "synced_grpids" not in client.tokens


def test_save_tokens_writes_via_temp_file_and_replace():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    with patch("withings2garmin.withings_client.os.replace") as mock_replace:
        client._save_tokens()

    mock_replace.assert_called_once()
    tmp_arg, target_arg = mock_replace.call_args[0]
    assert tmp_arg == f"{client.tokens_file}.tmp.{os.getpid()}"
    assert target_arg == client.tokens_file


def test_save_tokens_crash_mid_write_leaves_target_untouched():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})
    with open(client.tokens_file) as f:
        original_content = f.read()

    with (
        patch(
            "withings2garmin.withings_client.json.dump",
            side_effect=RuntimeError("boom"),
        ),
        pytest.raises(RuntimeError),
    ):
        client._save_tokens()

    # Target file is exactly as it was before the failed write attempt.
    with open(client.tokens_file) as f:
        assert f.read() == original_content


def test_save_tokens_crash_mid_write_removes_stray_temp_file():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})
    tmp_path = f"{client.tokens_file}.tmp.{os.getpid()}"

    with (
        patch(
            "withings2garmin.withings_client.json.dump",
            side_effect=RuntimeError("boom"),
        ),
        pytest.raises(RuntimeError),
    ):
        client._save_tokens()

    assert not os.path.exists(tmp_path)


def test_save_tokens_survives_a_stale_leftover_temp_file():
    # A prior crash could have left a same-named temp file behind (e.g. PID
    # reuse across reboots); a fresh save must not be blocked by it.
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})
    tmp_path = f"{client.tokens_file}.tmp.{os.getpid()}"
    with open(tmp_path, "w") as f:
        f.write("stale leftover content")

    client.tokens["last_sync"] = 12345
    client._save_tokens()

    with open(client.tokens_file) as f:
        assert json.load(f)["last_sync"] == 12345


def test_get_measurements_raises_on_error_status():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    with patch("withings2garmin.withings_client.requests.post") as mock_post:
        mock_post.return_value = MagicMock(json=lambda: {"status": 1})
        with pytest.raises(WithingsException):
            client.get_measurements(datetime(2024, 1, 1), datetime(2024, 1, 2))


def test_get_height_raises_on_error_status():
    # get_height() must raise like get_measurements() does for the identical
    # failure signature, rather than silently returning None - indistinguish-
    # able from "no height recorded" and previously logged nowhere.
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    with patch("withings2garmin.withings_client.requests.post") as mock_post:
        mock_post.return_value = MagicMock(json=lambda: {"status": 1})
        with pytest.raises(WithingsException):
            client.get_height()


def test_get_height_returns_latest_value():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    with patch("withings2garmin.withings_client.requests.post") as mock_post:
        mock_post.return_value = MagicMock(
            json=lambda: {
                "status": 0,
                "body": {
                    "measuregrps": [
                        {
                            "date": int(datetime(2023, 1, 1).timestamp()),
                            "measures": [{"type": 4, "value": 175, "unit": -2}],
                        },
                        {
                            "date": int(datetime(2024, 1, 1).timestamp()),
                            "measures": [{"type": 4, "value": 180, "unit": -2}],
                        },
                    ]
                },
            }
        )
        height = client.get_height()

    assert height == pytest.approx(1.80)


def test_get_last_sync_and_set_last_sync():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    client.set_last_sync(1704067200)

    assert client.get_last_sync() == 1704067200
    with open(client.tokens_file) as f:
        assert json.load(f)["last_sync"] == 1704067200


def test_get_measurements_retries_on_connection_error_then_succeeds():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    success = MagicMock(json=lambda: {"status": 0, "body": {"measuregrps": []}})
    with (
        patch(
            "withings2garmin.withings_client.requests.post",
            side_effect=[requests.exceptions.ConnectionError("boom"), success],
        ) as mock_post,
        patch("time.sleep"),
    ):
        result = client.get_measurements(datetime(2024, 1, 1), datetime(2024, 1, 2))

    assert result == []
    assert mock_post.call_count == 2


def test_get_measurements_gives_up_after_max_attempts():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    with (
        patch(
            "withings2garmin.withings_client.requests.post",
            side_effect=requests.exceptions.ConnectionError("boom"),
        ) as mock_post,
        patch("time.sleep"),
        pytest.raises(requests.exceptions.ConnectionError),
    ):
        client.get_measurements(datetime(2024, 1, 1), datetime(2024, 1, 2))

    assert mock_post.call_count == 3


def test_get_measurements_does_not_retry_on_withings_status_error():
    # A non-zero Withings status is an auth/logic error, not transient -
    # retrying it wastes time and won't change the outcome.
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    with (
        patch("withings2garmin.withings_client.requests.post") as mock_post,
        patch("time.sleep") as mock_sleep,
    ):
        mock_post.return_value = MagicMock(json=lambda: {"status": 1})
        with pytest.raises(WithingsException):
            client.get_measurements(datetime(2024, 1, 1), datetime(2024, 1, 2))

    assert mock_post.call_count == 1
    mock_sleep.assert_not_called()


def _sent_requests(*bodies):
    """Patch the transport; yields the prepared requests through mock calls."""
    responses = []
    for body in bodies:
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"status": 0, "body": body}).encode()
        responses.append(response)
    return patch("requests.adapters.HTTPAdapter.send", side_effect=responses)


def test_token_refresh_sends_secrets_in_body_not_url():
    with open(os.environ["WITHINGS_TOKENS_FILE"], "w") as f:
        json.dump({"access_token": "a", "refresh_token": "old-refresh"}, f)

    with _sent_requests({"access_token": "b", "refresh_token": "r"}) as send:
        WithingsClient()

    request = send.call_args.args[0]
    assert request.url == "https://wbsapi.withings.net/v2/oauth2"
    assert "client_secret=client-secret" in request.body
    assert "refresh_token=old-refresh" in request.body


def test_auth_code_exchange_sends_secrets_in_body_not_url():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})
    client.tokens["auth_code"] = "the-code"

    with _sent_requests({"access_token": "b", "refresh_token": "r"}) as send:
        client._get_access_token()

    request = send.call_args.args[0]
    assert request.url == "https://wbsapi.withings.net/v2/oauth2"
    assert "client_secret=client-secret" in request.body
    assert "code=the-code" in request.body


@pytest.mark.parametrize(
    "fetch",
    [
        lambda c: c.get_measurements(datetime(2024, 1, 1), datetime(2024, 1, 2)),
        lambda c: c.get_height(),
    ],
    ids=["measurements", "height"],
)
def test_getmeas_sends_access_token_in_header_not_url(fetch):
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    with _sent_requests({"measuregrps": []}) as send:
        fetch(client)

    request = send.call_args.args[0]
    assert request.url == "https://wbsapi.withings.net/measure"
    assert request.headers["Authorization"] == "Bearer new-access"
    assert "action=getmeas" in request.body
    assert "new-access" not in request.body


def test_every_request_has_a_timeout():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})
    client.tokens["auth_code"] = "the-code"
    tokens = {"access_token": "b", "refresh_token": "r"}

    with _sent_requests(tokens, tokens, {"measuregrps": []}) as send:
        client._get_access_token()
        client._refresh_access_token()
        client.get_height()

    assert send.call_count == 3
    assert all(call.kwargs["timeout"] for call in send.call_args_list)


def _weight_group(grpid):
    return {
        "grpid": grpid,
        "date": int(datetime(2024, 1, 1).timestamp()),
        "measures": [{"type": 1, "value": 80, "unit": 0}],
    }


def test_get_measurements_follows_pagination():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})

    with _sent_requests(
        {"measuregrps": [_weight_group(1)], "more": 1, "offset": 7},
        {"measuregrps": [_weight_group(2)], "more": 0, "offset": 0},
    ) as send:
        result = client.get_measurements(datetime(2024, 1, 1), datetime(2024, 1, 2))

    assert [m["grpid"] for m in result] == ["1", "2"]
    first, second = (call.args[0].body for call in send.call_args_list)
    assert "offset" not in first
    assert second == f"{first}&offset=7"


def test_get_height_follows_pagination():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})
    height = {
        "date": int(datetime(2024, 1, 1).timestamp()),
        "measures": [{"type": 4, "value": 180, "unit": -2}],
    }

    with _sent_requests(
        {"measuregrps": [], "more": 1, "offset": 7}, {"measuregrps": [height]}
    ):
        assert client.get_height() == pytest.approx(1.80)


def test_pagination_raises_when_offset_does_not_advance():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})
    stuck = {"measuregrps": [_weight_group(1)], "more": 1, "offset": 7}

    with (
        _sent_requests(stuck, stuck),
        pytest.raises(WithingsException, match="offset"),
    ):
        client.get_measurements(datetime(2024, 1, 1), datetime(2024, 1, 2))


def test_get_measurements_updated_since_filters_by_update_time():
    client = _client_with_tokens({"access_token": "a", "refresh_token": "r"})
    since = datetime(2024, 3, 1)

    # A measurement can reach Withings between two pages: only the first page's
    # time is safe to resume from.
    with _sent_requests(
        {
            "updatetime": "1710000000",
            "measuregrps": [_weight_group(1)],
            "more": 1,
            "offset": 7,
        },
        {"updatetime": "1710000005", "measuregrps": [_weight_group(2)]},
    ) as send:
        measurements, updated_at = client.get_measurements_updated_since(since)

    assert [m["grpid"] for m in measurements] == ["1", "2"]
    assert updated_at == 1710000000
    body = send.call_args_list[0].args[0].body
    assert f"lastupdate={int(since.timestamp())}" in body
    # Withings documents these as incompatible with lastupdate.
    assert "startdate" not in body
    assert "enddate" not in body
