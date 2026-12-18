from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from datetime import date, datetime
from typing import Optional, List
from backend.db_connector import get_connection
from backend.routers.inspection_items import ensure_total_schema

router = APIRouter(prefix="/inspection_results")

# ===============================
# Pydantic モデル
# ===============================
class InspectionResultCreate(BaseModel):
    equipment_id: int
    item_id: int
    date: date
    value: str


# ===============================
# 点検結果の登録（POST）
# ===============================
@router.post("/")
def add_result(data: InspectionResultCreate):
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
        INSERT INTO inspection_results (equipment_id, item_id, date, value)
        VALUES (?, ?, ?, ?)
    """, (data.equipment_id, data.item_id, data.date, data.value))

    conn.commit()
    cursor.close()
    conn.close()

    return {"status": "ok"}


# ===============================
# 点検結果の取得（GET）
# - 必須ではないが、date が無ければ [] を返す（今日にフォールバックしない）
# - date は YYYY-MM-DD で検証
# ===============================
@router.get("/")
def get_results(equipment_id: int, date: Optional[str] = Query(None)):
    print("GET /inspection_results/ params:", {"equipment_id": equipment_id, "date": date})

    conn = get_connection()
    cursor = conn.cursor()

    # date が無ければ「その機器の全件」を返す（今日フォールバックはしない）
    if not date or date.strip() == "" or date in ("undefined", "null"):
        cursor.execute("""
            SELECT id, equipment_id, item_id, date, value
            FROM inspection_results
            WHERE equipment_id = ?
            ORDER BY date, id
        """, (equipment_id,))
        rows = cursor.fetchall()

        results = []
        for r in rows:
            dt = r[3]
            results.append({
                "id": r[0],
                "equipment_id": r[1],
                "item_id": r[2],
                "date": dt.isoformat() if hasattr(dt, "isoformat") else str(dt),
                "value": r[4]
            })

        cursor.close()
        conn.close()
        return results

    # date がある場合は YYYY-MM-DD を検証してその日で絞る
    try:
        target_date = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")

    cursor.execute("""
        SELECT id, equipment_id, item_id, date, value
        FROM inspection_results
        WHERE equipment_id = ? AND date = ?
        ORDER BY id
    """, (equipment_id, target_date))

    rows = cursor.fetchall()
    results = []
    for r in rows:
        dt = r[3]
        results.append({
            "id": r[0],
            "equipment_id": r[1],
            "item_id": r[2],
            "date": dt.isoformat() if hasattr(dt, "isoformat") else str(dt),
            "value": r[4]
        })

    cursor.close()
    conn.close()
    return results


def _parse_ymd(date_str: str) -> date:
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")


def _row_to_result(r) -> dict:
    dt = r[3]
    return {
        "id": r[0],
        "equipment_id": r[1],
        "item_id": r[2],
        "date": dt.isoformat() if hasattr(dt, "isoformat") else str(dt),
        "value": r[4],
    }


# ===============================
# 工程×期間の点検結果を一括取得
# ===============================
@router.get("/by_process")
def get_results_by_process(
    process_id: int,
    from_date: str = Query(..., alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
):
    d_from = _parse_ymd(from_date)
    d_to = _parse_ymd(to_date) if to_date else d_from
    if d_to < d_from:
        raise HTTPException(status_code=400, detail="'to' must be >= 'from'")

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT r.id, r.equipment_id, r.item_id, r.date, r.value
        FROM inspection_results r
        INNER JOIN equipments e ON e.id = r.equipment_id
        WHERE e.process_id = ? AND r.date >= ? AND r.date <= ?
        ORDER BY r.date, r.equipment_id, r.id
    """, (process_id, d_from, d_to))

    results = [_row_to_result(r) for r in cursor.fetchall()]

    cursor.close()
    conn.close()
    return results


class ApplyTotalsBody(BaseModel):
    equipment_id: int
    date: date
    reset_item_ids: List[int] = Field(default_factory=list)


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    return value


def _parse_number(value):
    if value is None:
        return None
    text = str(value).strip()
    if text == "":
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _format_total(number: float) -> str:
    rounded = round(float(number), 6)
    if abs(rounded - round(rounded)) < 1e-9:
        return str(int(round(rounded)))
    return f"{rounded:.6f}".rstrip("0").rstrip(".")


def _value_on(cursor, equipment_id: int, item_id: int, day: date):
    cursor.execute("""
        SELECT TOP 1 value
        FROM inspection_results
        WHERE equipment_id = ? AND item_id = ? AND date = ?
        ORDER BY id DESC
    """, (equipment_id, item_id, day))
    row = cursor.fetchone()
    return _parse_number(row[0]) if row else None


def _latest_before(cursor, equipment_id: int, item_id: int, day: date):
    cursor.execute("""
        SELECT TOP 1 value
        FROM inspection_results
        WHERE equipment_id = ? AND item_id = ? AND date < ?
          AND value IS NOT NULL AND LTRIM(RTRIM(value)) <> ''
        ORDER BY date DESC, id DESC
    """, (equipment_id, item_id, day))
    row = cursor.fetchone()
    return _parse_number(row[0]) if row else None


def _source_dates(cursor, equipment_id: int, source_id: int, day: date):
    cursor.execute("""
        SELECT DISTINCT date
        FROM inspection_results
        WHERE equipment_id = ? AND item_id = ? AND date >= ?
        ORDER BY date
    """, (equipment_id, source_id, day))
    return [_as_date(row[0]) for row in cursor.fetchall()]


