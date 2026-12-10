# SPDX-License-Identifier: GPL-3.0-only
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from app import route_planning as rp
from app.models import Charger
from test_postgres_branding import postgres_setup
from test_work_orders import account
from test_workflow import setup, upload, xlsx


@pytest.mark.parametrize("backend", ["setup", "postgres_setup"])
def test_route_lifecycle_and_location_history(backend, request, monkeypatch):
    client, admin, contract, app = request.getfixturevalue(backend)
    uid, tech = account(client, admin, "rotas")
    upload(client, admin, contract["id"], True).raise_for_status()
    targets = [i["target"] for i in client.get("/api/work-order-candidates", headers=admin).json()]
    with app.state.factory.begin() as db:
        for index, key in enumerate(targets):
            charger = db.get(Charger, key)
            charger.details = {**charger.details, "latitude": str(40 + index), "longitude": "-8.2"}
    def place(pid, revision, lat, name):
        return client.put("/api/route-places/" + pid, headers=admin, json={
            "revision":revision, "kind":"office" if name.startswith("Sede") else "rest",
            "name":name, "address":"Rua de São João", "description":"Âncora guest house",
            "latitude":lat, "longitude":-8.2})
    office, hotel = str(uuid4()), str(uuid4())
    place(office, 0, 40, "Sede Âncora").raise_for_status()
    place(hotel, 0, 42, "São João Guest House").raise_for_status()
    assert client.get("/api/route-places", headers=tech).status_code == 403
    oid = str(uuid4())
    url = "/api/work-orders/" + oid
    day = datetime.now(rp.LISBON).date()
    body = dict(revision=0, start=str(day), due=str(day + timedelta(days=4)),
                start_time="00:00", due_time="18:00", targets=targets)
    steps = [{"kind":"start", "id":"start", "place":office},
             {"kind":"item", "id":targets[0], "minutes":90},
             {"kind":"night", "id":"overnight", "place":hotel, "leave":"08:45"},
             {"kind":"visit", "id":"stop", "place":office, "minutes":25},
             {"kind":"item", "id":targets[1]}, {"kind":"end", "id":"end", "place":office}]
    route = {"steps":steps}
    calls = []
    def duration(origin, dest, departure):
        calls.append((origin, dest, departure))
        return Decimal("120")
    monkeypatch.setattr(rp, "google_duration", duration)
    def preview():
        response = client.post(url + "/route/preview", headers=admin, json={**body, "route":route})
        response.raise_for_status()
        return response.json()
    def save(token):
        return client.put(url, headers=admin, json={**body, "id":oid, "technicians":[uid],
                                                    "route":route, "preview":token})
    forecast = preview()
    assert forecast["rows"][2]["departed"][11:16] == "08:45"
    save(forecast["preview"]).raise_for_status()
    save(forecast["preview"]).raise_for_status()  # Lost acknowledgement.
    def listing():
        return next(o for o in client.get("/api/work-orders",headers=admin).json()["orders"] if o["id"] == oid)
    def view(auth):
        return client.get(url + "/route", headers=auth).json()
    def update_steps(sequence):
        body["revision"] = listing()["revision"]
        route["steps"] = sequence
        calculated = preview()
        save(calculated["preview"]).raise_for_status()
        assert [s["id"] for s in view(admin)["plan"]["steps"]] == [s["id"] for s in sequence]
        assert [s["id"] for s in sequence if s["kind"] == "item"] == targets
        return calculated

    start, first, night, visit, second, end = steps
    modified_night = {**night, "leave":"09:10", "place":office}
    moved = update_steps([start, modified_night, first, second, {**visit, "minutes":45, "place":hotel}, end])
    assert moved["rows"][1]["departed"][11:16] == "09:10"
    assert moved["rows"][2]["arrived"][:10] == str(day + timedelta(days=1))
    continuous = update_steps([start, first, second, end])
    assert all(r["kind"] not in ("night", "visit") for r in continuous["rows"])
    update_steps(steps)
    assert not listing()["route_review"]
    shown = view(tech)
    event = {"revision":shown["revision"], "signature":shown["signature"], "step":"start", "event":"departed"}
    client.put(url+"/route/event", headers=tech, json=event).raise_for_status()
    client.put(url+"/route/event", headers=tech, json=event).raise_for_status()
    place(office, 1, 43, "Sede Âncora").raise_for_status()
    assert listing()["route_review"]
    shown = view(admin)
    assert shown["points"]["start"]["latitude"] == 40
    assert shown["points"]["stop"]["latitude"] == 43
    assert "Sede Âncora" in " ".join(shown["changes"])
    assert shown["order"]["technicians"] == [uid]
    stale = {"revision":shown["revision"], "signature":shown["signature"], "receipt":shown["receipt"]}
    place(office, 2, 44, "Sede Âncora").raise_for_status()
    assert client.put(url+"/route/review", headers=admin, json=stale).status_code == 409
    shown = view(admin)
    assert client.put(url+"/route/review", headers=admin, json={
        "revision":shown["revision"], "signature":shown["signature"], "receipt":shown["receipt"]}).status_code == 200
    assert not listing()["route_review"]
    # An older client's order save omits route settings and time fields.
    order = listing()
    client.put(url, headers=admin, json=dict(id=oid, revision=order["revision"], start=body["start"],
               due=body["due"], targets=list(reversed(targets)), technicians=[uid])).raise_for_status()
    assert listing()["route_review"] and listing()["due_time"] == "18:00"
    assert [s["id"] for s in view(admin)["plan"]["steps"] if s["kind"] == "item"] == list(reversed(targets))
    removed = client.request("DELETE", url + "/route", headers=admin, json={"revision":listing()["revision"]})
    removed.raise_for_status()
    assert not listing()["has_route"] and [s["target"] for s in listing()["items"]] == list(reversed(targets))

    body.update(revision=listing()["revision"], targets=list(reversed(targets)))
    route["steps"] = [start, second, night, first, end]
    save(preview()["preview"]).raise_for_status()
    def register(step, action):
        shown = view(tech)
        return client.put(url+"/route/event", headers=tech, json={"revision":shown["revision"],
            "signature":shown["signature"], "step":step, "event":action})
    assert register("end", "arrived").status_code == 409
    register("start", "departed").raise_for_status()
    assert register("overnight", "departed").status_code == 409
    place(hotel, 1, 44, "São João Guest House").raise_for_status()
    assert listing()["route_review"]
    register("overnight", "arrived").raise_for_status()
    place(hotel, 2, 45, "São João Guest House").raise_for_status()
    # This place occurs only at the overnight stop, whose arrival froze its location.
    assert not listing()["route_review"] and not view(admin)["needs_review"]
    # The office is also the pending final stop. Only that change needs a review.
    place(office, 3, 45, "Sede Âncora").raise_for_status()
    shown = view(admin)
    assert shown["needs_review"] and len(shown["changes"]) == 1
    assert "Sede Âncora" in shown["changes"][0]
    client.put(url + "/route/review", headers=admin, json={
        key: shown[key] for key in ("revision", "signature", "receipt")}).raise_for_status()
    assert not listing()["route_review"]
    register("overnight", "departed").raise_for_status()
    assert view(tech)["history"]["overnight"]["point"]["latitude"] == 44
    for item in listing()["items"]:
        client.put(url+"/items/"+item["id"]+"/invalid", headers=tech, json={
            "revision":listing()["revision"], "note":"Indisponível · field check"}).raise_for_status()
    register("end", "arrived").raise_for_status()
    closed = view(admin)
    assert closed["closed"] and closed["history"]["end"]["arrived"]
    place(office, 4, 46, "Sede Âncora").raise_for_status()
    assert view(admin)["points"] == closed["points"]
    assert not listing()["route_review"]
    exercise_event_corrections(client, admin, tech, uid, url, closed, listing, app)


