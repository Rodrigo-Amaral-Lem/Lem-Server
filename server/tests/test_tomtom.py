from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException

from app import tomtom


def test_missing_key_and_existing_dev_overlay(tmp_path, monkeypatch):
    for name in ("LEM_TOMTOM_KEY", "LEM_TOMTOM_KEY_FILE", "LEM_TOMTOM_EVALUATION_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(HTTPException) as missing:
        tomtom.routing_key()
    assert missing.value.status_code == 503
    monkeypatch.setenv("LEM_TOMTOM_KEY", "ordinary-installation")
    assert tomtom.routing_key() == "ordinary-installation"
    key_file = tmp_path / "key"
    key_file.write_text("existing-dev", encoding="ascii")
    monkeypatch.setenv("LEM_TOMTOM_EVALUATION_KEY_FILE", str(key_file))
    assert tomtom.routing_key() == "existing-dev"


def test_traffic_forecast_and_provider_notice(tmp_path, monkeypatch):
    credential = tmp_path / "key"
    credential.write_text("synthetic-value")
    monkeypatch.setenv("LEM_TOMTOM_KEY_FILE", str(credential))
    requests = []

    class Connection:
        def __init__(self, host, timeout):
            assert host == "api.tomtom.com" and timeout > 0

        def request(self, method, url, headers):
            assert method == "GET"
            requests.append(urlsplit(url))

        def getresponse(self):
            return self

        status = 200

        def read(self, size):
            if requests[-1].path.endswith("/caption.json"):
                return b'{"copyrightsCaption":"TomTom"}'
            return b'{"routes":[{"summary":{"travelTimeInSeconds":617,"trafficDelayInSeconds":17}}]}'

        def close(self):
            pass

    monkeypatch.setattr(tomtom, "HTTPSConnection", Connection)
    departure = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    assert tomtom.travel_time((40.651234, -7.913456), (41.534567, -8.617891), departure) == (617, 17)
    assert requests[0].path == "/routing/1/calculateRoute/40.651234,-7.913456:41.534567,-8.617891/json"
    assert parse_qs(requests[0].query) == {
        "traffic": ["true"], "routeType": ["fastest"], "travelMode": ["car"],
        "routeRepresentation": ["summaryOnly"], "departAt": [departure.isoformat()], "key": ["synthetic-value"],
    }
    assert tomtom.attribution() == "TomTom"
    assert len(requests) == 2
