from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from datetime import date, datetime, timedelta
from typing import Optional, List
import re
from backend.db_connector import get_connection
from fastapi import Body

router = APIRouter(prefix='/equipments')

# 使用した日を登録するモデル
class EquipmentUsageCreate(BaseModel):
    equipment_id: int
    date: date


class EquipmentSkipCreate(BaseModel):
    equipment_id: int
    date: date


class EquipmentCopyCreate(BaseModel):
    count: int


def _ensure_equipment_day_skip_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM sys.tables WHERE name = 'equipment_day_skip')
        BEGIN
            CREATE TABLE equipment_day_skip (
                id INT IDENTITY(1,1) PRIMARY KEY,
                equipment_id INT NOT NULL,
                skip_date DATE NOT NULL,
                CONSTRAINT UQ_equipment_day_skip UNIQUE (equipment_id, skip_date)
            );
        END
    """)


def _ensure_equipment_day_use_table(cursor):
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM sys.tables WHERE name = 'equipment_day_use')
        BEGIN
            CREATE TABLE equipment_day_use (
                id INT IDENTITY(1,1) PRIMARY KEY,
                equipment_id INT NOT NULL,
                use_date DATE NOT NULL,
                CONSTRAINT UQ_equipment_day_use UNIQUE (equipment_id, use_date)
            );
        END
    """)


def _ensure_default_skip_column(cursor):
    cursor.execute("""
        IF NOT EXISTS (
            SELECT * FROM sys.columns
            WHERE object_id = OBJECT_ID('equipments') AND name = 'default_skip'
        )
        BEGIN
            ALTER TABLE equipments ADD default_skip BIT NOT NULL
                CONSTRAINT DF_equipments_default_skip DEFAULT 0;
        END
    """)


def _row_default_skip(row, index: int) -> bool:
    if len(row) <= index:
        return False
    return bool(row[index])


def _commit_schema(conn, cursor):
    """DDL（CREATE/ALTER）を同じ接続で確定させる"""
    conn.commit()


def _parse_ymd(date_str: str) -> date:
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")


# ================================
# POST：設備追加
# ================================
@router.post("/")
def add_equipment(
    process_id: int,
    name: str,
    unit_no: str = None,
    management_no: str = None,
    default_skip: bool = False,
):
    conn = get_connection()
    cursor = conn.cursor()
    _ensure_default_skip_column(cursor)
    conn.commit()

    cursor.execute("""
        INSERT INTO equipments (process_id, name, unit_no, management_no, default_skip)
        OUTPUT INSERTED.id
        VALUES (?, ?, ?, ?, ?)
    """, (process_id, name, unit_no, management_no, 1 if default_skip else 0))

    new_id = cursor.fetchone()[0]

    conn.commit()
    cursor.close()
    conn.close()

    return {"status": "ok", "equipment_id": new_id}


def _provisional_unit_numbers(existing_units, count: int) -> list:
    """同じ工程内の「仮1」「仮2」…と重ならない号機を、若い番号から返す。"""
    used = set()
    for raw in existing_units:
        text = str(raw or "").strip()
        matched = re.fullmatch(r"仮(\d+)", text)
        if matched:
            used.add(int(matched.group(1)))
    numbers = []
    n = 1
    while len(numbers) < count:
        if n not in used:
            numbers.append(f"仮{n}")
            used.add(n)
        n += 1
    return numbers