def exercise_event_corrections(client, admin, tech, uid, url, closed, listing, app):
    """Correct an existing technician route through the same endpoints used by the app."""
    from sqlalchemy import select
    from app.models import RemovedRouteHistory

    def payload(step, event, at, reason="Correção · Âncora / field log"):
        return {"request_id": str(uuid4()), "revision": listing()["revision"],
                "step": step, "event": event, "at": at, "reason": reason}

    def send(body, auth=admin):
        return client.put(url + "/route/correction", headers=auth, json=body)

    def view():
        response = client.get(url + "/route", headers=tech)
        response.raise_for_status()
        return response.json()

    old = closed["history"]["start"]["departed"]
    stamp = datetime.fromisoformat(old).astimezone(rp.LISBON)
    earlier = (stamp - timedelta(minutes=35)).isoformat(timespec="seconds")
    edit = payload("start", "departed", earlier)
    assert send(edit, tech).status_code == 403
    assert send({**edit, "reason":" \t "}).status_code == 422
    assert send({**edit, "at":(stamp + timedelta(days=1)).isoformat(timespec="seconds")}).status_code == 422
    _, second_admin = account(client, admin, "dispatch", role="admin")
    stale = {**edit, "request_id":str(uuid4()), "reason":"Outra correção"}
    send(edit).raise_for_status()
    send(edit).raise_for_status()
    assert send(stale, second_admin).status_code == 409
    assert send({**edit, "reason":"Outro motivo"}).status_code == 409
    result = view()
    assert result["closed"] and not result["allow_correction"]
    change, = result["corrections"]
    assert change["original"] == old == change["before"]
    assert change["original_by"] == uid and change["original_name"] == "rotas"
    assert change["actor"] != uid and change["actor_name"] and change["recorded_local"]
    assert change["point"] == closed["points"]["start"] and change["reason"] == edit["reason"]
    assert datetime.fromisoformat(change["after"]) == datetime.fromisoformat(earlier)
    assert result["history"]["start"]["departed"] == change["after"]
    earlier_again = (stamp - timedelta(minutes=45)).isoformat(timespec="seconds")
    send(payload("start", "departed", earlier_again), second_admin).raise_for_status()
    latest = view()["corrections"][-1]
    assert latest["original"] == old and latest["before"] == change["after"] and latest["actor_name"] == "dispatch"
    item = next(step for step in closed["plan"]["steps"] if step["kind"] == "item")
    assert send(payload(item["id"], "departed", None)).status_code == 422
    assert send(payload("overnight", "arrived", None)).status_code == 409
    assert send(payload("overnight", "departed", earlier)).status_code == 422
    original_arrival = closed["history"]["end"]["arrived"]
    withdraw = payload("end", "arrived", None, "A equipa marcou a chegada antes do regresso.")
    send(withdraw).raise_for_status()
    opened = view()
    assert not opened["closed"] and "end" not in opened["history"] and listing()["completed"]
    assert opened["corrections"][-1]["original"] == original_arrival
    assert opened["corrections"][-1]["after"] is None
    restore_time = datetime.fromisoformat(original_arrival).astimezone(rp.LISBON).isoformat()
    send(payload("end", "arrived", restore_time)).raise_for_status()
    restored = view()
    assert restored["closed"] and restored["points"]["end"] == closed["points"]["end"]
    assert restored["history"]["end"]["arrived_original"] == original_arrival
    assert restored["history"]["end"]["arrived"] == original_arrival
    send(payload("end", "arrived", None)).raise_for_status()
    # Two dispatchers see the same effective time. Exactly one correction can become effective.
    from concurrent.futures import ThreadPoolExecutor
    writes = [(payload("start", "departed", (stamp - timedelta(minutes=m)).isoformat(timespec="seconds")), auth)
              for m, auth in ((47, admin), (50, second_admin))]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda args: send(*args).status_code, writes))
    assert sorted(results) == [200, 409]
    open_view = view()
    corrected = open_view["corrections"][-1]
    assert corrected["actor"] in {change["actor"], latest["actor"]}
    assert open_view["rows"][0]["departed"] == corrected["after_local"]
    removal = client.request("DELETE", url + "/route", headers=admin, json={"revision":listing()["revision"]})
    removal.raise_for_status()
    with app.state.factory() as db:
        archives = db.scalars(select(RemovedRouteHistory).where(RemovedRouteHistory.order_id == url.rsplit("/", 1)[1]))
        archive = next(r.snapshot for r in archives if r.snapshot.get("corrections"))
        assert archive["corrections"][0]["original"] == old and len(archive["corrections"]) == 6


