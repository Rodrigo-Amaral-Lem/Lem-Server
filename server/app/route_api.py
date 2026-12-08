# SPDX-License-Identifier: GPL-3.0-only
"""Mobile route forecasts, the reusable place catalogue and technician confirmations."""
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from fastapi import Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from . import route_planning as rp
from . import route_corrections
from . import tomtom_dev
from .models import RoutePlaceRevision, WorkAssignee, WorkOrder, WorkOrderCancellation, WorkRoute, now
from .stations import lock_catalogue
from .work_orders import intervention_references


class RouteRevision(BaseModel):
    revision: int = Field(ge=1)


class Seen(RouteRevision):
    signature: str = Field(max_length=64)


class VisitEvent(Seen):
    step: str = Field(max_length=64)
    event: Literal["arrived", "departed"]


class Reviewed(Seen):
    receipt: UUID


def register(app, db_dep, user_dep, admin, audit, order_for):
    @app.get("/api/route-places")
    def places(u=Depends(admin), db=Depends(db_dep)):
        return sorted(rp.latest_places(db).values(), key=lambda p: (p["name"].casefold(), p["id"]))

    @app.put("/api/route-places/{pid}")
    def edit_place(pid: UUID, body: rp.PlaceEdit, u=Depends(admin), db=Depends(db_dep)):
        lock_catalogue(db)
        pid = str(pid)
        old = rp.latest_places(db).get(pid)
        data = body.model_dump(exclude={"revision"})
        if old and all(old[key] == value for key, value in data.items()):
            return old
        version = old["revision"] if old else 0
        if version != body.revision:
            raise HTTPException(409, "O local mudou. Reveja os dados atuais.")
        changed = not old or any(data[k] != old[k] for k in ("latitude", "longitude", "address"))
        data["location_revision"] = version + 1 if changed else old["location_revision"]
        db.add(RoutePlaceRevision(place_id=pid, revision=version + 1, data=data))
        audit(db, u, "route-place.save", pid)
        db.commit()
        return dict(data, id=pid, revision=version + 1)

    @app.post("/api/work-orders/{oid}/route/preview")
    def preview(oid: UUID, body: rp.ForecastRequest, u=Depends(admin), db=Depends(db_dep),
                x_lem_route_attribution: str = Header("")):
        key = str(oid)
        order, route = db.get(WorkOrder, key), db.get(WorkRoute, key)
        if (route and route.closed) or db.get(WorkOrderCancellation, key):
            raise HTTPException(409, "Esta rota terminou.")
        plan, points, _, fingerprint = rp.prepare(db, key, body, order, route)
        history = route.history if route else {}
        owner = u.id
        # Release the read transaction while the external provider calculates.
        db.rollback()
        result = rp.forecast(body, plan, points, history, datetime.now(timezone.utc),
                             tomtom=tomtom_dev.enabled(x_lem_route_attribution == "1"))
        if not result["conflict"]:
            result["preview"] = rp.issue_preview(db, owner, fingerprint)
        return result

    @app.get("/api/work-orders/{oid}/route")
    def view(oid: UUID, u=Depends(user_dep), db=Depends(db_dep), x_lem_route_attribution: str = Header("")):
        order = order_for(db, oid, u)
        route = db.get(WorkRoute, order.id)
        if not route:
            raise HTTPException(404, "Esta ordem está sem rota.")
        clock = rp.hours(db, order.id)
        places = rp.latest_places(db)
        historical = bool(route.closed or db.get(WorkOrderCancellation, order.id))
        plan = route.plan if historical else rp.reconcile(route.plan, order.items, route.history)
        signature = rp.order_signature(order, clock, route, places)
        body = rp.ForecastRequest(revision=order.revision, start=order.start, due=order.due,
                                  start_time=clock[0], due_time=clock[1], targets=[i.target for i in order.items],
                                  route=plan)
        actual = route.history
        local_history = {}
        for sid, event in actual.items():
            stamps = {key + "_local": datetime.fromisoformat(event[key]).astimezone(rp.LISBON).isoformat()
                      for key in ("arrived", "departed") if event.get(key)}
            local_history[sid] = {**event, **stamps}
        points = route.plan["points"] if historical else rp.points_for(db, plan, places, actual, route.plan["points"])
        data = {"plan": body.route.model_dump(mode="json"), "revision": order.revision, "signature": signature,
                "needs_review": not historical and signature != route.reviewed, "history": local_history,
                "points": points, "closed": historical}
        data["order"] = {"id": order.id, "revision": order.revision, "start": order.start, "due": order.due,
                         "start_time": clock[0], "due_time": clock[1], "targets": [i.target for i in order.items],
                         "technicians": list(db.scalars(select(WorkAssignee.user_id).where(WorkAssignee.order_id == order.id)))}
        references = intervention_references(db, order.items)
        data["items"] = [
            {"target": item.target, "external_id": item.external_id, "state": item.state,
             "kind": item.kind, "reference": references.get(item.contract_id), "contract": item.contract_name}
            for item in order.items
        ]
        data["allow_edit"] = not historical
        data["allow_correction"] = u.role == "admin"
        data["corrections"] = route_corrections.display_journal(db, order.id)
        data["completed"] = bool(order.completed)
        if data["needs_review"]:
            basis = rp.review_basis(order, clock, plan["steps"], rp.places_for_review(route, places))
            data["changes"] = rp.changes_since_review(route.plan.get("basis"), basis, places)
        admin_id = u.id if u.role == "admin" else None
        db.rollback()
        if historical:
            data["rows"] = []
            for step in plan["steps"]:
                key = step["id"]
                event = local_history.get(key, {})
                data["rows"].append({"id": key, "kind": step["kind"], "point": points[key],
                                     "arrived": event.get("arrived_local") or event.get("departed_local"),
                                     "departed": event.get("departed_local")})
            return data
        try:
            data.update(rp.forecast(body, plan, points, actual, datetime.now(timezone.utc),
                                    tomtom=tomtom_dev.enabled(x_lem_route_attribution == "1")))
            if data["needs_review"] and admin_id and not data["conflict"]:
                fingerprint = rp.digest(["review", str(oid), data["revision"], signature, points])
                data["receipt"] = rp.issue_preview(db, admin_id, fingerprint)
        except HTTPException as error:
            data["error"] = error.detail
        return data

    @app.put("/api/work-orders/{oid}/route/review")
    def review(oid: UUID, body: Reviewed, u=Depends(admin), db=Depends(db_dep)):
        lock_catalogue(db)
        order = order_for(db, oid, u)
        route = db.get(WorkRoute, order.id)
        if not route or route.closed or db.get(WorkOrderCancellation, order.id):
            raise HTTPException(409, "A rota já não está em planeamento.")
        places = rp.latest_places(db)
        clock = rp.hours(db, order.id)
        signature = rp.order_signature(order, clock, route, places)
        if order.revision != body.revision or body.signature != signature:
            raise HTTPException(409, "A rota mudou durante a revisão. Volte a abri-la.")
        plan = rp.reconcile(route.plan, order.items, route.history)
        points = rp.points_for(db, plan, places, route.history, route.plan["points"])
        rp.require_preview(db, body.receipt, u.id, rp.digest(["review", str(oid), order.revision, signature, points]))
        basis = rp.review_basis(order, clock, plan["steps"], rp.places_for_review(route, places))
        route.plan = {**plan, "points": points, "basis": basis}
        # A recorded stop can predate this review and use a newer snapshot than
        # the previous plan. Acknowledge the exact snapshots now being stored.
        route.reviewed = rp.order_signature(order, clock, route, places)
        db.commit()
        return {"ok": True}

    @app.delete("/api/work-orders/{oid}/route")
    def remove(oid: UUID, body: RouteRevision, u=Depends(admin), db=Depends(db_dep)):
        lock_catalogue(db)
        order = order_for(db, oid, u)
        route = db.get(WorkRoute, order.id)
        if not route:
            return {"ok": True}
        if order.revision != body.revision or route.closed or db.get(WorkOrderCancellation, order.id):
            raise HTTPException(409, "A rota mudou ou terminou.")
        corrections = route_corrections.journal(db, order.id)
        if route.history or corrections:
            from .models import RemovedRouteHistory
            from uuid import uuid4
            db.add(RemovedRouteHistory(id=str(uuid4()), order_id=order.id,
                                       snapshot={"plan": route.plan, "history": route.history, "corrections": corrections},
                                       removed=now()))
        db.delete(route)
        order.revision += 1
        audit(db, u, "work-route.remove", order.id)
        db.commit()
        return {"ok": True}

    @app.put("/api/work-orders/{oid}/route/correction")
    def correct(oid: UUID, body: route_corrections.Correction, u=Depends(admin), db=Depends(db_dep)):
        lock_catalogue(db)
        order = order_for(db, oid, u)
        return route_corrections.apply(db, order, db.get(WorkRoute, order.id), body, u, audit)

    @app.put("/api/work-orders/{oid}/route/event")
    def event(oid: UUID, body: VisitEvent, u=Depends(user_dep), db=Depends(db_dep)):
        lock_catalogue(db)
        order = order_for(db, oid, u)
        if not db.get(WorkAssignee, (order.id, u.id)):
            raise HTTPException(403, "Apenas um técnico atribuído pode registar a passagem.")
        route = db.get(WorkRoute, order.id)
        if not route or db.get(WorkOrderCancellation, order.id):
            raise HTTPException(409, "A rota está indisponível.")
        step = next((s for s in route.plan["steps"] if s["id"] == body.step), None)
        if not step or step["kind"] == "item":
            raise HTTPException(422, "Escolha uma paragem da rota.")
        past = route.history.get(body.step, {})
        if body.event in past:
            return {"ok": True}
        places = rp.latest_places(db)
        clock = rp.hours(db, order.id)
        if route.closed or order.revision != body.revision or body.signature != rp.order_signature(order, clock, route, places):
            raise HTTPException(409, "Atualize a rota antes de registar a passagem.")
        if datetime.now(timezone.utc) < rp.local_instant(order.start, clock[0]):
            raise HTTPException(409, "A ordem de trabalho ainda não começou.")
        kind = step["kind"]
        if ((kind == "end" and (body.event != "arrived" or not order.completed))
                or (kind == "start" and body.event != "departed")
                or (kind in ("night", "visit") and body.event == "departed" and "arrived" not in past)):
            raise HTTPException(409, "Verifique a etapa e a sequência de chegada e saída.")
        stamp = now()
        point = past.get("point") or rp.place_point(places[step["place"]])
        route.history = {**route.history, body.step: {**past, "point": point, body.event: stamp, body.event + "_by": u.id}}
        if kind == "end":
            route.closed = stamp
            snapshots = rp.points_for(db, route.plan, places, route.history, route.plan["points"])
            route.plan = {**route.plan, "points": snapshots}
        order.revision += 1
        audit(db, u, "work-route." + body.event, order.id)
        db.commit()
        return {"ok": True}
