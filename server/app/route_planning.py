# SPDX-License-Identifier: GPL-3.0-only
"""Work-order itineraries in Europe/Lisbon. Forecasts are transient; actuals belong to LEM."""
import hashlib
import json
import math
import os
import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Literal
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, select

from .models import (Charger, RoutePlaceRevision, RoutePreview, WorkOrderHours, WorkRoute, now)
from . import tomtom_dev

LISBON = ZoneInfo("Europe/Lisbon")
Clock = Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")]
LocalStart = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d$")]


class PlaceEdit(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    revision: int = Field(ge=0)
    kind: Literal["office", "rest"]
    name: str = Field(min_length=1, max_length=160)
    address: str = Field(min_length=1, max_length=400)
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)
    description: str = Field(default="", max_length=2000)


class Step(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    kind: Literal["start", "item", "visit", "night", "end"]
    place: UUID | None = None
    minutes: int = Field(default=120, ge=0, le=24 * 60)
    leave: Clock = "08:00"


class Itinerary(BaseModel):
    departure: LocalStart | None = None
    steps: list[Step] = Field(min_length=2, max_length=2000)


class ForecastRequest(BaseModel):
    revision: int = Field(ge=0)
    start: date
    due: date
    start_time: Clock = "00:00"
    due_time: Clock = "23:59"
    targets: list[UUID] = Field(min_length=1, max_length=1000)
    route: Itinerary


def hours(db, oid):
    row = db.get(WorkOrderHours, oid)
    return (row.start, row.due) if row else ("00:00", "23:59")


def latest_places(db):
    revisions = (select(RoutePlaceRevision.place_id, func.max(RoutePlaceRevision.revision).label("latest"))
                 .group_by(RoutePlaceRevision.place_id).subquery())
    records = db.scalars(select(RoutePlaceRevision).join(revisions,
        (RoutePlaceRevision.place_id == revisions.c.place_id) & (RoutePlaceRevision.revision == revisions.c.latest)))
    return {r.place_id: dict(r.data, id=r.place_id, revision=r.revision) for r in records}


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def places_for_review(route, places):
    """Track catalogue edits only while an unrecorded stop still uses the place."""
    saved_points = route.plan.get("points", {})
    reviewed = route.plan.get("basis", {}).get("locations", {})
    pending = set()
    locations = {}
    for step in route.plan["steps"]:
        pid = step.get("place")
        if not pid:
            continue
        point = saved_points.get(step["id"])
        if step["id"] not in route.history or pid not in reviewed or not point:
            pending.add(pid)
        elif pid not in locations or point["revision"] > locations[pid]["revision"]:
            # A place can occur several times with different recorded addresses.
            # Retain the newest reviewed snapshot until the route is reviewed again.
            locations[pid] = {**point, "location_revision": reviewed[pid]}
    locations.update((pid, places[pid]) for pid in pending)
    return locations


def order_signature(order, clock, route, places):
    effective = places_for_review(route, places)
    referenced = sorted(effective)
    locations = [(pid, effective[pid]["address"], effective[pid]["latitude"], effective[pid]["longitude"])
                 for pid in referenced]
    return digest([order.start, order.due, *clock, [i.target for i in order.items], locations,
                   [(pid, effective[pid].get("location_revision", effective[pid]["revision"])) for pid in referenced]])


def review_basis(order, clock, steps, places):
    return {"start": f"{order.start} {clock[0]}", "due": f"{order.due} {clock[1]}",
            "targets": [[i.target, i.external_id] for i in order.items],
            "locations": {s["place"]: places[s["place"]]["location_revision"] for s in steps if s.get("place")}}


def changes_since_review(before, after, places):
    if not before:
        return ["Reveja as datas, os IDs e os locais da rota."]
    changes = []
    for key, label in (("start", "Início da ordem"), ("due", "Fim da ordem")):
        if before[key] != after[key]:
            changes.append(f"{label} passou de {before[key]} para {after[key]}.")
    old, new = dict(before["targets"]), dict(after["targets"])
    added = [name for key, name in new.items() if key not in old]
    removed = [name for key, name in old.items() if key not in new]
    if added:
        changes.append("IDs adicionados: " + ", ".join(added))
    if removed:
        changes.append("IDs removidos: " + ", ".join(removed))
    if [key for key in old if key in new] != [key for key in new if key in old]:
        changes.append("A sequência dos IDs foi alterada.")
    for pid, revision in after["locations"].items():
        if before["locations"].get(pid) != revision:
            changes.append(f"Morada ou coordenadas atualizadas em {places[pid]['name']}.")
    return changes or ["A ordem foi alterada e reposta desde a última revisão."]


def reconcile(plan, items, history, *, resolving=None):
    """Anchor optional stops to the next surviving ID when the dispatcher edits the order."""
    steps = plan["steps"]
    previous_items = {s["id"]: s for s in steps if s["kind"] == "item"}
    # A newly resolved visit was pending immediately before this transaction.
    # Older results may predate the route and must not become stops on it.
    sequence = [i.target for i in items if i.state == "pending" or i.target == resolving or i.target in previous_items]
    if sequence == [s["id"] for s in steps if s["kind"] == "item"]:
        return {"departure": plan["departure"], "steps": steps}
    # A dispatcher can reorder the work still to do. Occurrences already recorded
    # keep their relative order even if the corresponding IDs move in the order.
    performed = [s for s in steps[1:-1] if s["id"] in history]
    sequence = [key for key in sequence if key not in history]
    surviving = set(sequence)
    before = defaultdict(list)
    anchor = "end"
    for step in reversed(steps[1:-1]):
        if step["id"] in history:
            continue
        if step["kind"] == "item":
            if step["id"] in surviving:
                anchor = step["id"]
        else:
            before[anchor].append(step)
    result = [steps[0], *performed]
    for target in sequence:
        result.extend(reversed(before[target]))
        result.append(previous_items.get(target) or Step(id=target, kind="item").model_dump(mode="json"))
    result.extend(reversed(before["end"]))
    result.append(steps[-1])
    return {"departure": plan["departure"], "steps": result}


def place_point(place):
    return {key: place[key] for key in ("id", "revision", "kind", "name", "address", "latitude", "longitude", "description")}


def station_point(charger):
    details = charger.details or {}
    return {"id": charger.station_id or charger.id, "name": charger.external_id,
            "address": str(details.get("address") or ""), "latitude": details.get("latitude"),
            "longitude": details.get("longitude")}


def coordinates(point):
    try:
        lat, lng = (float(str(point[key]).replace(",", ".")) for key in ("latitude", "longitude"))
        if math.isfinite(lat) and math.isfinite(lng) and abs(lat) <= 90 and abs(lng) <= 180:
            return lat, lng
    except (ValueError, KeyError, TypeError):
        pass
    raise HTTPException(422, f"Verifique as coordenadas de {point['name']}.")


def local_instant(day, clock):
    try:
        wall = datetime.combine(date.fromisoformat(str(day)), time.fromisoformat(clock))
    except ValueError as exc:
        raise HTTPException(422, "Data ou hora inválida.") from exc
    instant = wall.replace(tzinfo=LISBON).astimezone(timezone.utc)
    if instant.astimezone(LISBON).replace(tzinfo=None) != wall:
        raise HTTPException(422, "A hora escolhida não existe devido à mudança da hora legal.")
    return instant


def google_duration(origin, destination, departure):
    key = os.getenv("LEM_GOOGLE_ROUTES_KEY")
    if not key:
        raise HTTPException(503, "Configure a chave Google Routes no servidor para calcular esta viagem.")
    def waypoint(coords):
        return {"location": {"latLng": {"latitude": coords[0], "longitude": coords[1]}}}
    payload = {"origin": waypoint(origin), "destination": waypoint(destination), "travelMode": "DRIVE",
               "routingPreference": "TRAFFIC_AWARE", "departureTime": departure.isoformat()}
    req = Request("https://routes.googleapis.com/directions/v2:computeRoutes", json.dumps(payload).encode(),
                  headers={"Content-Type": "application/json", "X-Goog-Api-Key": key,
                           "X-Goog-FieldMask": "routes.duration"}, method="POST")
    try:
        with urlopen(req, timeout=8) as response:
            duration = json.load(response)["routes"][0]["duration"]
        if not re.fullmatch(r"\d+(?:\.\d{1,9})?s", duration):
            raise ValueError("Invalid duration")
        return Decimal(duration[:-1])
    except (HTTPError, URLError, TimeoutError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise HTTPException(503, "Google Maps não devolveu a estimativa. Verifique a ligação, a chave e a quota e tente novamente.") from exc


def validate_steps(plan, wanted, history, previous):
    steps = plan["steps"]
    ids = [s["id"] for s in steps]
    pending = [s["id"] for s in steps if s["kind"] == "item" and s["id"] not in history]
    if len(set(ids)) != len(ids) or pending != [key for key in wanted if key not in history]:
        raise HTTPException(409, "A sequência de intervenções mudou. Reveja a rota.")
    for index, step in enumerate(steps):
        kind = step["kind"]
        endpoint = "start" if index == 0 else "end" if index == len(steps) - 1 else None
        if endpoint and (kind != endpoint or step["id"] != endpoint):
            raise HTTPException(422, "Escolha a partida e a chegada.")
        if not endpoint and kind in ("start", "end"):
            raise HTTPException(422, "Extremo da rota repetido.")
        if (kind == "item") == bool(step["place"]):
            raise HTTPException(422, "Escolha um local guardado para cada paragem.")
    if history and previous:
        if "start" in history and previous["departure"] != plan["departure"]:
            raise HTTPException(409, "A partida já foi registada.")
        historical = {s["id"]: s for s in previous["steps"] if s["id"] in history}
        new = {s["id"]: s for s in steps}
        if any(new.get(key) != step for key, step in historical.items()):
            raise HTTPException(409, "As etapas realizadas conservam o local e o planeamento originais.")
        if [key for key in ids if key in historical] != list(historical):
            raise HTTPException(409, "A sequência das etapas realizadas deve ser preservada.")


def points_for(db, plan, places, history, snapshots=None):
    targets = [s["id"] for s in plan["steps"] if s["kind"] == "item"]
    stations = {c.id: station_point(c) for c in db.scalars(select(Charger).where(Charger.id.in_(targets)))}
    result = {}
    for step in plan["steps"]:
        key = step["id"]
        if key in history:
            point = history[key]["point"]
        elif step["kind"] == "item":
            point = stations.get(key) or (snapshots or {}).get(key)
        else:
            place = places.get(step["place"])
            point = place_point(place) if place else None
        if not point:
            raise HTTPException(409, "Uma etapa deixou de estar disponível. Atualize a ordem.")
        result[key] = point
    return result


def forecast_sequence(steps, history):
    """Project pending travel from the most recent field record, keeping pending stops in plan order."""
    if not history:
        return steps
    recorded = []
    pending = []
    for step in steps:
        event = history.get(step["id"], {})
        stamp = event.get("departed") or event.get("arrived")
        if stamp:
            recorded.append((datetime.fromisoformat(stamp), step))
        elif step["kind"] != "start":
            pending.append(step)
    recorded.sort(key=lambda entry: entry[0])
    # A missing departure record still has a display row. Once field events
    # exist, that office is no longer the origin of the next pending trip.
    start = [] if steps[0]["id"] in history else [steps[0]]
    return start + [step for _, step in recorded] + pending


def forecast(body, plan, points, history, instant, *, tomtom=False):
    departure = body.route.departure or f"{body.start}T{body.start_time}"
    cursor = local_instant(*departure.split("T"))
    earliest = local_instant(body.start, body.start_time)
    deadline = local_instant(body.due, body.due_time)
    if cursor < earliest and not history:
        raise HTTPException(422, "A partida é anterior ao início da ordem.")
    rows_by_id = {}
    previous = None
    totals = defaultdict(lambda: {"travel": 0, "work": 0, "visit": 0})
    crosses_midnight = False
    traffic_provider = ""

    def add_duration(category, start, end):
        nonlocal crosses_midnight
        while start < end:
            day = start.astimezone(LISBON).date()
            midnight = local_instant(day + timedelta(days=1), "00:00")
            until = min(end, midnight)
            totals[str(day)][category] += int((until - start).total_seconds())
            if end > midnight:
                crosses_midnight = True
            start = until
    for step in forecast_sequence(plan["steps"], history):
        sid, kind = step["id"], step["kind"]
        point = points[sid]
        actual = history.get(sid, {})
        seconds = 0
        traffic_delay = None
        delayed = False
        if actual.get("arrived") or actual.get("departed"):
            arrival = datetime.fromisoformat(actual.get("arrived") or actual["departed"])
        else:
            if cursor < instant:
                # The remaining agenda starts now even when the next ID is at the same site.
                cursor = instant + timedelta(seconds=5)
                delayed = True
            if previous and (previous.get("id") != point.get("id") or not point.get("id")
                             or previous.get("revision") != point.get("revision")):
                origin, dest = coordinates(previous), coordinates(point)
                if origin != dest:
                    # An overdue pending leg can only be forecast from the present.
                    when = max(cursor, instant + timedelta(seconds=5))
                    delayed = delayed or when > cursor
                    try:
                        if tomtom:
                            estimate, traffic_delay = tomtom_dev.travel_time(origin, dest, when)
                            traffic_provider = "tomtom"
                        else:
                            estimate = google_duration(origin, dest, when)
                            traffic_provider = "google"
                    except HTTPException as error:
                        raise HTTPException(error.status_code, f"{previous['name']} → {point['name']}: {error.detail}") from error
                    seconds = math.ceil(estimate) if estimate >= 120 else 0
                    cursor = when
            arrival = cursor + timedelta(seconds=seconds)
        local_day = arrival.astimezone(LISBON).date()
        if actual.get("departed"):
            cursor = datetime.fromisoformat(actual["departed"])
        elif kind == "night":
            cursor = local_instant(local_day + timedelta(days=1), step["leave"])
        else:
            cursor = arrival + timedelta(minutes=step["minutes"] if kind in ("item", "visit") else 0)
        add_duration("travel", arrival - timedelta(seconds=seconds), arrival)
        if kind in ("item", "visit"):
            category = "work" if kind == "item" else "visit"
            add_duration(category, arrival, cursor)
        row = dict(id=sid, kind=kind, point=point, arrived=arrival.astimezone(LISBON).isoformat(),
                   departed=cursor.astimezone(LISBON).isoformat(), seconds=seconds, delayed=delayed, actual=actual)
        previous = point
        if traffic_delay is not None:
            row["traffic_delay_seconds"] = traffic_delay
        rows_by_id[sid] = row
    rows = [rows_by_id[step["id"]] for step in plan["steps"]]
    result = {"rows": rows, "totals": totals, "crosses_midnight": crosses_midnight, "conflict": cursor >= deadline}
    result["traffic_provider"] = traffic_provider
    if traffic_provider == "tomtom":
        result["attribution"] = tomtom_dev.attribution()
    return result


def prepare(db, oid, body, order, route):
    if body.revision != (order.revision if order else 0):
        raise HTTPException(409, "A ordem mudou. Volte a abrir a rota.")
    targets = [str(t) for t in body.targets]
    states = {i.target: i.state for i in order.items} if order else {}
    plan = body.route.model_dump(mode="json")
    history = route.history if route else {}
    previous_items = {s["id"] for s in route.plan["steps"] if s["kind"] == "item"} if route else set()
    wanted = [t for t in targets if states.get(t, "pending") == "pending" or t in previous_items]
    validate_steps(plan, wanted, history, route.plan if route else None)
    places = latest_places(db)
    for step in plan["steps"]:
        if step["place"] and step["place"] not in places:
            raise HTTPException(422, "Escolha um local guardado.")
    points = points_for(db, plan, places, history, route.plan.get("points") if route else None)
    stamp = digest([oid, body.model_dump(mode="json"), history, points,
                    [(s["place"], places[s["place"]]["revision"]) for s in plan["steps"] if s["place"]]])
    return plan, points, places, stamp


def issue_preview(db, owner, fingerprint):
    token = str(uuid4())
    db.execute(delete(RoutePreview).where(RoutePreview.expires <= now()))
    db.add(RoutePreview(id=token, owner=owner, fingerprint=fingerprint,
                        expires=(datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()))
    db.commit()
    return token


def require_preview(db, token, owner, fingerprint):
    receipt = db.get(RoutePreview, str(token)) if token else None
    if not receipt or receipt.owner != owner or receipt.expires <= now() or receipt.fingerprint != fingerprint:
        raise HTTPException(409, "O plano ou um local mudou. Recalcule antes de guardar.")


def unavailable_station_point(item):
    # An old order can outlive a purged membership without ever having saved
    # a route snapshot for it. Preserve its identity without inventing a location.
    return {
        "id": item.station_id or item.target, "name": item.external_id, "address": "",
        "latitude": None, "longitude": None,
    }


def sync_work_steps(db, order, route, *, resolving=None):
    plan = reconcile(route.plan, order.items, route.history, resolving=resolving)
    if plan["steps"] == route.plan["steps"]:
        return
    # Optional stops keep their previously reviewed snapshots. Only work items
    # can be introduced by editing the order instead of editing the route.
    stops = {step["id"] for step in plan["steps"]}
    points = {key: value for key, value in route.plan["points"].items() if key in stops}
    missing = stops - points.keys()
    if missing:
        for charger in db.scalars(select(Charger).where(Charger.id.in_(missing))):
            points[charger.id] = station_point(charger)
        for item in order.items:
            if item.target in missing and item.target not in points:
                recorded = route.history.get(item.target, {}).get("point")
                points[item.target] = recorded or unavailable_station_point(item)
    route.plan = {**route.plan, **plan, "points": points}


def archive_plan(db, order, route, places):
    sync_work_steps(db, order, route)
    points = points_for(db, route.plan, places, route.history, route.plan["points"])
    return {**route.plan, "points": points}


def freeze_result(db, order, item):
    route = db.get(WorkRoute, item.order_id)
    if not route or route.closed or item.target in route.history:
        return
    sync_work_steps(db, order, route, resolving=item.target)
    charger = db.get(Charger, item.target)
    if charger:
        point = station_point(charger)
    else:
        point = route.plan["points"].get(item.target) or unavailable_station_point(item)
    route.history = {**route.history, item.target: {"point": point, "departed": item.resolved_at,
                                                  "state": item.state, "by": item.resolved_by}}
