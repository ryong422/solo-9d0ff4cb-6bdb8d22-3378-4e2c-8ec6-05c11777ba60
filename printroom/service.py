"""打印队列领域逻辑。

纸张编号从 1 开始：第 s 张纸正面是第 2s-1 页，背面是第 2s 页。
奇数页文档的最后一张纸只有正面，背面留白。

状态机：
    queued --start--> printing --卡纸--> jammed --确认停稳--> stopped
    stopped --换机派续单--> printing（备机从首张未完整出纸处续印）
    printing --最后一张完整出纸--> completed
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from . import db

MAX_TITLE = 200
MAX_PAGE_CONTENT = 20000

STATUS_LABELS = {
    "draft": "草稿",
    "ready": "已入队",
    "queued": "排队中",
    "printing": "打印中",
    "jammed": "卡纸待停稳",
    "stopped": "已停稳待换机",
    "completed": "已完成",
    "active": "打印中",
    "complete": "完整出纸",
    "scrapped": "作废",
    "in_progress": "出纸中",
    "initial": "初始派单",
    "continuation": "换机续单",
}

FACE_LABELS = {
    "complete": "完整",
    "scrapped": "作废",
    "in_progress": "待定",
}


class ServiceError(Exception):
    def __init__(self, message: str, status: int = 409, code: str = "conflict"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    return dict(row) if row is not None else None


def _require(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> sqlite3.Row:
    row = conn.execute(sql, args).fetchone()
    if row is None:
        raise ServiceError("记录不存在", status=404, code="not_found")
    return row


def _get_document(conn: sqlite3.Connection, document_id: int) -> sqlite3.Row:
    return _require(conn, "SELECT * FROM documents WHERE id = ?", (document_id,))


def _get_job(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    return _require(conn, "SELECT * FROM jobs WHERE id = ?", (job_id,))


def _current_segment(conn: sqlite3.Connection, job_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM print_segments WHERE job_id = ? ORDER BY id DESC LIMIT 1",
        (job_id,),
    ).fetchone()


def _active_segment(conn: sqlite3.Connection, job_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM print_segments WHERE job_id = ? AND status = 'active' "
        "ORDER BY id DESC LIMIT 1",
        (job_id,),
    ).fetchone()


def _in_progress_attempt(conn: sqlite3.Connection, job_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM sheet_attempts WHERE job_id = ? AND status = 'in_progress' "
        "ORDER BY id DESC LIMIT 1",
        (job_id,),
    ).fetchone()


def _printer_is_free(conn: sqlite3.Connection, printer_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM print_segments WHERE printer_id = ? "
        "AND status IN ('active', 'jammed') LIMIT 1",
        (printer_id,),
    ).fetchone()
    return row is None


def _require_printer(conn: sqlite3.Connection, printer_id: str) -> sqlite3.Row:
    return _require(conn, "SELECT * FROM printers WHERE id = ?", (printer_id,))


def max_face_ordinal(conn: sqlite3.Connection, printer_id: str, exclude_attempt: Optional[int] = None) -> int:
    """该打印机出过的最大印面序号。

    出纸记录是唯一的印面来源，机身读数只用于核对。注意 SQLite 对
    `COALESCE(MAX(a), MAX(b))` 在空表上不返回行，所以两条聚合分开取。
    """
    clause = " AND id != ?" if exclude_attempt is not None else ""
    args: tuple = (printer_id, exclude_attempt) if exclude_attempt is not None else (printer_id,)
    row = conn.execute(
        f"SELECT COALESCE(MAX(front_face_ordinal), 0) AS f, "
        f"COALESCE(MAX(back_face_ordinal), 0) AS b "
        f"FROM sheet_attempts WHERE printer_id = ?{clause}",
        args,
    ).fetchone()
    return max(row["f"] or 0, row["b"] or 0)


def _assign_face_ordinals(conn: sqlite3.Connection, attempt_id: int) -> None:
    """为本次新出的面分配序号，作为两次抄数之间圈定区间的依据。

    每出一面就编号一次：本机台的印面按出纸先后严格递增，与机身累计读数
    的增量一一对应，因此两次读数之间可以用序号圈出属于该区间的印面。
    """
    attempt = conn.execute("SELECT * FROM sheet_attempts WHERE id = ?", (attempt_id,)).fetchone()
    if attempt is None:
        return
    for side in ("front", "back"):
        if attempt[f"{side}_printed"] and attempt[f"{side}_face_ordinal"] is None:
            base = max_face_ordinal(conn, attempt["printer_id"], attempt["id"])
            # 同一张纸上已经编过号的面也占序号，正反面不能共用同一个号。
            own = max(
                attempt["front_face_ordinal"] or 0,
                attempt["back_face_ordinal"] or 0,
            )
            ordinal = max(base, own) + 1
            conn.execute(
                f"UPDATE sheet_attempts SET {side}_face_ordinal = ? WHERE id = ?",
                (ordinal, attempt["id"]),
            )
            attempt = conn.execute(
                "SELECT * FROM sheet_attempts WHERE id = ?", (attempt["id"],)
            ).fetchone()


def _new_attempt(
    conn: sqlite3.Connection,
    job: sqlite3.Row,
    segment: sqlite3.Row,
    sheet_no: int,
) -> None:
    front_page = 2 * sheet_no - 1
    back_page = 2 * sheet_no if 2 * sheet_no <= job["page_count"] else None
    conn.execute(
        """
        INSERT INTO sheet_attempts
            (job_id, segment_id, sheet_no, printer_id, front_page, back_page,
             required_back, status, started_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'in_progress', ?)
        """,
        (
            job["id"],
            segment["id"],
            sheet_no,
            segment["printer_id"],
            front_page,
            back_page,
            1 if back_page is not None else 0,
            now_iso(),
        ),
    )


def _advance_after_sheet(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    job = _get_job(conn, job_id)
    segment = _current_segment(conn, job_id)
    next_sheet = job["next_sheet"] + 1
    if next_sheet > job["total_sheets"]:
        ts = now_iso()
        conn.execute(
            "UPDATE jobs SET status = 'completed', next_sheet = ?, completed_at = ? WHERE id = ?",
            (next_sheet, ts, job_id),
        )
        conn.execute(
            "UPDATE print_segments SET status = 'completed', ended_at = ? WHERE id = ?",
            (ts, segment["id"]),
        )
    else:
        conn.execute("UPDATE jobs SET next_sheet = ? WHERE id = ?", (next_sheet, job_id))
        _new_attempt(conn, _get_job(conn, job_id), segment, next_sheet)
    return _get_job(conn, job_id)


# --------------------------------------------------------------------------
# 文档录入
# --------------------------------------------------------------------------


def create_document(db_path: str, title: str) -> dict[str, Any]:
    title = (title or "").strip()
    if not title:
        raise ServiceError("请填写文档标题", status=400, code="invalid_title")
    if len(title) > MAX_TITLE:
        raise ServiceError("文档标题过长", status=400, code="invalid_title")
    with db.transaction(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO documents(title, status, page_count, created_at) VALUES (?, 'draft', 0, ?)",
            (title, now_iso()),
        )
        return _document_dict(conn, cur.lastrowid)


def add_page(db_path: str, document_id: int, content: str = "") -> dict[str, Any]:
    content = content or ""
    if len(content) > MAX_PAGE_CONTENT:
        raise ServiceError("页面内容过长", status=400, code="invalid_page")
    with db.transaction(db_path) as conn:
        doc = _get_document(conn, document_id)
        if doc["status"] != "draft":
            raise ServiceError("文档已入队，不能再修改页面")
        page_no = doc["page_count"] + 1
        conn.execute(
            "INSERT INTO document_pages(document_id, page_no, content, added_at) "
            "VALUES (?, ?, ?, ?)",
            (document_id, page_no, content, now_iso()),
        )
        conn.execute(
            "UPDATE documents SET page_count = ? WHERE id = ?", (page_no, document_id)
        )
        return _document_dict(conn, document_id)


def delete_last_page(db_path: str, document_id: int) -> dict[str, Any]:
    with db.transaction(db_path) as conn:
        doc = _get_document(conn, document_id)
        if doc["status"] != "draft":
            raise ServiceError("文档已入队，不能再修改页面")
        if doc["page_count"] == 0:
            raise ServiceError("文档还没有页面", status=400, code="empty_document")
        conn.execute(
            "DELETE FROM document_pages WHERE document_id = ? AND page_no = ?",
            (document_id, doc["page_count"]),
        )
        conn.execute(
            "UPDATE documents SET page_count = ? WHERE id = ?",
            (doc["page_count"] - 1, document_id),
        )
        return _document_dict(conn, document_id)


def finalize_document(db_path: str, document_id: int) -> dict[str, Any]:
    """把草稿提交为打印作业；重复提交返回同一作业。"""
    with db.transaction(db_path) as conn:
        doc = _get_document(conn, document_id)
        existing = conn.execute(
            "SELECT * FROM jobs WHERE document_id = ?", (document_id,)
        ).fetchone()
        if existing is not None:
            return _serialize_job(conn, existing)
        if doc["status"] != "draft":
            raise ServiceError("文档已经入队")
        if doc["page_count"] < 1:
            raise ServiceError("至少录入一页才能入队", status=400, code="empty_document")
        page_count = doc["page_count"]
        total_sheets = (page_count + 1) // 2
        ts = now_iso()
        conn.execute(
            "UPDATE documents SET status = 'ready', finalized_at = ? WHERE id = ?",
            (ts, document_id),
        )
        cur = conn.execute(
            """
            INSERT INTO jobs(document_id, status, page_count, total_sheets,
                             next_sheet, created_at)
            VALUES (?, 'queued', ?, ?, 1, ?)
            """,
            (document_id, page_count, total_sheets, ts),
        )
        job = _get_job(conn, cur.lastrowid)
        return _serialize_job(conn, job)


# --------------------------------------------------------------------------
# 打印机操作
# --------------------------------------------------------------------------


def start_job(db_path: str, job_id: int, printer_id: str) -> dict[str, Any]:
    with db.transaction(db_path) as conn:
        job = _get_job(conn, job_id)
        _require_printer(conn, printer_id)
        if job["status"] != "queued":
            raise ServiceError(f"作业当前为“{STATUS_LABELS.get(job['status'], job['status'])}”，不能开始")
        if not _printer_is_free(conn, printer_id):
            raise ServiceError("该打印机正忙", code="printer_busy")
        ts = now_iso()
        try:
            cur = conn.execute(
                """
                INSERT INTO print_segments(job_id, printer_id, kind, start_sheet,
                                           status, created_at)
                VALUES (?, ?, 'initial', 1, 'active', ?)
                """,
                (job_id, printer_id, ts),
            )
        except sqlite3.IntegrityError:
            raise ServiceError("该打印机正忙", code="printer_busy")
        segment = _require(conn, "SELECT * FROM print_segments WHERE id = ?", (cur.lastrowid,))
        conn.execute(
            "UPDATE jobs SET status = 'printing', started_at = ? WHERE id = ?",
            (ts, job_id),
        )
        _new_attempt(conn, _get_job(conn, job_id), segment, 1)
        return _serialize_job(conn, _get_job(conn, job_id))


def print_side(
    db_path: str,
    job_id: int,
    side: str,
    expected_sheet: Optional[int] = None,
) -> dict[str, Any]:
    """逐面打印当前纸张的正面或背面。"""
    if side not in ("front", "back"):
        raise ServiceError("side 必须是 front 或 back", status=400, code="invalid_side")
    with db.transaction(db_path) as conn:
        job = _get_job(conn, job_id)
        if job["status"] != "printing":
            raise ServiceError("作业不在打印中")
        segment = _active_segment(conn, job_id)
        if segment is None:
            raise ServiceError("找不到进行中的打印段")
        attempt = _in_progress_attempt(conn, job_id)
        if attempt is None:
            raise ServiceError("当前没有待打印的纸张")
        if expected_sheet is not None and expected_sheet != attempt["sheet_no"]:
            raise ServiceError(
                f"页序已变化，当前应打印第 {attempt['sheet_no']} 张",
                code="sheet_mismatch",
            )

        ts = now_iso()
        if side == "front":
            if attempt["front_printed"]:
                raise ServiceError("当前纸张正面已经打印")
            conn.execute(
                "UPDATE sheet_attempts SET front_printed = 1, front_printed_at = ? WHERE id = ?",
                (ts, attempt["id"]),
            )
        else:
            if not attempt["required_back"]:
                raise ServiceError("当前纸张背面留白，无需打印")
            if not attempt["front_printed"]:
                raise ServiceError("必须先打印正面")
            if attempt["back_printed"]:
                raise ServiceError("当前纸张背面已经打印")
            conn.execute(
                "UPDATE sheet_attempts SET back_printed = 1, back_printed_at = ? WHERE id = ?",
                (ts, attempt["id"]),
            )
        # 每出一面立即编号，抄数区间据此圈定。
        _assign_face_ordinals(conn, attempt["id"])

        refreshed = _require(
            conn, "SELECT * FROM sheet_attempts WHERE id = ?", (attempt["id"],)
        )
        complete = bool(refreshed["front_printed"]) and (
            not refreshed["required_back"] or bool(refreshed["back_printed"])
        )
        if complete:
            # 两面都已出纸（或奇数页末张背面留白），这张纸才算完整出纸。
            conn.execute(
                "UPDATE sheet_attempts SET status = 'complete', ended_at = ? WHERE id = ?",
                (ts, attempt["id"]),
            )
            _advance_after_sheet(conn, job_id)
        return _serialize_job(conn, _get_job(conn, job_id))


def report_jam(db_path: str, job_id: int) -> dict[str, Any]:
    """报告卡纸：当前半张作废，原机进入待停稳状态，不派续单。"""
    with db.transaction(db_path) as conn:
        job = _get_job(conn, job_id)
        if job["status"] == "jammed":
            return _serialize_job(conn, job)
        if job["status"] != "printing":
            raise ServiceError("作业不在打印中，无法报告卡纸")
        segment = _active_segment(conn, job_id)
        if segment is None:
            raise ServiceError("找不到进行中的打印段")
        attempt = _in_progress_attempt(conn, job_id)
        ts = now_iso()
        if attempt is not None:
            conn.execute(
                """
                UPDATE sheet_attempts
                   SET status = 'scrapped', scrap_reason = '卡纸，半张作废', ended_at = ?
                 WHERE id = ?
                """,
                (ts, attempt["id"]),
            )
        conn.execute(
            "UPDATE print_segments SET status = 'jammed', ended_at = ?, note = ? WHERE id = ?",
            (ts, "卡纸，等待原机停稳", segment["id"]),
        )
        conn.execute("UPDATE jobs SET status = 'jammed' WHERE id = ?", (job_id,))
        return _serialize_job(conn, _get_job(conn, job_id))


def confirm_stopped(db_path: str, job_id: int) -> dict[str, Any]:
    """原机确认停稳；此前完整出纸的纸张保持有效。"""
    with db.transaction(db_path) as conn:
        job = _get_job(conn, job_id)
        if job["status"] == "stopped":
            return _serialize_job(conn, job)
        if job["status"] != "jammed":
            raise ServiceError("当前没有等待确认停稳的卡纸")
        segment = conn.execute(
            "SELECT * FROM print_segments WHERE job_id = ? AND status = 'jammed' "
            "ORDER BY id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        if segment is None:
            raise ServiceError("找不到待停稳的打印段")
        ts = now_iso()
        # 只改打印段状态；sheet_attempts 里已完整出纸的记录一律保留。
        conn.execute(
            "UPDATE print_segments SET status = 'stopped', ended_at = ?, note = ? WHERE id = ?",
            (ts, "已确认停稳，待换机续印", segment["id"]),
        )
        conn.execute("UPDATE jobs SET status = 'stopped' WHERE id = ?", (job_id,))
        return _serialize_job(conn, _get_job(conn, job_id))


def switch_job(
    db_path: str, job_id: int, printer_id: Optional[str] = None
) -> dict[str, Any]:
    """换机派续单。同一停稳段最多一份续单，重复调用返回同一份。"""
    with db.transaction(db_path) as conn:
        job = _get_job(conn, job_id)
        if job["status"] == "completed":
            raise ServiceError("作业已经完成")
        latest = _current_segment(conn, job_id)
        if latest is None:
            raise ServiceError("作业尚未开始打印")

        if latest["status"] == "jammed":
            raise ServiceError("原机尚未确认停稳，不能派续单", code="not_stopped")
        if latest["status"] == "active" and latest["kind"] == "initial":
            raise ServiceError("当前作业无需换机")
        if latest["status"] == "active":
            # 续单已经在打印，重复换机请求直接返回，不再派第二份。
            return _serialize_job(conn, job)
        if latest["status"] == "stopped" and job["status"] != "stopped":
            raise ServiceError("作业状态与打印段不一致")

        source = latest
        existing = conn.execute(
            "SELECT * FROM print_segments WHERE continued_from = ?", (source["id"],)
        ).fetchone()
        if existing is not None:
            return _serialize_job(conn, job)

        other = "P2" if source["printer_id"] == "P1" else "P1"
        target_id = printer_id or other
        _require_printer(conn, target_id)
        if target_id == source["printer_id"]:
            raise ServiceError("换机必须选择另一台打印机", status=400, code="same_printer")
        if not _printer_is_free(conn, target_id):
            raise ServiceError("备机正忙，无法接收续单", code="printer_busy")

        next_sheet = job["next_sheet"]
        if next_sheet > job["total_sheets"]:
            raise ServiceError("没有待续印的纸张")

        ts = now_iso()
        try:
            cur = conn.execute(
                """
                INSERT INTO print_segments(job_id, printer_id, kind, start_sheet,
                                           status, continued_from, created_at)
                VALUES (?, ?, 'continuation', ?, 'active', ?, ?)
                """,
                (job_id, target_id, next_sheet, source["id"], ts),
            )
        except sqlite3.IntegrityError:
            # 并发重复请求：已由另一个请求派单，取回现有记录。
            existing = conn.execute(
                "SELECT * FROM print_segments WHERE continued_from = ?", (source["id"],)
            ).fetchone()
            if existing is not None:
                return _serialize_job(conn, _get_job(conn, job_id))
            raise ServiceError("备机正忙，无法接收续单", code="printer_busy")

        segment = _require(conn, "SELECT * FROM print_segments WHERE id = ?", (cur.lastrowid,))
        conn.execute("UPDATE jobs SET status = 'printing' WHERE id = ?", (job_id,))
        # 半张已作废，续单从首张未完整出纸处重新打印两面。
        _new_attempt(conn, _get_job(conn, job_id), segment, next_sheet)
        return _serialize_job(conn, _get_job(conn, job_id))


# --------------------------------------------------------------------------
# 抄表与区间核对
# --------------------------------------------------------------------------


def paper_face_counts(conn: sqlite3.Connection, job_id: int) -> dict[int, dict[str, int]]:
    """每张纸的印面：出过的面按当前归类计入，从未出过的面留白不计。

    归类随纸张后续状态更新：完整出纸的全部面记“完整”，作废的已经出过的
    面转“作废”，仍在出纸中的只记已出的面为“待定”。末张留白的背面没有出过，
    因此既不算完整也不算作废。
    """
    counts: dict[int, dict[str, int]] = {}
    for a in conn.execute(
        "SELECT * FROM sheet_attempts WHERE job_id = ? ORDER BY sheet_no, id", (job_id,)
    ):
        bucket = counts.setdefault(a["sheet_no"], {"complete": 0, "scrapped": 0, "in_progress": 0})
        for side in ("front", "back"):
            if not a[f"{side}_printed"]:
                continue
            bucket["complete" if a["status"] == "complete" else
                   "scrapped" if a["status"] == "scrapped" else "in_progress"] += 1
    return counts


def _faces_for_printer(conn: sqlite3.Connection, printer_id: str, job_id: Optional[int] = None) -> list[dict[str, Any]]:
    """按出纸序号取出某台打印机出过的面，附带纸张当前归类与区块标记。"""
    clause = "AND a.job_id = ?" if job_id is not None else ""
    args: tuple = (printer_id, job_id) if job_id is not None else (printer_id,)
    faces: list[dict[str, Any]] = []
    for row in conn.execute(
        f"""
        SELECT a.id, a.job_id, a.sheet_no, a.status, a.front_printed, a.back_printed,
               a.segment_id, d.title,
               a.front_face_ordinal, a.back_face_ordinal
          FROM sheet_attempts a
          JOIN jobs j ON j.id = a.job_id
          JOIN documents d ON d.id = j.document_id
         WHERE a.printer_id = ? {clause}
         ORDER BY a.id
        """,
        args,
    ):
        category = ("complete" if row["status"] == "complete"
                    else "scrapped" if row["status"] == "scrapped" else "in_progress")
        for side, label in (("front", "正面"), ("back", "背面")):
            ordinal = row[f"{side}_face_ordinal"]
            if ordinal is None or not row[f"{side}_printed"]:
                continue
            faces.append({
                "attempt_id": row["id"],
                "job_id": row["job_id"],
                "job_title": row["title"],
                "sheet_no": row["sheet_no"],
                "side": side,
                "side_label": label,
                "face_ordinal": ordinal,
                "category": category,
            })
    faces.sort(key=lambda f: f["face_ordinal"])
    return faces


def system_face_total(conn: sqlite3.Connection, printer_id: str) -> int:
    return conn.execute(
        "SELECT COALESCE(SUM(front_printed + back_printed), 0) "
        "FROM sheet_attempts WHERE printer_id = ?",
        (printer_id,),
    ).fetchone()[0]


def _counts(faces: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "complete": sum(1 for f in faces if f["category"] == "complete"),
        "scrapped": sum(1 for f in faces if f["category"] == "scrapped"),
        "in_progress": sum(1 for f in faces if f["category"] == "in_progress"),
        "total": len(faces),
    }


def start_reading(db_path: str, printer_id: str) -> dict[str, Any]:
    """开始一次抄数：记下这一刻该机的累计出面数，值班员据此抄机身读数。

    同一台机重复点击“开始抄数”会刷新快照，之前那一刻作废。
    """
    with db.transaction(db_path) as conn:
        _require_printer(conn, printer_id)
        faces = system_face_total(conn, printer_id)
        conn.execute(
            "INSERT INTO reading_drafts(printer_id, system_faces, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(printer_id) DO UPDATE SET system_faces = excluded.system_faces, "
            "created_at = excluded.created_at",
            (printer_id, faces, now_iso()),
        )
        row = conn.execute(
            "SELECT d.*, p.name AS printer_name FROM reading_drafts d "
            "JOIN printers p ON p.id = d.printer_id WHERE d.printer_id = ?",
            (printer_id,),
        ).fetchone()
        return _draft_dict(row)


def _draft_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "printer_id": row["printer_id"],
        "printer_name": row["printer_name"],
        "system_faces": row["system_faces"],
        "started_at": row["created_at"],
    }


def _current_drafts(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {
        row["printer_id"]: _draft_dict(row)
        for row in conn.execute(
            "SELECT d.*, p.name AS printer_name FROM reading_drafts d "
            "JOIN printers p ON p.id = d.printer_id"
        )
    }


def submit_reading(db_path: str, printer_id: str, counter: int) -> dict[str, Any]:
    """提交抄数。若该机在抄数之后又出了面，本次不登记，要求重新抄数。

    区间上沿取抄数开始时的系统累计出面数；如果提交时系统值更大，说明
    读数不是同一时点的，直接拒绝（`printer_moved`）。
    """
    if counter < 0:
        raise ServiceError("读数不能为负数", status=400, code="invalid_counter")
    try:
        with db.transaction(db_path) as conn:
            return _submit_reading(conn, printer_id, counter)
    except ServiceError as exc:
        if exc.code == "printer_moved":
            # 事务回滚会把作废快照一起回滚，所以拒绝之后单独清掉快照，
            # 让值班员必须重新点“开始抄数”。
            with db.transaction(db_path) as conn:
                conn.execute("DELETE FROM reading_drafts WHERE printer_id = ?", (printer_id,))
        raise


def _submit_reading(conn: sqlite3.Connection, printer_id: str, counter: int) -> dict[str, Any]:
    _require_printer(conn, printer_id)
    draft = conn.execute(
        "SELECT * FROM reading_drafts WHERE printer_id = ?", (printer_id,)
    ).fetchone()
    faces = system_face_total(conn, printer_id)
    if draft is None:
        raise ServiceError("请先开始抄数，再提交机身读数", code="no_draft")
    if draft["system_faces"] != faces:
        raise ServiceError(
            f"抄数后该机又出了 {faces - draft['system_faces']} 面，本次读数作废；请重新抄数",
            code="printer_moved",
        )
    previous = conn.execute(
        "SELECT * FROM meter_readings WHERE printer_id = ? ORDER BY id DESC LIMIT 1",
        (printer_id,),
    ).fetchone()
    if previous is not None and counter < previous["counter"]:
        raise ServiceError(
            f"读数小于上次记录的 {previous['counter']}，请核实机身读数",
            code="counter_decreased",
        )
    cur = conn.execute(
        "INSERT INTO meter_readings(printer_id, counter, system_faces, recorded_at) "
        "VALUES (?, ?, ?, ?)",
        (printer_id, counter, draft["system_faces"], now_iso()),
    )
    conn.execute("DELETE FROM reading_drafts WHERE printer_id = ?", (printer_id,))
    reading_id = cur.lastrowid
    row = conn.execute(
        """
        SELECT r.*, p.name AS printer_name,
               prev.id AS prev_id, prev.counter AS prev_counter,
               prev.system_faces AS prev_system_faces, prev.recorded_at AS prev_recorded_at
          FROM meter_readings r
          JOIN printers p ON p.id = r.printer_id
          LEFT JOIN meter_readings prev
                 ON prev.id = (SELECT MAX(id) FROM meter_readings
                                WHERE printer_id = r.printer_id AND id < r.id)
         WHERE r.id = ?
        """,
        (reading_id,),
    ).fetchone()
    return _reconcile_dict(conn, _reading_dict(conn, row))


def list_readings(db_path: str) -> dict[str, Any]:
    with db.reading(db_path) as conn:
        rows = conn.execute(
            """
            SELECT r.*, p.name AS printer_name,
                   prev.id AS prev_id, prev.counter AS prev_counter,
                   prev.system_faces AS prev_system_faces, prev.recorded_at AS prev_recorded_at
              FROM meter_readings r
              JOIN printers p ON p.id = r.printer_id
              LEFT JOIN meter_readings prev
                     ON prev.id = (SELECT MAX(id) FROM meter_readings
                                    WHERE printer_id = r.printer_id AND id < r.id)
             ORDER BY r.id
            """
        ).fetchall()
        readings = [_reading_dict(conn, row) for row in rows]
        checkins = [_reconcile_dict(conn, r) for r in readings]
        return {"readings": readings, "checkins": checkins}


def _reading_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    out = {
        "id": row["id"],
        "printer_id": row["printer_id"],
        "printer_name": row["printer_name"],
        "counter": row["counter"],
        "system_faces": row["system_faces"],
        "recorded_at": row["recorded_at"],
        "previous_id": row["prev_id"],
        "previous_counter": row["prev_counter"],
        "previous_system_faces": row["prev_system_faces"],
        "previous_recorded_at": row["prev_recorded_at"],
        "has_interval": row["prev_id"] is not None,
        "label": "首个读数" if row["prev_id"] is None else "区间",
    }
    if row["prev_id"] is None:
        out["delta_counter"] = None
        out["delta_system"] = None
        out["difference"] = None
    else:
        out["delta_counter"] = row["counter"] - row["prev_counter"]
        out["delta_system"] = row["system_faces"] - row["prev_system_faces"]
        out["difference"] = out["delta_system"] - out["delta_counter"]
    return out


def _reconcile_dict(conn: sqlite3.Connection, reading: dict[str, Any]) -> dict[str, Any]:
    """按相邻两次抄数圈定区间，列出完整/作废/待定印面数与系统-机身差。"""
    out = dict(reading)
    if not reading["has_interval"]:
        out["faces"] = []
        out["counts"] = {"complete": 0, "scrapped": 0, "in_progress": 0,
                         "total": 0, "tail_pending": 0}
        out["faces_on_paper"] = 0
        out["classified"] = True
        return out
    low = reading["previous_system_faces"]
    high = reading["system_faces"]
    faces = [
        f for f in _faces_for_printer(conn, reading["printer_id"])
        if f["face_ordinal"] > low and f["face_ordinal"] <= high
    ]
    counts = _counts(faces)
    # 只有该机最新一次抄数之后才出的印面才算“尚未归入区间”。更早的读数后面
    # 已经有新读数，其尾部印面已经归入下一个区间。
    is_latest = conn.execute(
        "SELECT MAX(id) FROM meter_readings WHERE printer_id = ?",
        (reading["printer_id"],),
    ).fetchone()[0] == reading["id"]
    latest = max_face_ordinal(conn, reading["printer_id"])
    if is_latest and latest > high:
        counts["tail_pending"] = latest - high
        counts["classified"] = False
    else:
        counts["tail_pending"] = 0
        counts["classified"] = True
    out["faces"] = faces
    out["counts"] = counts
    out["faces_on_paper"] = counts["complete"] + counts["scrapped"]
    return out


def _document_dict(conn: sqlite3.Connection, document_id: int) -> dict[str, Any]:
    doc = _get_document(conn, document_id)
    pages = [
        dict(p)
        for p in conn.execute(
            "SELECT page_no, content, added_at FROM document_pages "
            "WHERE document_id = ? ORDER BY page_no",
            (document_id,),
        )
    ]
    job = conn.execute("SELECT id FROM jobs WHERE document_id = ?", (document_id,)).fetchone()
    out = _row(doc)
    out["pages"] = pages
    out["job_id"] = job["id"] if job else None
    return out


def _serialize_job(conn: sqlite3.Connection, job: sqlite3.Row) -> dict[str, Any]:
    doc = conn.execute(
        "SELECT title FROM documents WHERE id = ?", (job["document_id"],)
    ).fetchone()
    out = _row(job)
    out["title"] = doc["title"] if doc else ""
    out["printed_sheets"] = conn.execute(
        "SELECT COUNT(*) FROM sheet_attempts WHERE job_id = ? AND status = 'complete'",
        (job["id"],),
    ).fetchone()[0]
    out["current_sheet"] = job["next_sheet"] if job["next_sheet"] <= job["total_sheets"] else None
    out["segments"] = [
        _segment_dict(conn, s)
        for s in conn.execute(
            "SELECT * FROM print_segments WHERE job_id = ? ORDER BY id", (job["id"],)
        )
    ]
    out["records"] = [
        _attempt_dict(conn, a)
        for a in conn.execute(
            "SELECT * FROM sheet_attempts WHERE job_id = ? ORDER BY id DESC", (job["id"],)
        )
    ]
    # 装订核对视图：只取完整出纸的纸张，按张号排序，给出正/背面页码。
    out["collation"] = [
        _attempt_dict(conn, a)
        for a in conn.execute(
            "SELECT * FROM sheet_attempts WHERE job_id = ? AND status = 'complete' "
            "ORDER BY sheet_no",
            (job["id"],),
        )
    ]
    # 每张纸的印面归类：完整 / 作废 / 待定；重新分类随纸张状态实时更新。
    faces = paper_face_counts(conn, job["id"])
    out["paper_faces"] = [
        {"sheet_no": sheet_no, **faces[sheet_no]}
        for sheet_no in sorted(faces)
    ]
    out["printed_faces"] = sum(
        p["complete"] + p["scrapped"] + p["in_progress"] for p in out["paper_faces"]
    )
    return out


def _segment_dict(conn: sqlite3.Connection, seg: sqlite3.Row) -> dict[str, Any]:
    printer = conn.execute("SELECT name FROM printers WHERE id = ?", (seg["printer_id"],)).fetchone()
    out = _row(seg)
    out["printer_name"] = printer["name"] if printer else seg["printer_id"]
    out["label"] = STATUS_LABELS.get(seg["kind"], seg["kind"])
    out["status_label"] = STATUS_LABELS.get(seg["status"], seg["status"])
    return out


def _attempt_dict(conn: sqlite3.Connection, attempt: sqlite3.Row) -> dict[str, Any]:
    printer = conn.execute(
        "SELECT name FROM printers WHERE id = ?", (attempt["printer_id"],)
    ).fetchone()
    out = _row(attempt)
    out["printer_name"] = printer["name"] if printer else attempt["printer_id"]
    out["label"] = STATUS_LABELS.get(attempt["status"], attempt["status"])
    out["required_back"] = bool(attempt["required_back"])
    out["front_printed"] = bool(attempt["front_printed"])
    out["back_printed"] = bool(attempt["back_printed"])
    out["front_face_ordinal"] = attempt["front_face_ordinal"]
    out["back_face_ordinal"] = attempt["back_face_ordinal"]
    return out


def _printer_dict(conn: sqlite3.Connection, printer: sqlite3.Row) -> dict[str, Any]:
    seg = conn.execute(
        "SELECT * FROM print_segments WHERE printer_id = ? "
        "AND status IN ('active', 'jammed') ORDER BY id DESC LIMIT 1",
        (printer["id"],),
    ).fetchone()
    out = _row(printer)
    out["system_faces"] = system_face_total(conn, printer["id"])
    last = conn.execute(
        "SELECT counter, system_faces, recorded_at FROM meter_readings WHERE printer_id = ? "
        "ORDER BY id DESC LIMIT 1",
        (printer["id"],),
    ).fetchone()
    out["last_counter"] = last["counter"] if last else None
    out["last_counter_at"] = last["recorded_at"] if last else None
    draft = conn.execute(
        "SELECT * FROM reading_drafts WHERE printer_id = ?", (printer["id"],)
    ).fetchone()
    out["draft_system_faces"] = draft["system_faces"] if draft else None
    out["draft_started_at"] = draft["created_at"] if draft else None
    # 上次登记读数时的系统累计出面数；之后的出纸还没归入区间。
    out["last_system_faces"] = last["system_faces"] if last else 0
    out["job_id"] = None
    out["job_title"] = None
    out["segment_id"] = None
    out["segment_status"] = None
    if seg is None:
        out["state"] = "idle"
    else:
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (seg["job_id"],)).fetchone()
        doc = conn.execute(
            "SELECT title FROM documents WHERE id = ?", (job["document_id"],)
        ).fetchone()
        out["state"] = "printing" if seg["status"] == "active" else "jammed"
        out["job_id"] = seg["job_id"]
        out["job_title"] = doc["title"] if doc else ""
        out["segment_id"] = seg["id"]
        out["segment_status"] = seg["status"]
        out["next_sheet"] = job["next_sheet"]
        out["total_sheets"] = job["total_sheets"]
        attempt = _in_progress_attempt(conn, seg["job_id"])
        if attempt is not None and attempt["segment_id"] == seg["id"]:
            out["attempt"] = _attempt_dict(conn, attempt)
        else:
            out["attempt"] = None
    return out


def get_state(db_path: str) -> dict[str, Any]:
    with db.reading(db_path) as conn:
        documents = [
            _document_dict(conn, d["id"])
            for d in conn.execute("SELECT id FROM documents ORDER BY id DESC")
        ]
        jobs = [
            _serialize_job(conn, j)
            for j in conn.execute("SELECT * FROM jobs ORDER BY id DESC")
        ]
        printers = [
            _printer_dict(conn, p)
            for p in conn.execute("SELECT * FROM printers ORDER BY position")
        ]
        attempts = [
            _attempt_dict(conn, a)
            for a in conn.execute(
                "SELECT * FROM sheet_attempts ORDER BY id DESC LIMIT 500"
            )
        ]
        reading_rows = conn.execute(
            """
            SELECT r.*, p.name AS printer_name,
                   prev.id AS prev_id, prev.counter AS prev_counter,
                   prev.system_faces AS prev_system_faces, prev.recorded_at AS prev_recorded_at
              FROM meter_readings r
              JOIN printers p ON p.id = r.printer_id
              LEFT JOIN meter_readings prev
                     ON prev.id = (SELECT MAX(id) FROM meter_readings
                                    WHERE printer_id = r.printer_id AND id < r.id)
             ORDER BY r.id
            """
        ).fetchall()
        readings = [_reading_dict(conn, r) for r in reading_rows]
        checkins = [_reconcile_dict(conn, r) for r in readings]
        return {
            "documents": documents,
            "jobs": jobs,
            "printers": printers,
            "records": attempts,
            "readings": readings,
            "checkins": checkins,
            "drafts": _current_drafts(conn),
            "server_time": now_iso(),
        }


def get_job(db_path: str, job_id: int) -> dict[str, Any]:
    with db.reading(db_path) as conn:
        return _serialize_job(conn, _get_job(conn, job_id))


def get_document(db_path: str, document_id: int) -> dict[str, Any]:
    with db.reading(db_path) as conn:
        return _document_dict(conn, document_id)