# ================================
# POST：設備をコピー（点検項目も複製。号機は仮番号）
# ================================
@router.post("/{equipment_id}/copy")
def copy_equipment(equipment_id: int, body: EquipmentCopyCreate):
    if body.count < 1 or body.count > 20:
        raise HTTPException(status_code=400, detail="増やす台数は1〜20で指定してください")

    conn = get_connection()
    cursor = conn.cursor()
    _ensure_default_skip_column(cursor)

    try:
        cursor.execute("""
            SELECT process_id, name, default_skip, sort_order
            FROM equipments
            WHERE id = ?
        """, (equipment_id,))
        src = cursor.fetchone()
        if not src:
            raise HTTPException(status_code=404, detail="設備が見つかりません")

        process_id, name, default_skip, sort_order = src
        sort_order = int(sort_order or 0)

        from backend.routers.inspection_items import ensure_total_schema
        ensure_total_schema(conn, cursor)
        cursor.execute("""
            SELECT id, name, type, unit, min_value, max_value, total_of_item_id, reset_at_limit
            FROM inspection_items
            WHERE equipment_id = ?
            ORDER BY id
        """, (equipment_id,))
        items = cursor.fetchall()

        cursor.execute("""
            SELECT unit_no
            FROM equipments
            WHERE process_id = ?
        """, (process_id,))
        unit_nos = _provisional_unit_numbers(
            [row[0] for row in cursor.fetchall()],
            body.count,
        )

        # 既存設備の並びは維持し、コピー元より後ろだけ空けて新設備を差し込む
        cursor.execute("""
            UPDATE equipments
            SET sort_order = sort_order + ?
            WHERE process_id = ? AND sort_order > ?
        """, (body.count, process_id, sort_order))

        created = []
        for offset, unit_no in enumerate(unit_nos, start=1):
            cursor.execute("""
                INSERT INTO equipments
                    (process_id, name, unit_no, management_no, default_skip, sort_order)
                OUTPUT INSERTED.id
                VALUES (?, ?, ?, NULL, ?, ?)
            """, (process_id, name, unit_no, 1 if default_skip else 0, sort_order + offset))
            new_id = cursor.fetchone()[0]
            id_map = {}
            for item in items:
                cursor.execute("""
                    INSERT INTO inspection_items
                        (equipment_id, name, type, unit, min_value, max_value, total_of_item_id, reset_at_limit)
                    OUTPUT INSERTED.id
                    VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                """, (
                    new_id, item[1], item[2], item[3], item[4], item[5],
                    1 if item[7] else 0,
                ))
                id_map[item[0]] = cursor.fetchone()[0]
            for item in items:
                source_id = item[6]
                if source_id and source_id in id_map:
                    cursor.execute("""
                        UPDATE inspection_items
                        SET total_of_item_id = ?
                        WHERE id = ?
                    """, (id_map[source_id], id_map[item[0]]))
            created.append({"id": new_id, "name": name, "unit_no": unit_no})

        conn.commit()
        return {
            "status": "ok",
            "item_count": len(items),
            "created": created,
        }
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        cursor.close()
        conn.close()


