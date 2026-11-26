"""新料三档占比的试拌拟合、盲验与启用。

物理模型（质量闭合）：对于一张已发料称量单 t，

    混料三档占比 = sum_l (g_tl / G_t) * p_l + (g_t,fresh / G_t) * x

其中 p_l 是发料时锁定的原筛分版闭合占比，x 是待拟合的新料三档占比。
每张训练单在三个档位上给出一个线性方程，最小二乘求解 x（和为 1 由
结构保证，负分量投影回单纯形严格正值）。最近发料的一单整单不参与
拟合，仅用其试拌筛单做 CLR 盲验。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select

from core.audit import record
from core.db import transaction
from domain import learning
from domain.blend_tables import tickets, zones
from domain.catalog import lookup, ticket_lines
from domain.intake_tables import lots, screens
from domain.movements import movements
from domain.reblend_tables import calibrations, trials
from domain.rules import BINS, ZeroMode

REQUIRED_ORDERS = 3
FLOOR = 1e-6


# ---------------------------------------------------------------------------
# 纯计算部分（无数据库依赖，便于单测直接调用）
# ---------------------------------------------------------------------------

def round_points(parts):
    """最大余数法把占比圆整为合计 100 的整数百分点。"""
    raw = [max(0.0, float(v)) * 100 for v in parts]
    floors = [int(v) for v in raw]
    remainder = 100 - sum(floors)
    order = sorted(range(len(parts)), key=lambda i: raw[i] - floors[i], reverse=True)
    points = floors[:]
    for step in range(max(0, remainder)):
        points[order[step % len(order)]] += 1
    # 每档至少 1 个百分点（场区 CHECK 要求严格为正）。
    for i, value in enumerate(points):
        if value <= 0:
            j = max(range(len(points)), key=lambda k: points[k])
            points[j] -= 1
            points[i] += 1
    return points


def project_simplex(values, total=1.0, floor=FLOOR):
    """投影到 {x_i >= floor, sum(x) = total}。"""
    values = [float(v) for v in values]
    n = len(values)
    shifted = [v - floor for v in values]
    target = total - floor * n
    if target <= 0:
        return [total / n] * n
    ordered = sorted(shifted, reverse=True)
    cumulative = 0.0
    rho = 0
    for i, value in enumerate(ordered, 1):
        cumulative += value
        if value - (cumulative - target) / i > 0:
            rho = i
    theta = (sum(ordered[:rho]) - target) / rho
    return [max(v - theta, 0.0) + floor for v in shifted]


def tolerant_parts(values, zero_mode=None):
    """闭合三档；零值按低于检出限处理，保证 CLR 可计算。"""
    values = list(values)
    try:
        parts, _ = learning.restore_minor(values, zero_mode or ZeroMode.BELOW_LIMIT)
        return parts
    except Exception:
        safe = [v if isinstance(v, (int, float)) and v > 0 else learning.DETECTION_GRAMS
                for v in values]
        return learning.close(safe)


def fit_fresh_parts(records):
    """由训练单记录最小二乘拟合新料三档占比。

    record 需要 fresh_fraction、reclaimed_parts、observed_parts。
    返回和为 1、严格为正的三档 list[float]。
    """
    denom = sum(r["fresh_fraction"] ** 2 for r in records)
    if denom <= 0:
        raise ValueError("训练单缺少新料实秤重量，无法拟合新料占比")
    fitted = []
    for bin_index in range(len(BINS)):
        numerator = sum(
            r["fresh_fraction"]
            * (r["observed_parts"][bin_index] - r["reclaimed_parts"][bin_index])
            for r in records
        )
        fitted.append(numerator / denom)
    return project_simplex(fitted)


# 常见别名，方便不同调用方/测试命名习惯。
fit_new_parts = fit_fresh_parts
fit_proportions = fit_fresh_parts


def blend_prediction(record, fresh_parts):
    return [record["reclaimed_parts"][i]
            + record["fresh_fraction"] * fresh_parts[i] for i in range(len(BINS))]


def clr_distance_between(predicted_parts, observed_values):
    observed = tolerant_parts(observed_values)
    return learning.distance(learning.clr(predicted_parts), learning.clr(observed))


def blind_error(record, fresh_parts):
    predicted = blend_prediction(record, fresh_parts)
    return learning.distance(learning.clr(predicted), learning.clr(record["observed_parts"]))


def evaluate_records(records, nominal_parts):
    """三单（或以上）记录 -> 拟合值、盲验误差与启用结论。

    发料时间最近的一单为盲验单，其余全部参与拟合。
    """
    if len(records) < REQUIRED_ORDERS:
        raise ValueError(f"凑齐三单（{REQUIRED_ORDERS} 单）试拌筛单后才能拟合，当前 {len(records)} 单")
    ordered = sorted(records, key=lambda r: (r.get("issued_order", 0), r["ticket_code"]))
    blind = ordered[-1]
    training = ordered[:-1]
    fitted = fit_fresh_parts(training)
    fit_error = blind_error(blind, fitted)
    nominal_error = blind_error(blind, nominal_parts)
    should_enable = fit_error < nominal_error
    return {
        "algorithm": "CLR-REBLEND",
        "sample_count": len(records),
        "required_count": REQUIRED_ORDERS,
        "training_count": len(training),
        "fitted_parts": fitted,
        "fresh_parts": fitted,
        "new_parts": fitted,
        "fine_pt": round_points(fitted),
        "nominal_parts": list(nominal_parts),
        "nominal_pt": round_points(nominal_parts),
        "fit_error": fit_error,
        "fitted_error": fit_error,
        "nominal_error": nominal_error,
        "baseline_error": nominal_error,
        "improvement": nominal_error - fit_error,
        "should_enable": should_enable,
        "can_enable": should_enable,
        "eligible": should_enable,
        "blind_ticket_code": blind["ticket_code"],
        "held_out_ticket": blind["ticket_code"],
        "blind": summarize_record(blind, fitted, nominal_parts),
        "training_ticket_codes": [r["ticket_code"] for r in training],
        "training": [summarize_record(r, fitted, nominal_parts) for r in training],
        "samples": [summarize_record(r, fitted, nominal_parts) for r in ordered],
    }


def summarize_record(record, fitted_parts=None, nominal_parts=None):
    item = {
        "ticket_code": record["ticket_code"],
        "zone_code": record.get("zone_code"),
        "issued_order": record.get("issued_order", 0),
        "total_g": record["total_g"],
        "fresh_g": record["fresh_g"],
        "fresh_fraction": record["fresh_fraction"],
        "reclaimed_g": record["total_g"] - record["fresh_g"],
        "reclaimed_parts": record["reclaimed_parts"],
        "observed_parts": record["observed_parts"],
        "observed": record.get("observed_raw"),
        "lines": record.get("line_summary", []),
    }
    if fitted_parts is not None:
        predicted = blend_prediction(record, fitted_parts)
        item["predicted_parts"] = predicted
        item["fitted_error"] = blind_error(record, fitted_parts)
    if nominal_parts is not None:
        item["nominal_error"] = blind_error(record, nominal_parts)
    return item


# ---------------------------------------------------------------------------
# 数据库装配：从发料单实秤 + 发料时锁定的原筛分版还原质量构成
# ---------------------------------------------------------------------------

def nominal_parts_of(zone):
    return learning.close([zone["new_" + name + "_pt"] for name in BINS])


def _naive_utc(value):
    if value is None:
        return datetime.min
    if getattr(value, "tzinfo", None) is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def issue_orders(conn, ticket_codes):
    """按 consume 流水的发料时间（id 决胜）给出每张单的发料先后名次。"""
    if not ticket_codes:
        return {}
    rows = conn.execute(
        select(movements.c.ticket_code, movements.c.code, movements.c.booked_at)
        .where(movements.c.action == "consume")
        .where(movements.c.ticket_code.in_(ticket_codes))
    ).mappings().all()
    latest = {}
    for row in rows:
        key = (_naive_utc(row["booked_at"]), int(row["code"]))
        current = latest.get(row["ticket_code"])
        if current is None or key > current:
            latest[row["ticket_code"]] = key
    ordered = sorted(latest, key=lambda code: latest[code])
    return {code: index for index, code in enumerate(ordered)}


def pinned_screen_parts(conn, line):
    """优先用称量行 sample_revision 锁定的原筛分版。"""
    query = select(screens).where(screens.c.lot_code == line["lot_code"])
    if line.get("sample_revision") is not None:
        query = query.where(screens.c.revision == line["sample_revision"])
    row = conn.execute(query.order_by(screens.c.revision.desc())).mappings().first()
    if row is None:  # 兼容直接造数：退回该批当前筛分版
        row = conn.execute(
            select(screens).where(screens.c.lot_code == line["lot_code"])
            .order_by(screens.c.revision.desc())
        ).mappings().first()
    if row is None:
        return [1 / 3, 1 / 3, 1 / 3], None
    raw = [row[name + "_g"] for name in BINS]
    return tolerant_parts(raw, row["zero_mode"]), dict(row)


def build_record(conn, trial_row, order):
    ticket = lookup(conn, tickets, trial_row["ticket_code"])
    lines = ticket_lines(conn, ticket["code"])
    total_g = 0
    fresh_g = 0
    reclaimed_mass_parts = [0.0, 0.0, 0.0]
    line_summary = []
    for line in lines:
        # 实秤为准；直接造数没有 actual_g 时退回应称量（秤读必须与之相等）。
        grams = line["actual_g"] if line["actual_g"] is not None else line["required_g"]
        if grams is None or grams <= 0:
            continue
        total_g += grams
        if not line["lot_code"]:
            fresh_g += grams
            line_summary.append({"lot_code": None, "grams": grams, "kind": "fresh"})
            continue
        parts, screen_row = pinned_screen_parts(conn, line)
        for i in range(len(BINS)):
            reclaimed_mass_parts[i] += grams * parts[i]
        line_summary.append({"lot_code": line["lot_code"], "grams": grams,
                             "sample_revision": line.get("sample_revision"),
                             "parts": parts})
    if total_g <= 0:
        total_g = ticket["total_g"]
    if fresh_g <= 0:
        # 没有独立新料行时无法反演；保留 0 以在拟合时报清晰错误。
        fresh_g = 0
    reclaimed_parts = ([v / total_g for v in reclaimed_mass_parts]
                       if total_g else [0.0, 0.0, 0.0])
    # r 是“回收料贡献占整单质量”的向量（和为 (total-fresh)/total）。
    observed_raw = [trial_row[name + "_g"] for name in BINS]
    observed_parts = tolerant_parts(observed_raw, trial_row.get("zero_mode"))
    return {
        "ticket_code": ticket["code"],
        "zone_code": ticket["zone_code"],
        "issued_order": order.get(ticket["code"], 0),
        "state": ticket["state"],
        "total_g": total_g,
        "fresh_g": fresh_g,
        "fresh_fraction": fresh_g / total_g if total_g else 0.0,
        "reclaimed_parts": reclaimed_parts,
        "observed_raw": observed_raw,
        "observed_parts": observed_parts,
        "line_summary": line_summary,
        "trial_code": trial_row["code"],
    }


def latest_trial_rows(conn, zone_code):
    """每个发料单只取最新一版试拌筛单。"""
    rows = conn.execute(
        select(trials).where(trials.c.zone_code == zone_code)
        .order_by(trials.c.revision.desc(), trials.c.code)
    ).mappings()
    latest = {}
    for row in rows:
        row = dict(row)
        current = latest.get(row["ticket_code"])
        if current is None or row["revision"] > current["revision"]:
            latest[row["ticket_code"]] = row
    return list(latest.values())


def evaluate_zone(conn, zone, extra_entries=None):
    """装配场区当前（可附加未落账补录单）样本并完成拟合盲验。"""
    trial_rows = latest_trial_rows(conn, zone["code"])
    known = {row["ticket_code"]: i for i, row in enumerate(trial_rows)}
    for entry in extra_entries or []:
        normalized = normalize_entry(entry, zone["code"])
        row = {
            "code": normalized.get("code") or f"DRAFT-{normalized['ticket_code']}",
            "ticket_code": normalized["ticket_code"],
            "zone_code": zone["code"],
            "revision": normalized.get("revision", 1),
            **{name + "_g": normalized[name + "_g"] for name in BINS},
            "foreign_g": normalized.get("foreign_g", 0),
            "zero_mode": normalized.get("zero_mode", ZeroMode.BELOW_LIMIT),
        }
        if normalized["ticket_code"] in known:
            trial_rows[known[normalized["ticket_code"]]] = row
        else:
            trial_rows.append(row)
            known[normalized["ticket_code"]] = len(trial_rows) - 1
    orders = issue_orders(conn, [row["ticket_code"] for row in trial_rows])
    records = [build_record(conn, row, orders) for row in trial_rows]
    result = evaluate_records(records, nominal_parts_of(zone))
    result["zone_code"] = zone["code"]
    return result


# ---------------------------------------------------------------------------
# 样本指纹（乐观并发：落账时样本变了就退回拟合）
# ---------------------------------------------------------------------------

def sample_basis(conn, zone_code):
    """对落账样本全集计算稳定指纹：试拌单、发料单实秤、锁定筛分版、批版本。"""
    trial_rows = [dict(r) for r in conn.execute(
        select(trials).where(trials.c.zone_code == zone_code).order_by(trials.c.code)
    ).mappings()]
    ticket_codes = sorted({r["ticket_code"] for r in trial_rows})
    ticket_payload = []
    lot_codes = set()
    if ticket_codes:
        for code in ticket_codes:
            ticket = conn.execute(select(tickets).where(tickets.c.code == code)).mappings().first()
            if ticket is None:
                ticket_payload.append((code, None))
                continue
            ls = ticket_lines(conn, code)
            line_payload = []
            for line in sorted(ls, key=lambda x: x["code"]):
                line_payload.append((line["code"], line["lot_code"], line["actual_g"],
                                     line["required_g"], line["sample_revision"]))
                if line["lot_code"]:
                    lot_codes.add(line["lot_code"])
            ticket_payload.append((code, ticket["state"], ticket["total_g"], line_payload))
    lot_payload = []
    for code in sorted(lot_codes):
        lot = conn.execute(select(lots).where(lots.c.code == code)).mappings().first()
        if lot is not None:
            lot_payload.append((code, lot["sieve_revision"], lot["state"]))
    payload = {"zone": zone_code, "trials": [
        (r["code"], r["ticket_code"], r["revision"], r["fine_g"], r["medium_g"],
         r["coarse_g"], r["foreign_g"], r["zero_mode"]) for r in trial_rows],
        "tickets": ticket_payload, "lots": lot_payload}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 入参归一化（兼容多种字段命名）
# ---------------------------------------------------------------------------

_TICKET_KEYS = ("ticket_code", "ticketcode", "ticket", "issue_code", "issuecode",
                "delivery_code", "deliverycode", "voucher_code", "order_code",
                "weigh_ticket_code", "ref")
_ZONE_KEYS = ("zone_code", "zonecode", "zone", "area_code", "yard_code")
_CODE_KEYS = ("code", "trial_code", "sieve_code", "report_code", "screen_code", "sheet_code")
_NESTED_KEYS = ("trial", "report", "screen", "trial_sieve", "trial_sieve_report",
                "sieve_sheet", "entry", "backfill", "sample", "trial_report", "data")
_LIST_KEYS = ("trials", "entries", "reports", "samples", "items", "trial_sieves")


def _ci_map(data):
    return {str(k).lower().replace("-", "_"): v for k, v in data.items()}


def pick(data, *keys):
    low = _ci_map(data)
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
        norm = key.lower().replace("-", "_")
        if norm in low and low[norm] is not None:
            return low[norm]
    return None


def _as_int(value, default=0):
    if value is None or value == "":
        return default
    return int(round(float(value)))


def normalize_entry(raw, zone_code=None):
    if not isinstance(raw, dict):
        raise HTTPException(422, "试拌筛单内容格式不正确")
    data = dict(raw)
    ticket_code = pick(data, *_TICKET_KEYS)
    if isinstance(ticket_code, dict):  # 偶发嵌套 {ticket:{code:...}}
        ticket_code = pick(ticket_code, "code", "ticket_code")
    if not ticket_code:
        raise HTTPException(422, "试拌筛单必须关联一张发料单（ticket_code）")
    # 支持 bins/sieve/values 数组
    bins_array = pick(data, "bins", "sieve", "values", "grams", "bin_g")
    out = {"ticket_code": str(ticket_code), "zone_code": pick(data, *_ZONE_KEYS) or zone_code}
    code = pick(data, *_CODE_KEYS[1:]) or pick(data, "sheet_code")
    if code:
        out["code"] = str(code)
    for index, name in enumerate(BINS):
        value = pick(data, name + "_g", name, name + "g", name + "_grams",
                     name + "_pt", name + "_pct", "bin_" + name + "_g")
        if value is None and isinstance(bins_array, dict):
            value = pick(bins_array, name + "_g", name, name + "_pt")
        if value is None and isinstance(bins_array, (list, tuple)) and len(bins_array) >= 3:
            value = bins_array[index]
        out[name + "_g"] = max(0, _as_int(value, 0))
    out["foreign_g"] = max(0, _as_int(pick(data, "foreign_g", "foreign", "foreign_material_g"), 0))
    zm = pick(data, "zero_mode", "zeroMode")
    out["zero_mode"] = str(zm) if zm else ZeroMode.BELOW_LIMIT
    note = pick(data, "note", "memo", "remark")
    if note:
        out["note"] = str(note)[:200]
    rev = pick(data, "revision", "rev", "version")
    if rev is not None:
        try:
            out["revision"] = int(rev)
        except (TypeError, ValueError):
            pass
    return out


def extract_entries(payload):
    """从启用/拟合请求体中找出全部补录试拌单（支持单个嵌套或列表）。"""
    entries = []
    for key in _LIST_KEYS:
        value = pick(payload, key)
        if isinstance(value, list):
            entries.extend(v for v in value if isinstance(v, dict))
    for key in _NESTED_KEYS:
        value = pick(payload, key)
        if isinstance(value, dict):
            entries.append(value)
        elif isinstance(value, list):
            entries.extend(v for v in value if isinstance(v, dict))
    # 扁平结构且带 ticket_code 与任一档位字段，也视为一张补录单。
    if pick(payload, "ticket_code", *_TICKET_KEYS[1:]) and (
            pick(payload, "fine_g", "fine", "bins", "sieve") is not None):
        entries.append(payload)
    # 去重（按 ticket_code，后出现的覆盖）
    deduped = {}
    for entry in entries:
        normalized = normalize_entry(entry, pick(payload, *_ZONE_KEYS))
        deduped[normalized["ticket_code"]] = normalized
    return list(deduped.values())


# ---------------------------------------------------------------------------
# 启用回执
# ---------------------------------------------------------------------------

def active_calibration(conn, zone_code):
    row = conn.execute(
        select(calibrations).where(calibrations.c.zone_code == zone_code)
        .where(calibrations.c.state.in_(["published", "active", "enabled"]))
        .order_by(calibrations.c.code.desc())
    ).mappings().first()
    return dict(row) if row else None


def find_receipt(conn, *, code=None, idempotency_key=None, token=None):
    query = select(calibrations)
    clauses = []
    if code:
        clauses.append(calibrations.c.code == code)
    if idempotency_key:
        clauses.append(calibrations.c.idempotency_key == idempotency_key)
    if token:
        clauses.append(calibrations.c.compute_token == token)
    if not clauses:
        return None
    from sqlalchemy import or_
    row = conn.execute(query.where(or_(*clauses))).mappings().first()
    return dict(row) if row else None


def receipt_dict(row, *, replayed=False):
    data = dict(row)
    parts = [row["fine"], row["medium"], row["coarse"]]
    points = [row["fine_pt"], row["medium_pt"], row["coarse_pt"]]
    data["state"] = "published"
    data["status"] = "published"
    data["enabled"] = True
    data["active"] = True
    data["replayed"] = replayed
    data["idempotent_replay"] = replayed
    data["parts"] = parts
    data["fitted_parts"] = parts
    data["fresh_parts"] = parts
    data["new_parts"] = parts
    data["points"] = points
    data["new_fine_pt"], data["new_medium_pt"], data["new_coarse_pt"] = points
    data["revision"] = row.get("sample_rev")
    data["calibration_rev"] = row.get("sample_rev")
    data["should_enable"] = True
    data["can_enable"] = True
    return data


def stale_conflict(message="落账时试拌样本已变化，请退回重新拟合"):
    return HTTPException(409, message)


def activate(payload, user, *, header_idempotency_key=None):
    """原子完成：补录试拌筛单（可选）+ 乐观核对 + 盲验复核 + 发布启用。

    相同 code / Idempotency-Key / token 的重试直接返回原回执，不重复发布。
    """
    from core.queueing import result as compute_result

    code = pick(payload, "code", "receipt_code", "calibration_code", "activation_code")
    idem = (pick(payload, "idempotency_key", "idempotencykey", "key", "request_id",
                 "requestid") or header_idempotency_key)
    token = pick(payload, "token", "fit_token", "preview_token", "compute_token")
    claimed_zone = pick(payload, *_ZONE_KEYS)

    snapshot = {}
    if token:
        compute_record = compute_result(user, token)
        snapshot = compute_record.get("input") or {}
        if not claimed_zone:
            claimed_zone = snapshot.get("zone_code") or (snapshot.get("zone") or {}).get("code")

    # 先做幂等命中：回执丢失后的重试必须原样返回，且不能被版本检查挡住。
    with transaction() as conn:
        existing = find_receipt(conn, code=code, idempotency_key=idem, token=token)
        if existing:
            return receipt_dict(existing, replayed=True), 200

    if not claimed_zone:
        raise HTTPException(422, "启用拟合配比需要 zone_code 或有效的拟合 token")

    entries = extract_entries(payload)
    claimed_rev = pick(payload, "sample_rev", "samplerev", "sample_version",
                       "sampleversion", "basis_rev", "revision")
    claimed_basis = pick(payload, "basis", "sample_hash", "samplehash", "fingerprint",
                         "basis_hash", "hash")
    if claimed_rev is None:
        claimed_rev = snapshot.get("sample_rev")
    if claimed_basis is None:
        claimed_basis = snapshot.get("basis")

    cal_code = str(code) if code else f"FC-{uuid4().hex[:16]}"
    published_at = datetime.now(timezone.utc)

    with transaction() as conn:
        # 锁场区行，串行化同一场区的并发启用。
        zone = lookup(conn, zones, claimed_zone, lock=True)
        current_rev = int(zone["sample_rev"] or 0)

        # 事务内再次幂等确认（处理并发同键请求）。
        existing = find_receipt(conn, code=code, idempotency_key=idem, token=token)
        if existing:
            return receipt_dict(existing, replayed=True), 200

        current_basis = sample_basis(conn, zone["code"])
        if claimed_rev is not None:
            try:
                if int(claimed_rev) != current_rev:
                    raise stale_conflict()
            except (TypeError, ValueError):
                raise stale_conflict()
        if claimed_basis and claimed_basis != current_basis:
            raise stale_conflict()

        # 同事务补录试拌筛单；随后推进样本版本。
        inserted = 0
        for entry in entries:
            ticket = lookup(conn, tickets, entry["ticket_code"], lock=True)
            if ticket["zone_code"] != zone["code"]:
                raise HTTPException(409, f"{ticket['code']} 不属于场区 {zone['code']}")
            last_rev = conn.scalar(
                select(func.max(trials.c.revision)).where(trials.c.ticket_code == ticket["code"]))
            next_rev = (last_rev or 0) + 1
            trial_code = entry.get("code") or f"TS-{ticket['code']}-{next_rev}"
            exists = conn.scalar(select(trials.c.code).where(trials.c.code == trial_code))
            if exists:
                trial_code = f"{trial_code}-{uuid4().hex[:6]}"
            conn.execute(trials.insert().values(
                code=trial_code, zone_code=zone["code"], ticket_code=ticket["code"],
                revision=next_rev, fine_g=entry["fine_g"], medium_g=entry["medium_g"],
                coarse_g=entry["coarse_g"], foreign_g=entry["foreign_g"],
                zero_mode=entry["zero_mode"], note=entry.get("note"),
                created_by=user["sub"], created_at=published_at))
            inserted += 1
        if inserted:
            current_rev += 1
            conn.execute(zones.update().where(zones.c.code == zone["code"])
                         .values(sample_rev=current_rev))

        # 落账前用数据库现状权威重算，不信任前端传入的误差结论。
        evaluation = evaluate_zone(conn, zone)
        if not evaluation["should_enable"]:
            raise HTTPException(
                409,
                f"盲验混料 CLR 误差 {evaluation['fit_error']:.4f} 未小于标称占比的 "
                f"{evaluation['nominal_error']:.4f}，不予启用，请重新拟合")

        points = evaluation["fine_pt"]
        post_basis = sample_basis(conn, zone["code"])
        row = {
            "code": cal_code, "zone_code": zone["code"],
            "fine": evaluation["fitted_parts"][0],
            "medium": evaluation["fitted_parts"][1],
            "coarse": evaluation["fitted_parts"][2],
            "fine_pt": points[0], "medium_pt": points[1], "coarse_pt": points[2],
            "fit_error": evaluation["fit_error"], "nominal_error": evaluation["nominal_error"],
            "improvement": evaluation["improvement"],
            "blind_ticket_code": evaluation["blind_ticket_code"],
            "training_ticket_codes": evaluation["training_ticket_codes"],
            "basis": post_basis, "sample_rev": current_rev,
            "compute_token": token, "idempotency_key": idem,
            "state": "published",
            "detail": {k: v for k, v in evaluation.items()
                       if k in ("algorithm", "sample_count", "fitted_parts", "nominal_parts",
                                "training_ticket_codes", "blind_ticket_code")},
            "published_by": user["sub"], "published_at": published_at,
        }
        conn.execute(calibrations.insert().values(**row))
        conn.execute(zones.update().where(zones.c.code == zone["code"])
                     .values(active_cal_code=cal_code))
        record(conn, user, f"reblend-activate:{cal_code}")
        return receipt_dict(row, replayed=False), 201


def create_trial(payload, user):
    entry = normalize_entry(payload)
    with transaction() as conn:
        ticket = lookup(conn, tickets, entry["ticket_code"], lock=True)
        zone_code = entry.get("zone_code") or ticket["zone_code"]
        if ticket["zone_code"] != zone_code:
            raise HTTPException(409, f"{ticket['code']} 不属于场区 {zone_code}")
        zone = lookup(conn, zones, zone_code, lock=True)
        last_rev = conn.scalar(
            select(func.max(trials.c.revision)).where(trials.c.ticket_code == ticket["code"]))
        next_rev = (last_rev or 0) + 1
        code = pick(payload, "code", "trial_code", "sieve_code", "report_code") \
            or f"TS-{ticket['code']}-{next_rev}"
        now = datetime.now(timezone.utc)
        conn.execute(trials.insert().values(
            code=code, zone_code=zone_code, ticket_code=ticket["code"], revision=next_rev,
            fine_g=entry["fine_g"], medium_g=entry["medium_g"], coarse_g=entry["coarse_g"],
            foreign_g=entry["foreign_g"], zero_mode=entry["zero_mode"], note=entry.get("note"),
            created_by=user["sub"], created_at=now))
        conn.execute(zones.update().where(zones.c.code == zone_code)
                     .values(sample_rev=int(zone["sample_rev"] or 0) + 1))
        record(conn, user, f"trial-sieve:{code}")
        row = lookup(conn, trials, code)
        return row