def test_correction_in_lisbon_clock_change():
    from app.route_corrections import corrected_instant
    for wall in ("2024-03-31T01:15", "2024-10-27T01:15", "2024-02-31T10:00"):
        with pytest.raises(rp.HTTPException):
            corrected_instant(wall)
    assert corrected_instant("2024-10-27T01:15+01:00") == "2024-10-27T00:15:00+00:00"
    assert corrected_instant("2024-10-27T01:15+00:00") == "2024-10-27T01:15:00+00:00"


@pytest.mark.parametrize("seconds,expected", [("119.999",0),("120",120)])
def test_two_minute_limit_and_local_midnight(monkeypatch, seconds, expected):
    ids = [str(uuid4()) for _ in range(2)]
    route = rp.Itinerary(steps=[rp.Step(kind="start",id="start",place=ids[0]),
                                rp.Step(kind="end",id="end",place=ids[1])])
    request = rp.ForecastRequest(revision=0,start="2030-07-01",due="2030-07-02",
        start_time="23:58",due_time="00:00",targets=[uuid4()],route=route)
    points = {"start":{"name":"Sede","latitude":40,"longitude":-8}, "end":{"name":"Hotel","latitude":41,"longitude":-8}}
    monkeypatch.setattr(rp,"google_duration",lambda *args: Decimal(seconds))
    result = rp.forecast(request, route.model_dump(mode="json"),points,{},datetime(2030,7,1,tzinfo=timezone.utc))
    assert result["traffic_provider"] == "google"
    assert result["rows"][-1]["seconds"] == expected
    assert result["conflict"] == bool(expected)

    points["end"] = dict(points["start"], name="Segundo ID no mesmo local")
    local = rp.forecast(request, route.model_dump(mode="json"), points, {}, datetime(2030, 7, 1, tzinfo=timezone.utc))
    assert local["traffic_provider"] == "" and local["rows"][-1]["seconds"] == 0


