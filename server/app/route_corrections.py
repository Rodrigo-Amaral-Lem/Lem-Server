# SPDX-License-Identifier: GPL-3.0-only
"""Audited corrections of physical route events. All writes hold the catalogue lock."""
from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select

from . import route_planning as rp
from .models import RouteEventCorrection, User, now


class Correction(BaseModel):
    request_id: UUID
    revision: int = Field(ge=1)
    step: str = Field(min_length=1, max_length=64)
    event: Literal["arrived", "departed"]
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    # Null explicitly withdraws a confirmation. Otherwise require a Lisbon wall time.
    at: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?([+-]\d{2}:\d{2})?$")] | None


def corrected_instant(value):
    if value is None:
        return None
    try:
        local = datetime.fromisoformat(value)
        wall = local.replace(tzinfo=None)
        candidates = set()
        for fold in (0, 1):
            occurrence = wall.replace(tzinfo=rp.LISBON, fold=fold)
            utc = occurrence.astimezone(timezone.utc)
            if utc.astimezone(rp.LISBON).replace(tzinfo=None) == wall:
                if local.tzinfo is None or occurrence.utcoffset() == local.utcoffset():
                    candidates.add(utc)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "Indique uma data e hora válidas.") from exc
    if not candidates:
        raise HTTPException(422, "Esta hora ou este fuso não existe nessa data em Portugal continental.")
    if len(candidates) > 1:
        raise HTTPException(422, "Hora repetida na mudança de hora. Acrescente +01:00 ou +00:00.")
    instant = candidates.pop()
    if instant > datetime.now(timezone.utc):
        raise HTTPException(422, "A hora de uma passagem realizada não pode estar no futuro.")
    return instant.isoformat()


def journal(db, order_id):
    return [record.data for record in db.scalars(select(RouteEventCorrection)
            .where(RouteEventCorrection.order_id == order_id).order_by(RouteEventCorrection.revision))]


def display_journal(db, order_id):
    records = journal(db, order_id)
    user_ids = {row[key] for row in records for key in ("actor", "original_by")}
    names = dict(db.execute(select(User.id, User.name).where(User.id.in_(user_ids))).all()) if user_ids else {}
    result = []
    for row in records:
        local = {key + "_local": datetime.fromisoformat(row[key]).astimezone(rp.LISBON).isoformat()
                 for key in ("original", "before", "after", "recorded") if row[key]}
        result.append({**row, **local, "actor_name": names.get(row["actor"]) or row["actor"],
                       "original_name": names.get(row["original_by"]) or row["original_by"]})
    return result


def validate_sequence(route, step, event, new_at, current):
    if new_at is None:
        if event == "arrived" and current.get("departed"):
            raise HTTPException(409, "Anule primeiro a saída desta paragem.")
        return
    instant = datetime.fromisoformat(new_at)
    paired = current.get("departed" if event == "arrived" else "arrived")
    if event == "departed" and step["kind"] in ("visit", "night") and not paired:
        raise HTTPException(409, "Reponha primeiro a chegada desta paragem.")
    if paired:
        other = datetime.fromisoformat(paired)
        if (event == "arrived" and instant > other) or (event == "departed" and instant < other):
            raise HTTPException(422, "A chegada deve ocorrer antes da saída ou à mesma hora.")
    # Interventions may be reported out of order. Only compare physical passages with the endpoints.
    for stop in route.plan["steps"]:
        if stop["kind"] == "item" or stop["id"] == step["id"]:
            continue
        history = route.history.get(stop["id"], {})
        for key in ("arrived", "departed"):
            if not history.get(key):
                continue
            other = datetime.fromisoformat(history[key])
            if ((step["kind"] == "start" or stop["kind"] == "end") and instant > other
                    or (step["kind"] == "end" or stop["kind"] == "start") and instant < other):
                raise HTTPException(422, "Verifique a hora face à partida e à chegada final da rota.")


def apply(db, order, route, body, actor, audit):
    if not route:
        raise HTTPException(404, "Esta ordem está sem rota.")
    fingerprint = rp.digest([order.id, actor.id, body.model_dump(mode="json")])
    saved = db.get(RouteEventCorrection, str(body.request_id))
    if saved:
        if saved.fingerprint == fingerprint:
            return {"ok": True}
        raise HTTPException(409, "Este pedido já foi utilizado para outra correção.")
    if order.revision != body.revision:
        raise HTTPException(409, "A rota mudou. Atualize o histórico antes de corrigir.")
    step = next((s for s in route.plan["steps"] if s["id"] == body.step), None)
    if not step or step["kind"] == "item":
        raise HTTPException(422, "Escolha uma chegada ou saída registada pelo técnico.")
    event = body.event
    entry = dict(route.history.get(body.step, {}))
    before = entry.get(event)
    if before:
        original = entry.get(event + "_original", before)
        original_by = entry[event + "_by"]
        point = entry["point"]
    else:
        last = next((r for r in reversed(journal(db, order.id)) if r["step"] == body.step and r["event"] == event), None)
        if not last or last["after"] is not None or not body.at or last["point"]["id"] != step["place"]:
            raise HTTPException(409, "Não existe um registo para corrigir nesta paragem.")
        original, original_by, point = last["original"], last["original_by"], last["point"]
        if entry.get("point", point) != point:
            raise HTTPException(409, "Esta passagem já está associada a outra revisão do local.")
    after = corrected_instant(body.at)
    if before and after and datetime.fromisoformat(before) == datetime.fromisoformat(after):
        raise HTTPException(422, "A nova hora coincide com a hora em vigor.")
    validate_sequence(route, step, event, after, entry)
    if step["kind"] == "end" and after and not order.completed:
        raise HTTPException(409, "A ordem ainda tem intervenções por concluir.")
    order.revision += 1
    change = {"step": body.step, "event": event, "original": original, "original_by": original_by,
              "point": point, "before": before, "after": after, "reason": body.reason,
              "actor": actor.id, "recorded": now()}
    db.add(RouteEventCorrection(id=str(body.request_id), order_id=order.id, revision=order.revision,
                                fingerprint=fingerprint, data=change))
    if after:
        entry.update({event: after, event + "_original": original, event + "_by": original_by, "point": point})
    else:
        for key in (event, event + "_original", event + "_by"):
            entry.pop(key, None)
    updated = dict(route.history)
    if entry.get("arrived") or entry.get("departed"):
        updated[body.step] = entry
    else:
        updated.pop(body.step, None)
    route.history = updated
    if step["kind"] == "end":
        if after and not route.closed:
            points = rp.points_for(db, route.plan, rp.latest_places(db), updated, route.plan["points"])
            route.plan = {**route.plan, "points": points}
        route.closed = after
    audit(db, actor, "work-route.correct-" + event, order.id)
    db.commit()
    return {"ok": True}
