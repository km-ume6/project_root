from fastapi import APIRouter, HTTPException
from backend.db_connector import get_connection
router = APIRouter(prefix='/inspection_items')
from pydantic import BaseModel

class InspectionItemCreate(BaseModel):
    equipment_id: int
    name: str
    type: str
    min_value: float | None = None
    max_value: float | None = None
    total_of_item_id: int | None = None
    reset_at_limit: bool = False


def ensure_total_schema(conn, cursor):
    """累計の参照先と、上限到達の翌日からリセットする設定。"""
    cursor.execute("""
        IF COL_LENGTH('inspection_items', 'total_of_item_id') IS NULL
            ALTER TABLE inspection_items ADD total_of_item_id INT NULL
    """)
    cursor.execute("""
        IF COL_LENGTH('inspection_items', 'reset_at_limit') IS NULL
            ALTER TABLE inspection_items ADD reset_at_limit BIT NOT NULL
                CONSTRAINT DF_inspection_items_reset_at_limit DEFAULT 0
    """)
    cursor.execute("""
        IF NOT EXISTS (SELECT * FROM sys.tables WHERE name = 'inspection_total_resets')
        BEGIN
            CREATE TABLE inspection_total_resets (
                id INT IDENTITY(1,1) PRIMARY KEY,
                equipment_id INT NOT NULL,
                item_id INT NOT NULL,
                reset_date DATE NOT NULL,
                CONSTRAINT UQ_inspection_total_resets UNIQUE (equipment_id, item_id, reset_date)
            )
        END
    """)
    conn.commit()


def _item_fields(row, with_equipment=False):
    offset = 1 if with_equipment else 0
    total_of = row[5 + offset]
    return {
        "id": row[0],
        "equipment_id": row[1] if with_equipment else None,
        "name": row[1 + offset],
        "type": row[2 + offset],
        "min_value": row[3 + offset],
        "max_value": row[4 + offset],
        "total_of_item_id": int(total_of) if total_of is not None else None,
        "reset_at_limit": bool(row[6 + offset]),
    }


def _validate_total_link(cursor, equipment_id: int, item_id: int | None, total_of_item_id: int | None, item_type: str):
    if item_type != "numeric":
        return None, False
    if total_of_item_id is None:
        return None, False
    if item_id is not None and total_of_item_id == item_id:
        raise HTTPException(status_code=400, detail="累計の参照先に自分自身は指定できません")
    cursor.execute("""
        SELECT equipment_id, type, total_of_item_id
        FROM inspection_items
        WHERE id = ?
    """, (total_of_item_id,))
    row = cursor.fetchone()
    if not row or int(row[0]) != int(equipment_id):
        raise HTTPException(status_code=400, detail="累計にする測定数は、同じ設備の項目から選んでください")
    if row[1] != "numeric":
        raise HTTPException(status_code=400, detail="累計にする項目は数値にしてください")
    if row[2] is not None:
        raise HTTPException(status_code=400, detail="累計項目を、さらに別の累計の元にはできません")
    return total_of_item_id, True


@router.get("/")
def get_inspection_items(equipment_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    ensure_total_schema(conn, cursor)

    cursor.execute("""
        SELECT id, name, type, min_value, max_value, total_of_item_id, reset_at_limit
        FROM inspection_items
        WHERE equipment_id = ?
    """, (equipment_id,))

    result = []
    for row in cursor.fetchall():
        item = _item_fields(row, with_equipment=False)
        item.pop("equipment_id", None)
        result.append(item)

    cursor.close()
    conn.close()

    return result


@router.get("/by_process")
def get_inspection_items_by_process(process_id: int):
    """工程に属する全設備の点検項目を一括取得"""
    conn = get_connection()
    cursor = conn.cursor()

    ensure_total_schema(conn, cursor)
    cursor.execute("""
        SELECT i.id, i.equipment_id, i.name, i.type, i.min_value, i.max_value,
               i.total_of_item_id, i.reset_at_limit
        FROM inspection_items i
        INNER JOIN equipments e ON e.id = i.equipment_id
        WHERE e.process_id = ?
        ORDER BY i.equipment_id, i.id
    """, (process_id,))

    result = []
    for row in cursor.fetchall():
        result.append(_item_fields(row, with_equipment=True))

    cursor.close()
    conn.close()
    return result


@router.post("/")
def add_inspection_item(item: InspectionItemCreate):
    conn = get_connection()
    cursor = conn.cursor()
    ensure_total_schema(conn, cursor)
    link, _linked = _validate_total_link(cursor, item.equipment_id, None, item.total_of_item_id, item.type)
    reset_at_limit = bool(item.reset_at_limit) if link else False

    cursor.execute("""
        INSERT INTO inspection_items
            (equipment_id, name, type, min_value, max_value, total_of_item_id, reset_at_limit)
        OUTPUT INSERTED.id
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (
        item.equipment_id, item.name, item.type, item.min_value, item.max_value,
        link, 1 if reset_at_limit else 0,
    ))

    new_id = cursor.fetchone()[0]

    conn.commit()
    cursor.close()
    conn.close()

    return {"status": "ok", "item_id": new_id}



@router.get("/{item_id}")
def get_inspection_item(item_id: int):
    conn = get_connection()
    cursor = conn.cursor()

    ensure_total_schema(conn, cursor)
    cursor.execute("""
        SELECT id, equipment_id, name, type, min_value, max_value, total_of_item_id, reset_at_limit
        FROM inspection_items
        WHERE id = ?
    """, (item_id,))

    row = cursor.fetchone()

    cursor.close()
    conn.close()

    if not row:
        return {"error": "Item not found"}

    return _item_fields(row, with_equipment=True)
class InspectionItemUpdate(BaseModel):
    name: str
    type: str
    min_value: float | None = None
    max_value: float | None = None
    total_of_item_id: int | None = None
    reset_at_limit: bool = False

@router.put("/{item_id}")
def update_inspection_item(item_id: int, item: InspectionItemUpdate):
    conn = get_connection()
    cursor = conn.cursor()
    ensure_total_schema(conn, cursor)
    cursor.execute("SELECT equipment_id FROM inspection_items WHERE id = ?", (item_id,))
    current = cursor.fetchone()
    if not current:
        cursor.close()
        conn.close()
        raise HTTPException(status_code=404, detail="点検項目が見つかりません")
    link, _linked = _validate_total_link(cursor, int(current[0]), item_id, item.total_of_item_id, item.type)
    reset_at_limit = bool(item.reset_at_limit) if link else False

    cursor.execute("""
        UPDATE inspection_items
        SET name = ?, type = ?, min_value = ?, max_value = ?,
            total_of_item_id = ?, reset_at_limit = ?
        WHERE id = ?
    """, (item.name, item.type, item.min_value, item.max_value, link, 1 if reset_at_limit else 0, item_id))
    if not link:
        cursor.execute("DELETE FROM inspection_total_resets WHERE item_id = ?", (item_id,))

    conn.commit()
    cursor.close()
    conn.close()

    return {"status": "updated"}
@router.delete("/{item_id}")
def delete_inspection_item(item_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    ensure_total_schema(conn, cursor)

    cursor.execute("""
        UPDATE inspection_items
        SET total_of_item_id = NULL, reset_at_limit = 0
        WHERE total_of_item_id = ?
    """, (item_id,))
    cursor.execute("DELETE FROM inspection_total_resets WHERE item_id = ?", (item_id,))
    cursor.execute("DELETE FROM inspection_items WHERE id = ?", (item_id,))
    conn.commit()

    cursor.close()
    conn.close()

    return {"status": "deleted"}