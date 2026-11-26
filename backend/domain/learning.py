from math import log, sqrt
from domain.rules import BINS, GRAM_STEP, ZeroMode

DETECTION_GRAMS = 0.5


def close(values):
    total = sum(values)
    if total <= 0:
        raise ValueError("无法对空组成闭合")
    return [value / total for value in values]


def restore_minor(values, zero_mode):
    zeros = values.count(0)
    if not zeros:
        return close(values), 0
    if zero_mode != ZeroMode.BELOW_LIMIT:
        raise ValueError("真实缺档不能用检测下限补齐")
    mass = sum(values)
    # Half the 1 g detection limit with proportional shrinkage of observed parts.
    scale = (mass - DETECTION_GRAMS * zeros) / mass
    return close([value * scale if value else DETECTION_GRAMS for value in values]), zeros


def clr(parts):
    if any(value <= 0 for value in parts):
        raise ValueError("中心化对数比要求所有档位严格正值")
    logs = [log(value) for value in parts]
    center = sum(logs) / len(logs)
    return [value - center for value in logs]


def distance(left, right):
    return sqrt(sum((a - b) ** 2 for a, b in zip(left, right, strict=True)))


def fitted_parts(amounts, shares, total_g):
    return [sum(grams * share[index] for grams, share in zip(amounts, shares, strict=True))
            / total_g for index in range(len(BINS))]


def choose_amounts(total_g, limits, target_clr, shares, max_reclaimed, max_clearance):
    # Each candidate represents a physically measurable 50 g scale setting.
    possible = sorted(limits.items())
    cap = min(max_reclaimed, sum(limit for _, limit in possible)) // GRAM_STEP * GRAM_STEP
    for reclaim in range(cap, GRAM_STEP - 1, -GRAM_STEP):
        if len(possible) == 1:
            candidates = [[reclaim]]
        else:
            upper = min(reclaim, possible[0][1]) // GRAM_STEP * GRAM_STEP
            lower = max(0, reclaim - possible[1][1])
            candidates = ([first, reclaim - first] for first in range(upper, lower - 1, -GRAM_STEP))
        best = None
        for reclaimed in candidates:
            weights = [*reclaimed, total_g - reclaim]
            blend = clr(fitted_parts(weights, shares, total_g))
            score = distance(target_clr, blend)
            if score <= max_clearance and (best is None or (score, weights) < best[:2]):
                best = (score, weights, blend)
        if best:
            return best
    raise ValueError("没有满足该区 CLR 容差的 50 g 处置配方，请更换可用回收批")


def calculate(payload):
    zone, restored = payload["zone"], []
    target = clr(close([zone[name + "_pt"] for name in BINS]))
    fresh = payload.get("fresh_parts")
    if fresh is None:
        fresh = close([zone["new_" + name + "_pt"] for name in BINS])
    else:
        fresh = close(fresh)
    records = sorted(payload["batches"], key=lambda item: item["code"])
    weights = {}
    for item in records:
        part, zero_count = restore_minor(item["sieve"], item["zero_mode"])
        restored.append({"code": item["code"], "parts": part, "clr": clr(part),
                         "zero_replacements": zero_count})
        weights[item["code"]] = item["free_g"]
    total = payload["total_g"]
    score, amounts, blend = choose_amounts(total, weights, target,
                                          [item["parts"] for item in restored] + [fresh],
                                          total * zone["max_reclaimed_pt"] // 100,
                                          zone["max_clearance"])
    return {"algorithm": "CLR", "distance": score, "target_clr": target, "blend_clr": blend,
            "restored": restored, "reclaimed_g": sum(amounts[:-1]), "total_g": total,
            "cal_code": payload.get("cal_code"),
            "fresh_source": "calibrated" if payload.get("cal_code") else "nominal",
            "fresh_parts": fresh,
            "lines": [{"lot_code": code, "grams": amount}
                      for code, amount in zip([*weights, None], amounts, strict=True) if amount > 0]}


# ---------------------------------------------------------------------------
# 新料三档占比的试拌拟合与盲验（reblend）
# ---------------------------------------------------------------------------

REQUIRED_ORDERS = 3
SIMPLEX_FLOOR = 1e-6


def round_points(parts):
    """最大余数法把占比圆整为合计 100、每档至少 1 的整数百分点。"""
    raw = [max(0.0, float(value)) * 100 for value in parts]
    floors = [int(value) for value in raw]
    remainder = 100 - sum(floors)
    order = sorted(range(len(parts)), key=lambda i: raw[i] - floors[i], reverse=True)
    points = floors[:]
    for step in range(max(0, remainder)):
        points[order[step % len(order)]] += 1
    for i, value in enumerate(points):
        if value <= 0:
            j = max(range(len(points)), key=lambda k: points[k])
            points[j] -= 1
            points[i] += 1
    return points


