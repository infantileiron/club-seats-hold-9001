"""按历史回放到场分钟校准各场暂留时长。

约束（与 README 业务流程一致）：
- 每场暂留分开定，基线仍为固定十二分钟；
- 每场八成会到社员须能在到期前认领；
- 单场暂留不超过 25 分钟，各场平均不超过 16 分钟；
- 单次回放最多两万条，超出拒绝。
"""

from .seats import bounded

TARGET_SHARE = 0.8
MIN_HOLD = 12
MAX_HOLD = 25
MAX_AVERAGE = 16
MAX_REPLAY = 20000
DOCUMENT_ID = "WT-CAL-current"


def parse(payload):
    if set(payload) - {"replay"}:
        raise ValueError("校准请求含未知字段")
    replay = payload.get("replay")
    if not isinstance(replay, list) or not 1 <= len(replay) <= MAX_REPLAY:
        raise ValueError(f"回放记录须为 1–{MAX_REPLAY} 条")
    entries = []
    for item in replay:
        if type(item) is not dict or set(item) - {"screening", "arrival"}:
            raise ValueError("回放记录须含场次与到场分钟")
        screening = bounded(item.get("screening"), "放映编号")
        arrival = item.get("arrival")
        if arrival is not None and (type(arrival) is not int or not 0 <= arrival <= 10**9):
            raise ValueError("到场分钟须为非负整数或空")
        entries.append((screening, arrival))
    return entries


def _needed(comers):
    # 覆盖至少八成会到社员所需的最少人数（向上取整）
    return (4 * comers + 4) // 5


def plan(entries, known_screenings):
    unknown = sorted({screening for screening, _ in entries} - set(known_screenings))
    if unknown:
        raise ValueError("场次不存在: " + ", ".join(unknown))
    arrivals = {}
    for screening, arrival in entries:
        arrivals.setdefault(screening, []).append(arrival)
    rows = []
    for screening in sorted(arrivals):
        came = sorted(minute for minute in arrivals[screening] if minute is not None)
        comers = len(came)
        needed = _needed(comers)
        if needed == 0:
            minutes, covered = MIN_HOLD, 0
        else:
            # 认领须早于到期分钟，覆盖第 needed 名到场者需要其到场分钟 +1
            minutes = came[needed - 1] + 1
            if minutes > MAX_HOLD:
                raise ValueError("单场暂留须不超过 25 分钟")
            minutes = max(minutes, MIN_HOLD)
            covered = sum(1 for minute in came if minute < minutes)
        rows.append({"screening": screening, "hold_minutes": minutes, "comers": comers,
                     "needed": needed, "covered": covered,
                     "share": round(covered / comers, 4) if comers else None,
                     "replay": len(arrivals[screening])})
    if sum(row["hold_minutes"] for row in rows) > MAX_AVERAGE * len(rows):
        raise ValueError("各场平均暂留须不超过 16 分钟")
    return rows


def outcome(rows, replay_records):
    average = round(sum(row["hold_minutes"] for row in rows) / len(rows), 4)
    return {"plan": rows, "average_minutes": average, "replay_records": replay_records}


def document(result):
    return {"id": DOCUMENT_ID, "kind": "calibration", **result}


def view(records):
    row = next((record for record in records
                if record.get("id") == DOCUMENT_ID and record.get("kind") == "calibration"), None)
    if row is None:
        return {"plan": [], "average_minutes": None, "replay_records": 0}
    plan_rows = row.get("plan")
    return {"plan": plan_rows if isinstance(plan_rows, list) else [],
            "average_minutes": row.get("average_minutes"),
            "replay_records": row.get("replay_records", 0)}


def hold_for(records, screening, default):
    for entry in view(records)["plan"]:
        if isinstance(entry, dict) and entry.get("screening") == screening:
            minutes = entry.get("hold_minutes")
            if type(minutes) is int:
                return minutes
    return default
