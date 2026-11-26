"""绑定关系与试吃奖励状态的本地存储（SQLite，标准库实现）。

只存 QQ 号、星芽用户 ID、用户名和发放状态，不存密码、令牌或聊天内容。
"""

from __future__ import annotations

import asyncio
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
-- qq 列实际保存“平台用户 ID”：QQ 官方机器人是 OpenID，OneBot 是 QQ 号。
CREATE TABLE IF NOT EXISTS bindings (
    qq              TEXT PRIMARY KEY,
    newapi_user_id  INTEGER NOT NULL UNIQUE,
    username        TEXT NOT NULL,
    bound_at        INTEGER NOT NULL,
    gift_state      TEXT NOT NULL DEFAULT 'none',
    gift_quota      INTEGER NOT NULL DEFAULT 0,
    gift_at         INTEGER,
    gift_reason     TEXT,
    checkin_binding_id TEXT NOT NULL DEFAULT '',
    updated_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS op_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    qq          TEXT,
    action      TEXT NOT NULL,
    detail      TEXT,
    created_at  INTEGER NOT NULL
);

-- 发放台账：解绑/重绑后仍然保留，防止重复领取。
-- platform_id 与 newapi_user_id 各自唯一：一个平台用户、一个星芽账号都只能领一次。
CREATE TABLE IF NOT EXISTS gift_grants (
    platform_id     TEXT PRIMARY KEY,
    newapi_user_id  INTEGER NOT NULL UNIQUE,
    quota           INTEGER NOT NULL,
    state           TEXT NOT NULL,  -- pending|granted|unknown
    reason          TEXT,
    created_at      INTEGER NOT NULL,
    granted_at      INTEGER
);
"""

GIFT_STATES = {"none", "pending", "granted", "failed", "unknown", "skipped"}


class Store:
    def __init__(self, path: str | Path):
        self._path = Path(path)
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        if self._conn is not None:
            return
        async with self._lock:
            if self._conn is None:
                self._conn = await asyncio.to_thread(self._open)

    def _open(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._path), timeout=5, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=3000")
        # WAL 下 NORMAL 已足够安全，避免每次提交都 fsync，集中写入时快很多。
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-16000")
        conn.executescript(SCHEMA)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(bindings)")}
        if "checkin_binding_id" not in columns:
            conn.execute("ALTER TABLE bindings ADD COLUMN checkin_binding_id TEXT NOT NULL DEFAULT ''")
        conn.commit()
        return conn

    async def _call(self, fn):
        async with self._lock:
            if self._conn is None:
                self._conn = await asyncio.to_thread(self._open)
            return await asyncio.to_thread(fn, self._conn)

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
                conn = self._conn
                self._conn = None
                await asyncio.to_thread(conn.close)

    # ---------- 查询 ----------

    async def get_binding(self, qq: str) -> dict[str, Any] | None:
        def op(conn: sqlite3.Connection):
            row = conn.execute("SELECT * FROM bindings WHERE qq = ?", (str(qq),)).fetchone()
            return dict(row) if row else None

        return await self._call(op)

    async def get_binding_by_user_id(self, user_id: int) -> dict[str, Any] | None:
        def op(conn: sqlite3.Connection):
            row = conn.execute(
                "SELECT * FROM bindings WHERE newapi_user_id = ?", (int(user_id),)
            ).fetchone()
            return dict(row) if row else None

        return await self._call(op)

    async def get_checkin_binding(self, qq: str) -> tuple[int, str] | None:
        def op(conn: sqlite3.Connection):
            select = "SELECT newapi_user_id, checkin_binding_id FROM bindings WHERE qq = ?"
            row = conn.execute(select, (qq,)).fetchone()
            if row is None:
                return None
            if row["checkin_binding_id"]:
                return row["newapi_user_id"], row["checkin_binding_id"]

            with conn:
                conn.execute(
                    "UPDATE bindings SET checkin_binding_id = ? WHERE qq = ? AND checkin_binding_id = ''",
                    (secrets.token_hex(16), qq),
                )
                row = conn.execute(select, (qq,)).fetchone()
                return (row["newapi_user_id"], row["checkin_binding_id"]) if row else None

        return await self._call(op)

    async def find_binding(self, keyword: str) -> dict[str, Any] | None:
        keyword = str(keyword).strip()
        if keyword.isdigit():
            binding = await self.get_binding_by_user_id(int(keyword))
            if binding:
                return binding
        return await self.get_binding(keyword)

    # ---------- 写入 ----------

    async def create_binding(self, qq: str, user_id: int, username: str) -> tuple[bool, str]:
        def op(conn: sqlite3.Connection):
            if conn.execute("SELECT 1 FROM bindings WHERE qq = ?", (str(qq),)).fetchone():
                return False, "qq_bound"
            if conn.execute(
                "SELECT 1 FROM bindings WHERE newapi_user_id = ?", (int(user_id),)
            ).fetchone():
                return False, "user_bound"
            now = int(time.time())
            try:
                conn.execute(
                    """
                    INSERT INTO bindings
                        (qq, newapi_user_id, username, bound_at,
                         gift_state, gift_quota, gift_reason, updated_at)
                    VALUES (?, ?, ?, ?, 'none', 0, NULL, ?)
                    """,
                    (str(qq), int(user_id), str(username), now, now),
                )
                conn.execute(
                    "INSERT INTO op_log (qq, action, detail, created_at) VALUES (?, ?, ?, ?)",
                    (str(qq), "bind", f"user_id={int(user_id)} username={username}", now),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                return False, "conflict"
            return True, ""

        return await self._call(op)

    async def add_log(self, platform_id: str, action: str, detail: str | None = None) -> None:
        def op(conn: sqlite3.Connection):
            conn.execute(
                "INSERT INTO op_log (qq, action, detail, created_at) VALUES (?, ?, ?, ?)",
                (str(platform_id), str(action), detail, int(time.time())),
            )
            conn.commit()

        await self._call(op)

    async def delete_binding(self, qq: str) -> bool:
        def op(conn: sqlite3.Connection):
            cursor = conn.execute("DELETE FROM bindings WHERE qq = ?", (str(qq),))
            conn.execute(
                "INSERT INTO op_log (qq, action, detail, created_at) VALUES (?, ?, ?, ?)",
                (str(qq), "unbind", None, int(time.time())),
            )
            conn.commit()
            return cursor.rowcount > 0

        return await self._call(op)

    async def set_gift_state(
        self,
        qq: str,
        state: str,
        *,
        quota: int = 0,
        reason: str | None = None,
    ) -> None:
        if state not in GIFT_STATES:
            raise ValueError(f"invalid gift state: {state}")

        def op(conn: sqlite3.Connection):
            now = int(time.time())
            gift_at = now if state == "granted" else None
            conn.execute(
                """
                UPDATE bindings
                   SET gift_state = ?, gift_quota = ?, gift_at = ?,
                       gift_reason = ?, updated_at = ?
                 WHERE qq = ?
                """,
                (state, int(quota), gift_at, reason, now, str(qq)),
            )
            conn.commit()

        await self._call(op)

    async def get_gift_grant(
        self, platform_id: str | None = None, user_id: int | None = None
    ) -> dict[str, Any] | None:
        def op(conn: sqlite3.Connection):
            conditions: list[str] = []
            args: list[Any] = []
            if platform_id:
                conditions.append("platform_id = ?")
                args.append(str(platform_id))
            if user_id:
                conditions.append("newapi_user_id = ?")
                args.append(int(user_id))
            if not conditions:
                return None
            row = conn.execute(
                "SELECT * FROM gift_grants WHERE " + " OR ".join(conditions) + " LIMIT 1",
                args,
            ).fetchone()
            return dict(row) if row else None

        return await self._call(op)

    async def reserve_gift(
        self, platform_id: str, user_id: int, quota: int, reason: str
    ) -> tuple[bool, str]:
        """在调用发放接口前占位，防止并发/重启导致重复发放。"""

        def op(conn: sqlite3.Connection):
            row = conn.execute(
                "SELECT state FROM gift_grants "
                "WHERE platform_id = ? OR newapi_user_id = ? LIMIT 1",
                (str(platform_id), int(user_id)),
            ).fetchone()
            if row:
                return False, str(row["state"])
            now = int(time.time())
            try:
                conn.execute(
                    """
                    INSERT INTO gift_grants
                        (platform_id, newapi_user_id, quota, state, reason, created_at)
                    VALUES (?, ?, ?, 'pending', ?, ?)
                    """,
                    (str(platform_id), int(user_id), int(quota), reason, now),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                return False, "conflict"
            return True, "pending"

        return await self._call(op)

    async def complete_gift(
        self, platform_id: str, user_id: int, quota: int, reason: str
    ) -> bool:
        def op(conn: sqlite3.Connection):
            now = int(time.time())
            try:
                conn.execute(
                    """
                    INSERT INTO gift_grants
                        (platform_id, newapi_user_id, quota, state, reason,
                         created_at, granted_at)
                    VALUES (?, ?, ?, 'granted', ?, ?, ?)
                    ON CONFLICT(platform_id) DO UPDATE SET
                        state = 'granted',
                        quota = excluded.quota,
                        reason = excluded.reason,
                        granted_at = excluded.granted_at
                    """,
                    (str(platform_id), int(user_id), int(quota), reason, now, now),
                )
                conn.commit()
                return True
            except sqlite3.IntegrityError:
                # 管理员强制补发时，可能已有另一平台/账号的台账；保留原记录。
                conn.rollback()
                return False

        return await self._call(op)

    async def release_gift(self, platform_id: str) -> None:
        """明确失败时删除占位，允许用户稍后重试。"""

        def op(conn: sqlite3.Connection):
            conn.execute(
                "DELETE FROM gift_grants WHERE platform_id = ? AND state = 'pending'",
                (str(platform_id),),
            )
            conn.commit()

        await self._call(op)

    async def mark_gift_unknown(
        self, platform_id: str, user_id: int, quota: int, reason: str
    ) -> None:
        def op(conn: sqlite3.Connection):
            now = int(time.time())
            try:
                conn.execute(
                    """
                    INSERT INTO gift_grants
                        (platform_id, newapi_user_id, quota, state, reason, created_at)
                    VALUES (?, ?, ?, 'unknown', ?, ?)
                    ON CONFLICT(platform_id) DO UPDATE SET
                        state = 'unknown',
                        reason = excluded.reason
                    """,
                    (str(platform_id), int(user_id), int(quota), reason, now),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                conn.rollback()

        await self._call(op)

    async def mark_stale_pending_unknown(self, older_than_seconds: int = 600) -> int:
        """把长时间停留在 pending 的记录标记为 unknown，避免重启后自动重复发放。"""

        def op(conn: sqlite3.Connection):
            now = int(time.time())
            threshold = now - max(0, int(older_than_seconds))
            cursor = conn.execute(
                """
                UPDATE bindings
                   SET gift_state = 'unknown', gift_reason = 'pending_timeout', updated_at = ?
                 WHERE gift_state = 'pending' AND updated_at <= ?
                """,
                (now, threshold),
            )
            grants = conn.execute(
                """
                UPDATE gift_grants
                   SET state = 'unknown', reason = 'pending_timeout'
                 WHERE state = 'pending' AND created_at <= ?
                """,
                (threshold,),
            )
            conn.commit()
            return cursor.rowcount + grants.rowcount

        return int(await self._call(op))

    async def gift_stats(self) -> dict[str, int]:
        def op(conn: sqlite3.Connection):
            rows = conn.execute(
                "SELECT gift_state, COUNT(*) AS n FROM bindings GROUP BY gift_state"
            ).fetchall()
            return {str(row["gift_state"]): int(row["n"]) for row in rows}

        return await self._call(op)