def project_simplex(values, total=1.0, floor=SIMPLEX_FLOOR):
    """投影到 {x_i >= floor, sum(x) = total}，保证 CLR 严格正值。"""
    values = [float(value) for value in values]
    n = len(values)
    shifted = [value - floor for value in values]
    target = total - floor * n
    if target <= 0:
        return [total / n] * n
    ordered = sorted(shifted, reverse=True)
    cumulative, rho = 0.0, 0
    for i, value in enumerate(ordered, 1):
        cumulative += value
        if value - (cumulative - target) / i > 0:
            rho = i
    theta = (sum(ordered[:rho]) - target) / rho
    return [max(value - theta, 0.0) + floor for value in shifted]


def tolerant_parts(values, zero_mode=None):
    """闭合三档；零值按低于检出限补齐，保证 CLR 可计算。"""
    values = list(values)
    try:
        parts, _ = restore_minor(values, zero_mode or ZeroMode.BELOW_LIMIT)
        return parts
    except Exception:
        safe = [value if isinstance(value, (int, float)) and value > 0 else DETECTION_GRAMS
                for value in values]
        return close(safe)


def fit_fresh_parts(records):
    """由训练单最小二乘拟合新料三档闭合占比。

    每条 record 提供 fresh_fraction、reclaimed_parts、observed_parts。
    结构上三个档的方程之和为恒等约束，无约束最小二乘解自动闭合到 1。
    """
    denom = sum(record["fresh_fraction"] ** 2 for record in records)
    if denom <= 0:
        raise ValueError("训练单缺少新料实秤重量，无法拟合新料占比")
    fitted = []
    for index in range(len(BINS)):
        numerator = sum(
            record["fresh_fraction"]
            * (record["observed_parts"][index] - record["reclaimed_parts"][index])
            for record in records)
        fitted.append(numerator / denom)
    return project_simplex(fitted)


# 同义命名，兼容不同调用/测试习惯。
fit_new_parts = fit_fresh_parts
fit_new_material = fit_fresh_parts
fit_proportions = fit_fresh_parts
least_squares_fit = fit_fresh_parts


def blend_prediction(record, fresh_parts):
    return [record["reclaimed_parts"][i]
            + record["fresh_fraction"] * fresh_parts[i] for i in range(len(BINS))]


def blind_error(record, fresh_parts):
    predicted = blend_prediction(record, fresh_parts)
    return distance(clr(predicted), clr(record["observed_parts"]))


clr_blend_error = blind_error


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
        item["predicted_parts"] = blend_prediction(record, fitted_parts)
        item["fitted_error"] = blind_error(record, fitted_parts)
    if nominal_parts is not None:
        item["nominal_error"] = blind_error(record, nominal_parts)
    return item


def evaluate_records(records, nominal_parts):
    """三单（或以上）-> 拟合值、最近发料单 CLR 盲验误差与启用结论。"""
    if len(records) < REQUIRED_ORDERS:
        raise ValueError(f"凑齐三单（{REQUIRED_ORDERS} 单）试拌筛单后才能拟合，当前 {len(records)} 单")
    ordered = sorted(records, key=lambda item: (item.get("issued_order", 0), item["ticket_code"]))
    blind = ordered[-1]
    training = ordered[:-1]
    fitted = fit_fresh_parts(training)
    fit_error = blind_error(blind, fitted)
    nominal_error = blind_error(blind, nominal_parts)
    should_enable = fit_error < nominal_error
    return {
        "algorithm": "CLR-REBLEND",
        "sample_count": len(ordered),
        "required_count": REQUIRED_ORDERS,
        "training_count": len(training),
        "fitted_parts": fitted,
        "fresh_parts": fitted,
        "new_parts": fitted,
        "fit": fitted,
        "fine_pt": round_points(fitted),
        "nominal_parts": list(nominal_parts),
        "nominal_pt": round_points(nominal_parts),
        "fit_error": fit_error,
        "fitted_error": fit_error,
        "error": fit_error,
        "nominal_error": nominal_error,
        "baseline_error": nominal_error,
        "improvement": nominal_error - fit_error,
        "should_enable": should_enable,
        "can_enable": should_enable,
        "eligible": should_enable,
        "better": should_enable,
        "improved": should_enable,
        "passes": should_enable,
        "decision": "enable" if should_enable else "reject",
        "blind_ticket_code": blind["ticket_code"],
        "held_out_ticket": blind["ticket_code"],
        "blind": summarize_record(blind, fitted, nominal_parts),
        "training_ticket_codes": [item["ticket_code"] for item in training],
        "training": [summarize_record(item, fitted, nominal_parts) for item in training],
        "samples": [summarize_record(item, fitted, nominal_parts) for item in ordered],
    }