# ================================
# GET：設備一覧取得
# ================================
@router.get("/")
def get_equipments(process_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    _ensure_default_skip_column(cursor)
    conn.commit()

    cursor.execute("""
        SELECT id, name, unit_no, management_no, sort_order, default_skip
        FROM equipments
        WHERE process_id = ?
        ORDER BY sort_order
    """, (process_id,))

    rows = cursor.fetchall()

    result = []
    for row in rows:
        result.append({
            "id": row[0],
            "name": row[1],
            "unit_no": row[2],
            "management_no": row[3],
            "sort_order": row[4],
            "default_skip": _row_default_skip(row, 5),
        })

    cursor.close()
    conn.close()

    return result


def _fmt_date(dt) -> str:
    return dt.isoformat() if hasattr(dt, "isoformat") else str(dt)


def _fetch_equipments_list(cursor, process_id: int) -> list:
    cursor.execute("""
        SELECT id, name, unit_no, management_no, sort_order, default_skip
        FROM equipments
        WHERE process_id = ?
        ORDER BY sort_order
    """, (process_id,))
    return [
        {
            "id": row[0],
            "name": row[1],
            "unit_no": row[2],
            "management_no": row[3],
            "sort_order": row[4],
            "default_skip": _row_default_skip(row, 5),
        }
        for row in cursor.fetchall()
    ]


def _fetch_items_by_process(cursor, process_id: int) -> list:
    cursor.execute("""
        SELECT i.id, i.equipment_id, i.name, i.type, i.min_value, i.max_value
        FROM inspection_items i
        INNER JOIN equipments e ON e.id = i.equipment_id
        WHERE e.process_id = ?
        ORDER BY i.equipment_id, i.id
    """, (process_id,))
    return [
        {
            "id": row[0],
            "equipment_id": row[1],
            "name": row[2],
            "type": row[3],
            "min_value": row[4],
            "max_value": row[5],
        }
        for row in cursor.fetchall()
    ]


def _fetch_results_by_process(cursor, process_id: int, d_from: date, d_to: date) -> list:
    cursor.execute("""
        SELECT r.id, r.equipment_id, r.item_id, r.date, r.value
        FROM inspection_results r
        INNER JOIN equipments e ON e.id = r.equipment_id
        WHERE e.process_id = ? AND r.date >= ? AND r.date <= ?
        ORDER BY r.date, r.equipment_id, r.id
    """, (process_id, d_from, d_to))
    return [
        {
            "id": row[0],
            "equipment_id": row[1],
            "item_id": row[2],
            "date": _fmt_date(row[3]),
            "value": row[4],
        }
        for row in cursor.fetchall()
    ]


def _fetch_skips_range(cursor, process_id: int, d_from: date, d_to: date) -> list:
    cursor.execute("""
        SELECT s.equipment_id, s.skip_date
        FROM equipment_day_skip s
        INNER JOIN equipments e ON e.id = s.equipment_id
        WHERE e.process_id = ? AND s.skip_date >= ? AND s.skip_date <= ?
    """, (process_id, d_from, d_to))
    return [
        {"equipment_id": row[0], "date": _fmt_date(row[1])}
        for row in cursor.fetchall()
    ]


def _fetch_uses_range(cursor, process_id: int, d_from: date, d_to: date) -> list:
    cursor.execute("""
        SELECT u.equipment_id, u.use_date
        FROM equipment_day_use u
        INNER JOIN equipments e ON e.id = u.equipment_id
        WHERE e.process_id = ? AND u.use_date >= ? AND u.use_date <= ?
    """, (process_id, d_from, d_to))
    return [
        {"equipment_id": row[0], "date": _fmt_date(row[1])}
        for row in cursor.fetchall()
    ]


def _fetch_day_bundle_sets(cursor, process_id: int, target: date):
    """設備・結果・skip・use を1往復で取得"""
    cursor.execute("""
        SELECT id, name, unit_no, management_no, sort_order, default_skip
        FROM equipments
        WHERE process_id = ?
        ORDER BY sort_order;

        SELECT r.id, r.equipment_id, r.item_id, r.date, r.value
        FROM inspection_results r
        INNER JOIN equipments e ON e.id = r.equipment_id
        WHERE e.process_id = ? AND r.date = ?
        ORDER BY r.equipment_id, r.id;

        SELECT s.equipment_id, s.skip_date
        FROM equipment_day_skip s
        INNER JOIN equipments e ON e.id = s.equipment_id
        WHERE e.process_id = ? AND s.skip_date = ?;

        SELECT u.equipment_id, u.use_date
        FROM equipment_day_use u
        INNER JOIN equipments e ON e.id = u.equipment_id
        WHERE e.process_id = ? AND u.use_date = ?;
    """, (process_id, process_id, target, process_id, target, process_id, target))

    equipments = [
        {
            "id": row[0],
            "name": row[1],
            "unit_no": row[2],
            "management_no": row[3],
            "sort_order": row[4],
            "default_skip": _row_default_skip(row, 5),
        }
        for row in cursor.fetchall()
    ]
    cursor.nextset()
    results = [
        {
            "id": row[0],
            "equipment_id": row[1],
            "item_id": row[2],
            "date": _fmt_date(row[3]),
            "value": row[4],
        }
        for row in cursor.fetchall()
    ]
    cursor.nextset()
    skips = [
        {"equipment_id": row[0], "date": _fmt_date(row[1])}
        for row in cursor.fetchall()
    ]
    cursor.nextset()
    uses = [
        {"equipment_id": row[0], "date": _fmt_date(row[1])}
        for row in cursor.fetchall()
    ]
    return equipments, results, skips, uses


def _fetch_calendar_bundle_sets(cursor, process_id: int, d_from: date, d_to: date):
    """カレンダー用データを1往復で取得"""
    cursor.execute("""
        SELECT id, name, unit_no, management_no, sort_order, default_skip
        FROM equipments
        WHERE process_id = ?
        ORDER BY sort_order;

        SELECT i.id, i.equipment_id, i.name, i.type, i.min_value, i.max_value
        FROM inspection_items i
        INNER JOIN equipments e ON e.id = i.equipment_id
        WHERE e.process_id = ?
        ORDER BY i.equipment_id, i.id;

        SELECT r.id, r.equipment_id, r.item_id, r.date, r.value
        FROM inspection_results r
        INNER JOIN equipments e ON e.id = r.equipment_id
        WHERE e.process_id = ? AND r.date >= ? AND r.date <= ?
        ORDER BY r.date, r.equipment_id, r.id;

        SELECT s.equipment_id, s.skip_date
        FROM equipment_day_skip s
        INNER JOIN equipments e ON e.id = s.equipment_id
        WHERE e.process_id = ? AND s.skip_date >= ? AND s.skip_date <= ?;

        SELECT u.equipment_id, u.use_date
        FROM equipment_day_use u
        INNER JOIN equipments e ON e.id = u.equipment_id
        WHERE e.process_id = ? AND u.use_date >= ? AND u.use_date <= ?;
    """, (
        process_id,
        process_id,
        process_id, d_from, d_to,
        process_id, d_from, d_to,
        process_id, d_from, d_to,
    ))

    equipments = [
        {
            "id": row[0],
            "name": row[1],
            "unit_no": row[2],
            "management_no": row[3],
            "sort_order": row[4],
            "default_skip": _row_default_skip(row, 5),
        }
        for row in cursor.fetchall()
    ]
    cursor.nextset()
    items = [
        {
            "id": row[0],
            "equipment_id": row[1],
            "name": row[2],
            "type": row[3],
            "min_value": row[4],
            "max_value": row[5],
        }
        for row in cursor.fetchall()
    ]
    cursor.nextset()
    results = [
        {
            "id": row[0],
            "equipment_id": row[1],
            "item_id": row[2],
            "date": _fmt_date(row[3]),
            "value": row[4],
        }
        for row in cursor.fetchall()
    ]
    cursor.nextset()
    skips = [
        {"equipment_id": row[0], "date": _fmt_date(row[1])}
        for row in cursor.fetchall()
    ]
    cursor.nextset()
    uses = [
        {"equipment_id": row[0], "date": _fmt_date(row[1])}
        for row in cursor.fetchall()
    ]
    return equipments, items, results, skips, uses


# ================================
# カレンダー用：工程×期間のデータを1回で返す
# ================================
@router.get("/calendar_bundle")
def get_calendar_bundle(
    process_id: int,
    from_date: str = Query(..., alias="from"),
    to_date: str = Query(..., alias="to"),
):
    d_from = _parse_ymd(from_date)
    d_to = _parse_ymd(to_date)
    if d_to < d_from:
        raise HTTPException(status_code=400, detail="'to' must be >= 'from'")

    conn = get_connection()
    cursor = conn.cursor()
    _ensure_schema_once(conn, cursor)

    today = date.today()
    auto_applied: list = []
    if d_from <= today <= d_to:
        auto_applied = _apply_auto_skip_from_previous_day(cursor, process_id, today)
        if auto_applied:
            conn.commit()

    equipments, items, results, skips, uses = _fetch_calendar_bundle_sets(
        cursor, process_id, d_from, d_to
    )

    cursor.close()
    conn.close()

    return {
        "equipments": equipments,
        "items": items,
        "results": results,
        "skips": skips,
        "uses": uses,
        "auto_applied_equipment_ids": auto_applied,
    }


# ================================
# 設備一覧用：工程×1日のデータを1回で返す
# ================================
@router.get("/day_bundle")
def get_day_bundle(
    process_id: int,
    date_str: str = Query(..., alias="date"),
):
    target = _parse_ymd(date_str)

    conn = get_connection()
    cursor = conn.cursor()
    _ensure_schema_once(conn, cursor)

    auto_applied: list = []
    if target == date.today():
        auto_applied = _apply_auto_skip_from_previous_day(cursor, process_id, target)
        if auto_applied:
            conn.commit()

    equipments, results, skips, uses = _fetch_day_bundle_sets(cursor, process_id, target)

    cursor.close()
    conn.close()

    return {
        "equipments": equipments,
        "results": results,
        "skips": skips,
        "uses": uses,
        "auto_applied_equipment_ids": auto_applied,
    }


# ================================
# POST：使用した日を登録（今回追加）
# ================================
@router.post("/equipment_usage")
def add_usage(data: EquipmentUsageCreate):
    conn = get_connection()
    cursor = conn.cursor()
    _ensure_equipment_day_skip_table(cursor)
    _ensure_equipment_day_use_table(cursor)

    cursor.execute("""
        DELETE FROM equipment_day_skip
        WHERE equipment_id = ? AND skip_date = ?
    """, (data.equipment_id, data.date))

    cursor.execute("""
        INSERT INTO equipment_usage (equipment_id, date)
        VALUES (?, ?)
    """, (data.equipment_id, data.date))

    cursor.execute("""
        SELECT 1 FROM equipment_day_use
        WHERE equipment_id = ? AND use_date = ?
    """, (data.equipment_id, data.date))
    if not cursor.fetchone():
        cursor.execute("""
            INSERT INTO equipment_day_use (equipment_id, use_date)
            VALUES (?, ?)
        """, (data.equipment_id, data.date))

    conn.commit()
    cursor.close()
    conn.close()

    return {"status": "ok"}


# ================================
# 本日使用しない（スキップ）登録・解除・取得
# ================================
@router.get("/equipment_skip")
def get_equipment_skips(
    process_id: int,
    date: Optional[str] = Query(None),
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
):
    conn = get_connection()
    cursor = conn.cursor()
    _ensure_equipment_day_skip_table(cursor)
    conn.commit()

    if date:
        target = _parse_ymd(date)
        cursor.execute("""
            SELECT s.equipment_id, s.skip_date
            FROM equipment_day_skip s
            INNER JOIN equipments e ON e.id = s.equipment_id
            WHERE e.process_id = ? AND s.skip_date = ?
        """, (process_id, target))
    elif from_date and to_date:
        d_from = _parse_ymd(from_date)
        d_to = _parse_ymd(to_date)
        cursor.execute("""
            SELECT s.equipment_id, s.skip_date
            FROM equipment_day_skip s
            INNER JOIN equipments e ON e.id = s.equipment_id
            WHERE e.process_id = ? AND s.skip_date >= ? AND s.skip_date <= ?
        """, (process_id, d_from, d_to))
    else:
        cursor.close()
        conn.close()
        raise HTTPException(
            status_code=400,
            detail="Specify date=YYYY-MM-DD or from= and to=",
        )

    rows = cursor.fetchall()
    skips = []
    for row in rows:
        dt = row[1]
        skips.append({
            "equipment_id": row[0],
            "date": dt.isoformat() if hasattr(dt, "isoformat") else str(dt),
        })

    cursor.close()
    conn.close()
    return skips


def _has_inspection_results_on_date(cursor, equipment_id: int, target: date) -> bool:
    cursor.execute("""
        SELECT TOP 1 1
        FROM inspection_results
        WHERE equipment_id = ?
          AND date = ?
          AND value IS NOT NULL
          AND LTRIM(RTRIM(CAST(value AS NVARCHAR(4000)))) <> ''
    """, (equipment_id, target))
    return cursor.fetchone() is not None


def _fetch_day_id_set(cursor, table: str, date_col: str, process_id: int, target: date) -> set:
    cursor.execute(f"""
        SELECT t.equipment_id
        FROM {table} t
        INNER JOIN equipments e ON e.id = t.equipment_id
        WHERE e.process_id = ? AND t.{date_col} = ?
    """, (process_id, target))
    return {row[0] for row in cursor.fetchall()}


def _is_equipment_skipped_on_date(eq: dict, skip_ids: set, use_ids: set) -> bool:
    eid = eq["id"]
    if eid in use_ids:
        return False
    if eid in skip_ids:
        return True
    return bool(eq.get("default_skip"))


def _apply_auto_skip_from_previous_day(cursor, process_id: int, target: date) -> list:
    """前日が点検対象かつ未点検だった設備を、当日「使用しない」に自動登録する（1クエリ化）"""
    prev = target - timedelta(days=1)

    cursor.execute("""
        INSERT INTO equipment_day_skip (equipment_id, skip_date)
        OUTPUT INSERTED.equipment_id
        SELECT e.id, ?
        FROM equipments e
        WHERE e.process_id = ?
          AND ISNULL(e.default_skip, 0) = 0
          AND NOT EXISTS (
              SELECT 1 FROM equipment_day_use u
              WHERE u.equipment_id = e.id AND u.use_date = ?
          )
          AND NOT EXISTS (
              SELECT 1 FROM equipment_day_skip s
              WHERE s.equipment_id = e.id AND s.skip_date = ?
          )
          AND NOT EXISTS (
              SELECT 1 FROM inspection_results r
              WHERE r.equipment_id = e.id AND r.date = ?
                AND r.value IS NOT NULL
                AND LTRIM(RTRIM(CAST(r.value AS NVARCHAR(4000)))) <> ''
          )
          AND NOT EXISTS (
              SELECT 1 FROM inspection_results r
              WHERE r.equipment_id = e.id AND r.date = ?
                AND r.value IS NOT NULL
                AND LTRIM(RTRIM(CAST(r.value AS NVARCHAR(4000)))) <> ''
          )
          -- 前日は点検対象だった（スキップ扱いではなかった）
          AND (
              EXISTS (
                  SELECT 1 FROM equipment_day_use u
                  WHERE u.equipment_id = e.id AND u.use_date = ?
              )
              OR NOT EXISTS (
                  SELECT 1 FROM equipment_day_skip s
                  WHERE s.equipment_id = e.id AND s.skip_date = ?
              )
          )
    """, (target, process_id, target, target, target, prev, prev, prev))

    return [row[0] for row in cursor.fetchall()]


_schema_ready = False
_schema_lock = __import__("threading").Lock()


def _ensure_schema_once(conn, cursor):
    """CREATE/ALTER チェックはプロセス内で1回だけ（毎回の往復を避ける）"""
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        _ensure_default_skip_column(cursor)
        _ensure_equipment_day_skip_table(cursor)
        _ensure_equipment_day_use_table(cursor)
        _commit_schema(conn, cursor)
        _schema_ready = True


@router.post("/equipment_skip/auto_from_previous_day")
def auto_skip_from_previous_day(
    process_id: int,
    date: str = Query(...),
):
    """前日未点検の設備を当日「本日は使用しない」へ自動登録（当日分のみ）"""
    target = _parse_ymd(date)
    conn = get_connection()
    cursor = conn.cursor()
    _ensure_equipment_day_skip_table(cursor)
    _ensure_equipment_day_use_table(cursor)
    _ensure_default_skip_column(cursor)
    _commit_schema(conn, cursor)

    applied = _apply_auto_skip_from_previous_day(cursor, process_id, target)
    conn.commit()
    cursor.close()
    conn.close()
    return {"status": "ok", "applied_equipment_ids": applied}


@router.post("/equipment_skip")
def add_equipment_skip(data: EquipmentSkipCreate):
    conn = get_connection()
    cursor = conn.cursor()
    _ensure_equipment_day_skip_table(cursor)
    _ensure_equipment_day_use_table(cursor)
    _commit_schema(conn, cursor)

    if _has_inspection_results_on_date(cursor, data.equipment_id, data.date):
        cursor.close()
        conn.close()
        raise HTTPException(
            status_code=400,
            detail="点検結果が登録されているため「本日は使用しない」にできません",
        )

    cursor.execute("""
        SELECT 1 FROM equipment_day_skip
        WHERE equipment_id = ? AND skip_date = ?
    """, (data.equipment_id, data.date))

    if not cursor.fetchone():
        cursor.execute("""
            INSERT INTO equipment_day_skip (equipment_id, skip_date)
            VALUES (?, ?)
        """, (data.equipment_id, data.date))

    cursor.execute("""
        DELETE FROM equipment_day_use
        WHERE equipment_id = ? AND use_date = ?
    """, (data.equipment_id, data.date))

    conn.commit()
    cursor.close()
    conn.close()
    return {"status": "ok"}


@router.delete("/equipment_skip")
def delete_equipment_skip(equipment_id: int, date: str = Query(...)):
    target = _parse_ymd(date)
    conn = get_connection()
    cursor = conn.cursor()
    _ensure_equipment_day_skip_table(cursor)
    _commit_schema(conn, cursor)

    cursor.execute("""
        DELETE FROM equipment_day_skip
        WHERE equipment_id = ? AND skip_date = ?
    """, (equipment_id, target))

    conn.commit()
    cursor.close()
    conn.close()
    return {"status": "deleted"}


class EquipmentUseCreate(BaseModel):
    equipment_id: int
    date: date


@router.get("/equipment_use")
def get_equipment_uses(
    process_id: int,
    date: Optional[str] = Query(None),
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
):
    conn = get_connection()
    cursor = conn.cursor()
    _ensure_equipment_day_use_table(cursor)
    conn.commit()

    if date:
        target = _parse_ymd(date)
        cursor.execute("""
            SELECT u.equipment_id, u.use_date
            FROM equipment_day_use u
            INNER JOIN equipments e ON e.id = u.equipment_id
            WHERE e.process_id = ? AND u.use_date = ?
        """, (process_id, target))
    elif from_date and to_date:
        d_from = _parse_ymd(from_date)
        d_to = _parse_ymd(to_date)
        cursor.execute("""
            SELECT u.equipment_id, u.use_date
            FROM equipment_day_use u
            INNER JOIN equipments e ON e.id = u.equipment_id
            WHERE e.process_id = ? AND u.use_date >= ? AND u.use_date <= ?
        """, (process_id, d_from, d_to))
    else:
        cursor.close()
        conn.close()
        raise HTTPException(
            status_code=400,
            detail="Specify date=YYYY-MM-DD or from= and to=",
        )

    rows = cursor.fetchall()
    uses = []
    for row in rows:
        dt = row[1]
        uses.append({
            "equipment_id": row[0],
            "date": dt.isoformat() if hasattr(dt, "isoformat") else str(dt),
        })

    cursor.close()
    conn.close()
    return uses


@router.post("/equipment_use")
def add_equipment_use(data: EquipmentUseCreate):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        _ensure_equipment_day_use_table(cursor)
        _ensure_equipment_day_skip_table(cursor)
        _commit_schema(conn, cursor)

        cursor.execute("""
            DELETE FROM equipment_day_skip
            WHERE equipment_id = ? AND skip_date = ?
        """, (data.equipment_id, data.date))

        cursor.execute("""
            SELECT 1 FROM equipment_day_use
            WHERE equipment_id = ? AND use_date = ?
        """, (data.equipment_id, data.date))

        if not cursor.fetchone():
            cursor.execute("""
                INSERT INTO equipment_day_use (equipment_id, use_date)
                VALUES (?, ?)
            """, (data.equipment_id, data.date))

        conn.commit()
        return {"status": "ok"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        cursor.close()
        conn.close()


@router.delete("/equipment_use")
def delete_equipment_use(equipment_id: int, date: str = Query(...)):
    target = _parse_ymd(date)
    conn = get_connection()
    cursor = conn.cursor()
    _ensure_equipment_day_use_table(cursor)
    _commit_schema(conn, cursor)

    cursor.execute("""
        DELETE FROM equipment_day_use
        WHERE equipment_id = ? AND use_date = ?
    """, (equipment_id, target))

    conn.commit()
    cursor.close()
    conn.close()
    return {"status": "deleted"}


# ================================
# DELETE：設備削除（/{equipment_id} より前に固定パスを置くこと）
# ================================
@router.delete("/{equipment_id}")
def delete_equipment(equipment_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    _ensure_equipment_day_skip_table(cursor)
    _ensure_equipment_day_use_table(cursor)

    try:
        cursor.execute("SELECT id FROM equipments WHERE id = ?", (equipment_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="設備が見つかりません")

        cursor.execute(
            "DELETE FROM inspection_results WHERE equipment_id = ?",
            (equipment_id,),
        )
        cursor.execute(
            "DELETE FROM inspection_results WHERE item_id IN (SELECT id FROM inspection_items WHERE equipment_id = ?)",
            (equipment_id,),
        )
        try:
            cursor.execute(
                "DELETE FROM inspection_total_resets WHERE equipment_id = ?",
                (equipment_id,),
            )
        except Exception:
            pass
        cursor.execute(
            "DELETE FROM inspection_items WHERE equipment_id = ?",
            (equipment_id,),
        )
        cursor.execute(
            "DELETE FROM equipment_day_skip WHERE equipment_id = ?",
            (equipment_id,),
        )
        cursor.execute(
            "DELETE FROM equipment_day_use WHERE equipment_id = ?",
            (equipment_id,),
        )
        try:
            cursor.execute(
                "DELETE FROM equipment_usage WHERE equipment_id = ?",
                (equipment_id,),
            )
        except Exception:
            pass

        cursor.execute("DELETE FROM equipments WHERE id = ?", (equipment_id,))

        conn.commit()
        return {"status": "deleted"}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        cursor.close()
        conn.close()


# ================================
# GET：設備詳細取得（今回追加）
# ================================
@router.put("/sort_order")
def update_sort_order(ids: list[int] = Body(...)):
    print("RECEIVED:", ids)
    conn = get_connection()
    cursor = conn.cursor()

    for index, equipment_id in enumerate(ids):
        cursor.execute("""
            UPDATE equipments
            SET sort_order = ?
            WHERE id = ?
        """, (index, equipment_id))

    conn.commit()
    cursor.close()
    conn.close()

    return {"status": "ok"}
@router.get("/{equipment_id}")
def get_equipment_detail(equipment_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    _ensure_default_skip_column(cursor)
    conn.commit()

    cursor.execute("""
        SELECT id, name, unit_no, management_no, process_id, default_skip
        FROM equipments
        WHERE id = ?
    """, (equipment_id,))

    row = cursor.fetchone()

    cursor.close()
    conn.close()

    if row:
        return {
            "id": row[0],
            "name": row[1],
            "unit_no": row[2],
            "management_no": row[3],
            "process_id": row[4],
            "default_skip": _row_default_skip(row, 5),
        }
    else:
        return {"error": "not found"}


@router.put("/{equipment_id}")
def update_equipment(
    equipment_id: int,
    name: str,
    unit_no: str = None,
    management_no: str = None,
    default_skip: bool = False,
):
    conn = get_connection()
    cursor = conn.cursor()
    _ensure_default_skip_column(cursor)
    conn.commit()

    cursor.execute("""
        UPDATE equipments
        SET name = ?, unit_no = ?, management_no = ?, default_skip = ?
        WHERE id = ?
    """, (name, unit_no, management_no, 1 if default_skip else 0, equipment_id))

    conn.commit()
    cursor.close()
    conn.close()

    return {"status": "updated"}






# ================================
# GET：点検結果取得（新規追加）
# - date が無ければ空配列を返す（今日にフォールバックしない）
# - date は YYYY-MM-DD で検証
# - DB のカラム名はプロジェクトに合わせて調整してください
# ================================
@router.get("/inspection_results/")
def get_inspection_results(equipment_id: int, date: Optional[str] = Query(None)):
    # デバッグログ（開発環境のみ）
    print("GET /inspection_results/ params:", {"equipment_id": equipment_id, "date": date})

    # date が無ければ空配列を返す（今日にフォールバックしない）
    if not date or date.strip() == "" or date in ("undefined", "null"):
        return []

    # date のフォーマット検証（YYYY-MM-DD）
    try:
        target_date = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")

    conn = get_connection()
    cursor = conn.cursor()

    # ここで使用しているカラム名は 'inspection_date' を想定しています。
    # 実際のテーブル定義が異なる場合は 'inspection_date' を適切なカラム名に置き換えてください。
    cursor.execute("""
        SELECT id, equipment_id, item_id, value, inspection_date
        FROM inspection_results
        WHERE equipment_id = ? AND inspection_date = ?
        ORDER BY id
    """, (equipment_id, target_date))

    rows = cursor.fetchall()

    result = []
    for row in rows:
        result.append({
            "id": row[0],
            "equipment_id": row[1],
            "item_id": row[2],
            "value": row[3],
            # 日付は文字列で返す（フロントが期待する形式に合わせてください）
            "inspection_date": row[4].isoformat() if hasattr(row[4], "isoformat") else str(row[4])
        })

    cursor.close()
    conn.close()

    return result