def _replace_result(cursor, equipment_id: int, item_id: int, day: date, value: str):
    cursor.execute("""
        DELETE FROM inspection_results
        WHERE equipment_id = ? AND item_id = ? AND date = ?
    """, (equipment_id, item_id, day))
    cursor.execute("""
        INSERT INTO inspection_results (equipment_id, item_id, date, value)
        VALUES (?, ?, ?, ?)
    """, (equipment_id, item_id, day, value))


def _recompute_totals(cursor, equipment_id: int, from_day: date):
    cursor.execute("""
        SELECT id, total_of_item_id, max_value, reset_at_limit
        FROM inspection_items
        WHERE equipment_id = ? AND total_of_item_id IS NOT NULL AND type = 'numeric'
    """, (equipment_id,))
    totals = cursor.fetchall()
    updated = []
    for item_id, source_id, limit_raw, reset_at_limit in totals:
        limit = _parse_number(limit_raw)
        cursor.execute("""
            SELECT reset_date
            FROM inspection_total_resets
            WHERE equipment_id = ? AND item_id = ? AND reset_date >= ?
        """, (equipment_id, item_id, from_day))
        reset_days = {_as_date(row[0]) for row in cursor.fetchall()}
        previous = _latest_before(cursor, equipment_id, item_id, from_day)
        for day in _source_dates(cursor, equipment_id, source_id, from_day):
            count = _value_on(cursor, equipment_id, source_id, day)
            manual_reset = day in reset_days
            auto_reset = bool(reset_at_limit) and previous is not None and limit is not None and previous >= limit
            if count is None:
                if previous is None and not manual_reset and not auto_reset:
                    existing = _value_on(cursor, equipment_id, item_id, day)
                    if existing is not None:
                        previous = existing
                    continue
                cursor.execute("""
                    DELETE FROM inspection_results
                    WHERE equipment_id = ? AND item_id = ? AND date = ?
                """, (equipment_id, item_id, day))
                continue
            if manual_reset or auto_reset:
                total = count
            elif previous is None:
                existing = _value_on(cursor, equipment_id, item_id, day)
                if existing is not None:
                    previous = existing
                continue
            else:
                total = previous + count
            text = _format_total(total)
            _replace_result(cursor, equipment_id, item_id, day, text)
            previous = total
            updated.append({
                "item_id": int(item_id),
                "date": day.isoformat(),
                "value": text,
            })
    return updated


@router.get("/total_context")
def get_total_context(equipment_id: int, date: str = Query(...)):
    """点検画面用。各累計項目の直前の累計と、その日のリセット有無。"""
    target = _parse_ymd(date)
    conn = get_connection()
    cursor = conn.cursor()
    ensure_total_schema(conn, cursor)
    cursor.execute("""
        SELECT id, total_of_item_id, max_value, reset_at_limit
        FROM inspection_items
        WHERE equipment_id = ? AND total_of_item_id IS NOT NULL AND type = 'numeric'
        ORDER BY id
    """, (equipment_id,))
    items = cursor.fetchall()
    result = []
    for item_id, source_id, limit_raw, reset_at_limit in items:
        cursor.execute("""
            SELECT 1
            FROM inspection_total_resets
            WHERE equipment_id = ? AND item_id = ? AND reset_date = ?
        """, (equipment_id, item_id, target))
        reset_today = cursor.fetchone() is not None
        result.append({
            "item_id": int(item_id),
            "source_item_id": int(source_id),
            "previous_value": _latest_before(cursor, equipment_id, item_id, target),
            "limit": _parse_number(limit_raw),
            "reset_at_limit": bool(reset_at_limit),
            "reset_today": reset_today,
        })
    cursor.close()
    conn.close()
    return result


@router.post("/apply_totals")
def apply_totals(body: ApplyTotalsBody):
    """測定数の保存後に、その日以降の累計を計算し直す。"""
    conn = get_connection()
    cursor = conn.cursor()
    ensure_total_schema(conn, cursor)
    try:
        cursor.execute("""
            SELECT id
            FROM inspection_items
            WHERE equipment_id = ? AND total_of_item_id IS NOT NULL
        """, (body.equipment_id,))
        cumulative_ids = {int(row[0]) for row in cursor.fetchall()}
        cursor.execute("""
            DELETE FROM inspection_total_resets
            WHERE equipment_id = ? AND reset_date = ? AND item_id IN (
                SELECT id FROM inspection_items
                WHERE equipment_id = ? AND total_of_item_id IS NOT NULL
            )
        """, (body.equipment_id, body.date, body.equipment_id))
        for item_id in body.reset_item_ids:
            if int(item_id) not in cumulative_ids:
                continue
            cursor.execute("""
                INSERT INTO inspection_total_resets (equipment_id, item_id, reset_date)
                VALUES (?, ?, ?)
            """, (body.equipment_id, int(item_id), body.date))
        updated = _recompute_totals(cursor, body.equipment_id, body.date)
        conn.commit()
        return {"status": "ok", "updated": updated}
    except Exception as exc:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(exc))
    finally:
        cursor.close()
        conn.close()


# ===============================
# 点検結果の削除（DELETE）
# ===============================
@router.delete("/{result_id}")
def delete_result(result_id: int):
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
        DELETE FROM inspection_results
        WHERE id = ?
    """, (result_id,))

    if cursor.rowcount == 0:
        cursor.close()
        conn.close()
        raise HTTPException(status_code=404, detail="Result not found")

    conn.commit()
    cursor.close()
    conn.close()

    return {"status": "deleted"}
