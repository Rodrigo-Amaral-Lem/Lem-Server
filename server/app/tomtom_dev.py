# SPDX-License-Identifier: GPL-3.0-only
"""Transient driving forecasts for the two synthetic stops of the Dev evaluation."""
import json
import os
from http.client import HTTPException as HTTPClientError, HTTPSConnection
from pathlib import Path
from urllib.parse import urlencode

from fastapi import HTTPException


ORIGIN = "https://app-dev.loadingelectricmobility.com:4443"
# This database is a copy of operational data. Only send the declared test
# points, even when a user opens an unrelated work order in Dev.
TEST_POINTS = {(40.666, -7.91), (40.64, -7.92)}


def enabled(client_supports_attribution):
    return (client_supports_attribution
            and os.getenv("LEM_PUBLIC_ORIGIN", "").rstrip("/") == ORIGIN
            and os.getenv("LEM_AUTH_MODE") == "entra"
            and bool(os.getenv("LEM_TOMTOM_EVALUATION_KEY_FILE")))


def fetch(path, parameters):
    try:
        key = Path(os.environ["LEM_TOMTOM_EVALUATION_KEY_FILE"]).read_text(encoding="ascii").strip()
        if not key:
            raise ValueError
    except (OSError, KeyError, ValueError):
        raise HTTPException(503, "Chave TomTom Evaluation indisponível em Dev.") from None
    # Keep the query string (including the key) out of logs and exceptions.
    # A direct HTTPS connection also prevents redirects carrying credentials.
    connection = HTTPSConnection("api.tomtom.com", timeout=8)
    try:
        query = urlencode({**parameters, "key": key})
        connection.request("GET", f"{path}?{query}", headers={"Accept": "application/json"})
        response = connection.getresponse()
        if response.status == 429:
            raise HTTPException(503, "O limite de pedidos TomTom foi atingido. Tente mais tarde.")
        if response.status in (401, 403):
            raise HTTPException(503, "Verifique a chave TomTom Evaluation e os produtos autorizados.")
        if response.status != 200:
            raise ValueError
        return json.loads(response.read(65537))
    except (ValueError, HTTPClientError, OSError):
        raise HTTPException(503, "O serviço TomTom não devolveu a previsão. Tente novamente.") from None
    finally:
        connection.close()


def travel_time(origin, destination, departure):
    points = [tuple(round(value, 6) for value in pair) for pair in (origin, destination)]
    if any(point not in TEST_POINTS for point in points):
        raise HTTPException(422, "A avaliação TomTom em Dev está limitada aos dois locais de ensaio.")
    locations = ":".join(f"{lat:.6f},{lon:.6f}" for lat, lon in points)
    result = fetch(f"/routing/1/calculateRoute/{locations}/json", {
        "traffic": "true", "routeType": "fastest", "travelMode": "car",
        "routeRepresentation": "summaryOnly", "departAt": departure.isoformat(),
    })
    try:
        summary = result["routes"][0]["summary"]
        seconds = summary["travelTimeInSeconds"]
        delay = summary["trafficDelayInSeconds"]
        if any(type(value) is not int or value < 0 for value in (seconds, delay)):
            raise ValueError
        return seconds, delay
    except (KeyError, IndexError, TypeError, ValueError):
        raise HTTPException(503, "A duração devolvida pela TomTom é inválida.") from None


def attribution():
    result = fetch("/map/2/copyrights/caption.json", {})
    caption = result.get("copyrightsCaption") if isinstance(result, dict) else None
    if not isinstance(caption, str) or not caption.strip():
        raise HTTPException(503, "A atribuição de direitos da TomTom está indisponível.")
    return caption