def test_shared_place_invalidation_is_independent_and_survives_provider_failure(setup, monkeypatch):
    client, admin, contract, app = setup
    tech, _ = account(client, admin, "field")
    upload(client, admin, contract["id"], True, xlsx(("PT-A", "PT-B", "PT-C", "PT-D"))).raise_for_status()
    targets = [row["target"] for row in client.get("/api/work-order-candidates", headers=admin).json()]
    with app.state.factory.begin() as db:
        for target in targets:
            charger = db.get(Charger, target)
            charger.details = {**charger.details, "latitude":39, "longitude":-8}
    shared, other = str(uuid4()), str(uuid4())
    def location(pid, revision, address):
        response = client.put("/api/route-places/"+pid, headers=admin, json={
            "revision":revision, "kind":"office", "name":"Sede de Âncora", "address":address,
            "latitude":40, "longitude":-8, "description":"Field office"})
        response.raise_for_status()
    location(shared, 0, "Estação Norte")
    location(other, 0, "Estação Sul")
    tomorrow = datetime.now(rp.LISBON).date() + timedelta(days=1)
    monkeypatch.setattr(rp, "google_duration", lambda *args: Decimal("300"))
    orders = []
    for pid, target in zip([shared,shared,other], targets):
        oid = str(uuid4())
        url = "/api/work-orders/"+oid
        route = {"steps":[{"id":"start","place":pid,"kind":"start"},{"id":target,"kind":"item"},
                          {"id":"end","place":pid,"kind":"end"}]}
        body = {"id":oid,"revision":0,"targets":[target],"technicians":[tech],"start":str(tomorrow),
                "due":str(tomorrow+timedelta(days=2)),"start_time":"09:00","due_time":"19:00"}
        preview = client.post(url+"/route/preview", headers=admin, json={**body,"route":route})
        preview.raise_for_status()
        client.put(url,headers=admin,json={**body,"route":route,"preview":preview.json()["preview"]}).raise_for_status()
        orders.append((url,body))
    def pending():
        return {o["id"] for o in client.get("/api/work-orders",headers=admin).json()["orders"] if o["route_review"]}
    def acknowledge(url):
        result = client.get(url+"/route",headers=admin).json()
        client.put(url+"/route/review",headers=admin,json={key:result[key] for key in ("receipt","revision","signature")}).raise_for_status()
        return result
    (first, original), (second, another), _ = orders
    location(shared, 1, "Praça Nova")
    assert pending() == {original["id"],another["id"]}
    acknowledge(first)
    assert pending() == {another["id"]}
    with monkeypatch.context() as disabled:
        def unavailable(*args):
            raise rp.HTTPException(503,"Serviço indisponível.")
        disabled.setattr(rp, "google_duration", unavailable)
        failed = client.get(second+"/route",headers=admin).json()
        assert failed["needs_review"] and "receipt" not in failed and "Sede de Âncora" in failed["error"]
    acknowledge(second)
    assert not pending()
    for field, value in (("start_time","10:15"), ("due_time","20:30"),
                         ("start",str(tomorrow+timedelta(days=1))), ("due",str(tomorrow+timedelta(days=3)))):
        current = client.get(first+"/route",headers=admin).json()["order"]
        client.put(first,headers=admin,json={**current,field:value}).raise_for_status()
        assert pending() == {original["id"]}
        assert value in " ".join(acknowledge(first)["changes"])
    current = client.get(first+"/route", headers=admin).json()["order"]
    client.put(first, headers=admin, json={**current, "targets":[targets[3], targets[0]]}).raise_for_status()
    added = acknowledge(first)
    assert "PT-D" in " ".join(added["changes"])
    work = [step for step in added["plan"]["steps"] if step["kind"] == "item"]
    assert [step["id"] for step in work] == [targets[3], targets[0]] and work[0]["minutes"] == 120
    client.put(first, headers=admin, json={**added["order"], "targets":[targets[3]]}).raise_for_status()
    removed = acknowledge(first)
    assert "PT-A" in " ".join(removed["changes"])
    assert [step["id"] for step in removed["plan"]["steps"] if step["kind"] == "item"] == [targets[3]]

    # Cancellation can precede the administrator's next route review.
    changed = client.put(first, headers=admin, json={**removed["order"], "targets": [targets[0], targets[3]]})
    changed.raise_for_status()
    client.put(first + "/cancel", headers=admin, json={"revision": changed.json()["revision"]}).raise_for_status()
    archived = client.get(first + "/route", headers=admin).json()
    assert archived["closed"] and not archived["needs_review"]
    assert [row["id"] for row in archived["rows"] if row["kind"] == "item"] == [targets[0], targets[3]]


