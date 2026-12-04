from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException

from app import tomtom_dev


def test_evaluation_scope(monkeypatch):
    monkeypatch.setenv("LEM_TOMTOM_EVALUATION_KEY_FILE", "/run/secrets/tomtom_evaluation")
    monkeypatch.setenv("LEM_AUTH_MODE", "entra")
    monkeypatch.setenv("LEM_PUBLIC_ORIGIN", tomtom_dev.ORIGIN)
    assert tomtom_dev.enabled(True)
    assert not tomtom_dev.enabled(False)
    monkeypatch.setenv("LEM_PUBLIC_ORIGIN", "https://app.loadingelectricmobility.com:4443")
    assert not tomtom_dev.enabled(True)


def test_traffic_forecast_and_provider_notice(tmp_path, monkeypatch):
    credential = tmp_path / "key"
    credential.write_text("synthetic-value")
    monkeypatch.setenv("LEM_TOMTOM_EVALUATION_KEY_FILE", str(credential))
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

    monkeypatch.setattr(tomtom_dev, "HTTPSConnection", Connection)
    first, second = sorted(tomtom_dev.TEST_POINTS)
    departure = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    with pytest.raises(HTTPException) as outside:
        tomtom_dev.travel_time((38, -9), second, departure)
    assert outside.value.status_code == 422 and not requests
    assert tomtom_dev.travel_time(first, second, departure) == (617, 17)
    assert parse_qs(requests[0].query) == {
        "traffic": ["true"], "routeType": ["fastest"], "travelMode": ["car"],
        "routeRepresentation": ["summaryOnly"], "departAt": [departure.isoformat()], "key": ["synthetic-value"],
    }
    assert tomtom_dev.attribution() == "TomTom"
    assert len(requests) == 2
