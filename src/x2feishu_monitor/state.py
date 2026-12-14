"""使用 SQLite 持久化监控游标与心跳。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path


class StateStore:
    """以键值形式管理监控运行状态。"""

    def __init__(self, database_path: Path) -> None:
        """初始化 SQLite 状态库。

        功能说明：创建数据目录、数据库和状态表，并启用 WAL 模式。
        参数 database_path：SQLite 数据库文件路径。
        返回值：无。
        """
        self.database_path = database_path
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                    CREATE TABLE IF NOT EXISTS monitor_state (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
            )

            connection.execute("""
                    CREATE TABLE IF NOT EXISTS outbox (
                        seq INTEGER PRIMARY KEY,
                        source TEXT NOT NULL, robot TEXT NOT NULL,
                        event TEXT NOT NULL, card TEXT NOT NULL
                    )
                """)

    def enqueue(self, source, event, cards, progress):
        """在同一事务中保存进度和待发消息。

        功能说明：保证中断后可从数据库继续投递。
        参数 source：来源标识。
        参数 event：事件标识。
        参数 cards：机器人名称及对应卡片列表。
        参数 progress：本轮进度键值对。
        返回值：无。
        """
        with closing(self._connect()) as db, db:
            db.executemany(
                "INSERT INTO outbox(source,robot,event,card) VALUES (?,?,?,?)",
                [
                    (source, name, event, json.dumps(card, ensure_ascii=False))
                    for name, pages in cards.items()
                    for card in pages
                ],
            )
            db.executemany(
                "INSERT OR REPLACE INTO monitor_state(key,value,updated_at) VALUES (?,?,?)",
                [
                    (key, value, datetime.now(UTC).isoformat())
                    for key, value in progress.items()
                ],
            )

    def pending(self, source, robot):
        """按原始顺序读取单个机器人的投递队列。"""
        with closing(self._connect()) as db:
            return db.execute(
                "SELECT seq,event,card FROM outbox WHERE source=? AND robot=? ORDER BY seq",
                (source, robot),
            ).fetchall()

    def acknowledge(self, seq):
        """确认单张卡片已送达。"""
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM outbox WHERE seq=?", (seq,))

    def _connect(self) -> sqlite3.Connection:
        """创建一个短生命周期数据库连接。"""
        return sqlite3.connect(self.database_path, timeout=10)

    def get(self, key: str) -> str | None:
        """读取指定状态值。"""
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT value FROM monitor_state WHERE key = ?", (key,)
            ).fetchone()
        return str(row[0]) if row else None

    def set(self, key: str, value: str) -> None:
        """原子写入指定状态值。"""
        updated_at = datetime.now(UTC).isoformat()
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                    INSERT INTO monitor_state (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                (key, value, updated_at),
            )

    def delete(self, key: str) -> None:
        """删除不再需要的状态值。"""
        with closing(self._connect()) as connection, connection:
            connection.execute("DELETE FROM monitor_state WHERE key = ?", (key,))

    def touch_heartbeat(self, source="x") -> None:
        """记录主循环最近一次完成时间。"""
        self.set(f"heartbeat_at:{source}", datetime.now(UTC).isoformat())

    def heartbeat_age_seconds(self, source="x") -> float | None:
        """计算最近心跳距现在的秒数。"""
        raw_value = self.get(f"heartbeat_at:{source}")
        if raw_value is None:
            return None
        heartbeat_at = datetime.fromisoformat(raw_value)
        return max(0.0, (datetime.now(UTC) - heartbeat_at).total_seconds())