def test_result_before_route_review_freezes_current_visit_and_location(setup):
    client, admin, contract, app = setup
    member, field = account(client, admin, "turno")
    upload(client, admin, contract["id"], True, xlsx(("LIS-A", "LIS-B", "LIS-C"))).raise_for_status()
    removed, replacement, retained = [row["target"] for row in
                                      client.get("/api/work-order-candidates", headers=admin).json()]
    with app.state.factory.begin() as db:
        for target in (removed, replacement, retained):
            charger = db.get(Charger, target)
            charger.details = {**charger.details, "latitude": 39, "longitude": -8, "address": "Entrada antiga"}

    office, oid = str(uuid4()), str(uuid4())
    client.put("/api/route-places/" + office, headers=admin, json={
        "revision": 0, "kind": "office", "name": "Sede", "address": "Rua da Estação",
        "latitude": 39, "longitude": -8}).raise_for_status()
    url = "/api/work-orders/" + oid
    today = datetime.now(rp.LISBON).date()
    order = {"id": oid, "revision": 0, "start": str(today), "due": str(today + timedelta(days=1)),
             "technicians": [member], "targets": [removed, retained]}
    route = {"steps": [{"kind": "start", "id": "start", "place": office},
                       {"kind": "item", "id": removed}, {"kind": "item", "id": retained},
                       {"kind": "end", "id": "end", "place": office}]}
    preview = client.post(url + "/route/preview", headers=admin, json={**order, "route": route})
    preview.raise_for_status()
    saved = client.put(url, headers=admin, json={**order, "route": route, "preview": preview.json()["preview"]})
    saved.raise_for_status()
    client.put(url, headers=admin, json={**order, "revision": saved.json()["revision"],
                                        "targets": [replacement, retained]}).raise_for_status()

    def view():
        response = client.get(url + "/route", headers=field)
        response.raise_for_status()
        return response.json()

    def change_address(address):
        windows = {**admin, "X-Lem-Client-Platform": "windows"}
        stations = client.get("/api/stations", headers=windows).json()
        station = next(row for row in stations if row["external_id"] == "LIS-C")
        client.patch("/api/stations/" + station["id"], headers=windows, json={
            "base_updated": station["updated"], "fields": {"address": address}}).raise_for_status()

    revised_address = "Portão Âncora / New entrance"
    change_address(revised_address)
    displayed = view()
    assert displayed["needs_review"] and displayed["points"][retained]["address"] == revised_address
    for target in (replacement, retained):
        current, = client.get("/api/work-orders", headers=field).json()["orders"]
        visit = next(item for item in current["items"] if item["target"] == target)
        client.put(f"{url}/items/{visit['id']}/invalid", headers=field, json={
            "revision": current["revision"], "note": "Sem acesso / locked gate"}).raise_for_status()
        assert view()["history"][target]["state"] == "invalid"

    change_address("Mudança após a visita")
    final = view()
    assert final["completed"] and final["points"][retained]["address"] == revised_address
    client.put(url + "/route/event", headers=field, json={
        "revision": final["revision"], "signature": final["signature"],
        "step": "end", "event": "arrived"}).raise_for_status()
    archived = view()
    assert archived["closed"] and archived["points"][retained]["address"] == revised_address
    assert [row["id"] for row in archived["rows"] if row["kind"] == "item"] == [replacement, retained]


