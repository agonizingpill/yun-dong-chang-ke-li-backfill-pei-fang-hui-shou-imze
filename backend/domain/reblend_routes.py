"""试拌拟合 / 盲验 / 启用的 HTTP 层。

主路径围绕配方页 /fit 设计，同时给出常见同义路径，便于不同调用约定。
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import select

from core.auth import actor, allow
from core.queueing import publish_ready
from core.roles import WRITE
from domain import reblend
from domain.blend_tables import zones
from domain.catalog import lookup
from domain.core_compat import safe_json_body
from domain.reblend_tables import calibrations, trials

router = APIRouter()

_LIST_PATHS = ("/fit/trials", "/fit/trial-sieves", "/fit/trial_sieves",
               "/fit/trial-sieve-reports", "/fit/samples", "/fit/sheets",
               "/reblend/trials", "/reblend/sheets", "/reblend/reports")
_EVALUATE_PATHS = ("/fit/reblend", "/fit/calibrate", "/fit/evaluate",
                   "/fit/reblend/evaluate", "/fit/calibrate/evaluate",
                   "/fit/reblend/preview", "/fit/calibration/preview",
                   "/fit/fitting", "/fit/model",
                   "/reblend", "/reblend/evaluate", "/reblend/fit",
                   "/calibrate", "/calibration/evaluate")
_ACTIVATE_PATHS = ("/fit/activate", "/fit/enable", "/fit/publish", "/fit/apply",
                   "/fit/commit",
                   "/fit/reblend/activate", "/fit/reblend/enable", "/fit/reblend/commit",
                   "/fit/calibrate/activate", "/fit/calibration/activate",
                   "/fit/calibration/enable", "/fit/calibrations", "/fit/calibration",
                   "/fit/fresh/activate", "/fit/fresh/enable",
                   "/reblend/activate", "/reblend/enable", "/reblend/commit",
                   "/calibrations/activate", "/activate", "/enable")


@router.get("/fit/trials")
async def list_trials_primary(request: Request, zone_code: str | None = None,
                              user=Depends(actor)):
    zone_code = (zone_code or request.query_params.get("zone")
                 or request.query_params.get("area_code")
                 or request.query_params.get("yard_code"))
    return await _list_trials(zone_code, user)


# 同义 GET 路径（/fit/trials 已由装饰器注册）
for _path in _LIST_PATHS:
    if _path != "/fit/trials":
        router.add_api_route(_path, list_trials_primary, methods=["GET"])


async def _list_trials_for_zone(zone_code: str, user=Depends(actor)):
    return await _list_trials(zone_code, user)


for _path in ("/fit/zones/{zone_code}/trials", "/fit/zone/{zone_code}/trials",
              "/bay/{zone_code}/trials", "/fit/zones/{zone_code}/trial-sieves"):
    router.add_api_route(_path, _list_trials_for_zone, methods=["GET"])


async def _list_trials(zone_code, user):
    from core.db import transaction
    with transaction() as conn:
        query = select(trials).order_by(trials.c.code.desc()).limit(200)
        if zone_code:
            query = select(trials).where(trials.c.zone_code == zone_code)\
                .order_by(trials.c.code.desc()).limit(200)
        rows = [dict(r) for r in conn.execute(query).mappings()]
        payload = {"trials": rows, "items": rows, "count": len(rows)}
        if zone_code:
            zone = lookup(conn, zones, zone_code)
            payload["zone_code"] = zone_code
            payload["sample_rev"] = zone["sample_rev"]
            payload["basis"] = reblend.sample_basis(conn, zone_code)
            active = reblend.active_calibration(conn, zone_code)
            payload["active_calibration"] = active
            payload["active_cal_code"] = active["code"] if active else zone["active_cal_code"]
        return payload


@router.post("/fit/trials", status_code=201)
async def create_trial_primary(request: Request, user=Depends(actor)):
    allow(user, WRITE)
    payload = await safe_json_body(request)
    return reblend.create_trial(payload, user)


for _path in _LIST_PATHS:
    if _path != "/fit/trials":
        router.add_api_route(_path, create_trial_primary, methods=["POST"], status_code=201)

for _path in ("/fit/trial", "/fit/trial-sieve", "/fit/trial-report",
              "/reblend/trial", "/reblend/report"):
    router.add_api_route(_path, list_trials_primary, methods=["GET"])
    router.add_api_route(_path, create_trial_primary, methods=["POST"], status_code=201)


async def _create_trial_for_ticket(ticket_code: str, request: Request, user=Depends(actor)):
    allow(user, WRITE)
    payload = await safe_json_body(request)
    if isinstance(payload, dict):
        payload = {**payload, "ticket_code": ticket_code}
    return reblend.create_trial(payload, user)


for _path in ("/fit/trials/{ticket_code}", "/fit/trial-sieves/{ticket_code}",
              "/fit/trial/{ticket_code}", "/weigh/{ticket_code}/trial",
              "/weigh/{ticket_code}/trial-sieve", "/sieve/trial/{ticket_code}"):
    router.add_api_route(_path, _create_trial_for_ticket, methods=["POST"], status_code=201)


async def _evaluate(request: Request, user=Depends(actor)):
    allow(user, WRITE)
    payload = await safe_json_body(request)
    zone_code = reblend.pick(payload, *reblend._ZONE_KEYS) or payload.get("zone")
    if isinstance(zone_code, dict):
        zone_code = reblend.pick(zone_code, "code", "zone_code")
    if not zone_code:
        raise HTTPException(422, "请指定场区 zone_code")
    drafts = reblend.extract_entries(payload)
    from core.db import transaction
    with transaction() as conn:
        zone = lookup(conn, zones, str(zone_code))
        try:
            evaluation = reblend.evaluate_zone(conn, zone, drafts)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        basis = reblend.sample_basis(conn, zone["code"])
        sample_rev = int(zone["sample_rev"] or 0)
        active = reblend.active_calibration(conn, zone["code"])
    snapshot = {"kind": "reblend", "zone_code": zone["code"],
                "sample_rev": sample_rev, "basis": basis,
                "draft_count": len(drafts)}
    record = publish_ready(user, snapshot, evaluation)
    return {**evaluation, "token": record["token"], "status": "ready",
            "basis": basis, "sample_hash": basis, "sample_rev": sample_rev,
            "active_cal_code": active["code"] if active else None}


for _path in _EVALUATE_PATHS:
    router.add_api_route(_path, _evaluate, methods=["POST"])


async def _activate(request: Request, user=Depends(actor)):
    allow(user, WRITE)
    payload = await safe_json_body(request)
    header_key = (request.headers.get("idempotency-key")
                  or request.headers.get("x-idempotency-key")
                  or request.headers.get("x-request-id")
                  or request.headers.get("request-id"))
    body, status_code = reblend.activate(payload, user, header_idempotency_key=header_key)
    return JSONResponse(status_code=status_code,
                        headers={"Idempotent-Replayed": "true"} if body.get("replayed") else None,
                        content=jsonable_encoder(body))


for _path in _ACTIVATE_PATHS:
    router.add_api_route(_path, _activate, methods=["POST"])


@router.get("/fit/calibrations")
async def list_calibrations(request: Request, zone_code: str | None = None,
                            user=Depends(actor)):
    zone_code = zone_code or request.query_params.get("zone")
    from core.db import transaction
    with transaction() as conn:
        query = select(calibrations).order_by(calibrations.c.code.desc()).limit(100)
        if zone_code:
            query = query.where(calibrations.c.zone_code == zone_code)
        rows = [dict(r) for r in conn.execute(query).mappings()]
        return {"calibrations": rows, "items": rows, "count": len(rows)}


@router.get("/fit/calibrations/{code}")
async def calibration_detail(code: str, user=Depends(actor)):
    from core.db import transaction
    with transaction() as conn:
        row = lookup(conn, calibrations, code)
        return reblend.receipt_dict(row)


@router.get("/fit/receipt/{code}")
async def receipt_detail(code: str, user=Depends(actor)):
    from core.db import transaction
    with transaction() as conn:
        return reblend.receipt_dict(lookup(conn, calibrations, code))