def test_reorder_only_changes_pending_ids_after_recorded_occurrences():
    from types import SimpleNamespace
    first, second, third = [str(uuid4()) for _ in range(3)]
    catalogue = str(uuid4())
    plan = rp.Itinerary(steps=[rp.Step(id="start",kind="start",place=catalogue),
        rp.Step(id=first,kind="item"),rp.Step(id="hotel",kind="visit",place=catalogue),
        rp.Step(id=second,kind="item"),rp.Step(id=third,kind="item"),rp.Step(id="end",kind="end",place=catalogue)]).model_dump(mode="json")
    history = {"start":{}, first:{}, "hotel":{}}
    items = [SimpleNamespace(target=k,state="closed" if k==first else "pending") for k in (third,first,second)]
    result = rp.reconcile(plan,items,history)
    assert [s["id"] for s in result["steps"]] == ["start",first,"hotel",third,second,"end"]
    rp.validate_steps(result, [third,first,second], history,plan)


def test_out_of_sequence_completion_preserves_remaining_journey(monkeypatch):
    office, pending, finished = (str(uuid4()) for _ in range(3))
    steps = [rp.Step(id="start", kind="start", place=office),
             rp.Step(id=pending, kind="item", minutes=90), rp.Step(id=finished, kind="item"),
             rp.Step(id="end", kind="end", place=office)]
    route = rp.Itinerary(steps=steps)
    request = rp.ForecastRequest(revision=3, start="2030-01-08", due="2030-01-08",
                                 start_time="08:00", due_time="10:15",
                                 targets=[pending, finished], route=route)
    points = {sid: {"id": sid, "name": label, "latitude": lat, "longitude": -8}
              for sid, label, lat in (("start", "Sede Âncora", 39), (pending, "Estação A", 40),
                                      (finished, "Station B", 41))}
    points["end"] = points["start"]
    history = {"start": {"departed": "2030-01-08T08:00:00+00:00"},
               finished: {"departed": "2030-01-08T08:50:00+00:00"}}
    legs = []

    def drive(origin, destination, departure):
        legs.append((origin[0], destination[0]))
        return Decimal("600")

    monkeypatch.setattr(rp, "google_duration", drive)
    now = datetime(2030, 1, 8, 9, tzinfo=timezone.utc)
    result = rp.forecast(request, route.model_dump(mode="json"), points, history, now)
    rows = {row["id"]: row for row in result["rows"]}
    assert list(rows) == ["start", pending, finished, "end"]
    assert legs == [(41, 40), (40, 39)]
    assert rows[finished]["departed"] == history[finished]["departed"]
    assert rows[pending]["arrived"] == "2030-01-08T09:10:05+00:00"
    assert rows["end"]["arrived"] == "2030-01-08T10:50:05+00:00"
    assert result["conflict"]


def test_continuous_work_across_midnight_uses_both_daily_totals():
    site, target = str(uuid4()), str(uuid4())
    route = rp.Itinerary(steps=[rp.Step(id="start",kind="start",place=site),rp.Step(id=target,kind="item",minutes=90),
                                rp.Step(id="end",kind="end",place=site)])
    request = rp.ForecastRequest(revision=0,start="2030-07-01",due="2030-07-02",start_time="23:30",targets=[target],route=route)
    point = {"id":site,"latitude":40,"longitude":-8,"name":"Sede"}
    result = rp.forecast(request,route.model_dump(mode="json"),{key:point for key in ("start",target,"end")},{},
                         datetime(2030,7,1,tzinfo=timezone.utc))
    assert result["crosses_midnight"]
    assert result["totals"]["2030-07-01"]["work"] == 1800
    assert result["totals"]["2030-07-02"]["work"] == 3600


def test_google_routes_request_uses_departure_and_only_needs_duration(monkeypatch):
    import json
    from io import BytesIO
    captured = []
    def endpoint(request, timeout):
        captured.append(request)
        return BytesIO(b'{"routes":[{"duration":"725.5s"}]}')
    monkeypatch.setenv("LEM_GOOGLE_ROUTES_KEY","local-test")
    monkeypatch.setattr(rp, "urlopen", endpoint)
    departure = rp.local_instant("2030-07-01","09:15")
    assert rp.google_duration((39,-8),(40,-7),departure) == Decimal("725.5")
    request = captured[0]
    assert request.full_url == "https://routes.googleapis.com/directions/v2:computeRoutes"
    assert request.get_method() == "POST" and request.get_header("X-goog-fieldmask") == "routes.duration"
    data = json.loads(request.data)
    assert data["departureTime"] == "2030-07-01T08:15:00+00:00"
    assert data["routingPreference"] == "TRAFFIC_AWARE" and data["travelMode"] == "DRIVE"
    assert data["origin"]["location"]["latLng"] == {"latitude":39,"longitude":-8}
    monkeypatch.delenv("LEM_GOOGLE_ROUTES_KEY")
    with pytest.raises(rp.HTTPException) as unavailable:
        rp.google_duration((39,-8),(40,-7),departure)
    assert unavailable.value.status_code == 503
