"""SQLite WAL 连接管理器：线程本地只读连接池 + 单写互斥锁（Layer 1）。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import threading

from pushlab2.storage.schema import apply_read_pragmas, apply_write_pragmas, init_schema


class DatabaseManager:
    """管理单个 SQLite WAL 数据库文件的并发安全访问。"""

    def __init__(self, db_path: Path | str = Path("data/pushlab2.sqlite3")) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self._write_lock = threading.RLock()
        self._writer: sqlite3.Connection | None = None
        self._local = threading.local()
        self._readers_lock = threading.Lock()
        self._readers: set[sqlite3.Connection] = set()
        self._initialized = False

    def initialize(self) -> None:
        """创建数据库父目录并幂等初始化 WAL 与 9 张表。"""
        with self._write_lock:
            if self._initialized and self._writer is not None:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = self._ensure_writer_unlocked()
            init_schema(conn)
            self._initialized = True

    def _ensure_writer_unlocked(self) -> sqlite3.Connection:
        if self._writer is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=30.0,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            apply_write_pragmas(conn)
            self._writer = conn
        return self._writer

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """串行化写事务上下文管理器（自动 BEGIN IMMEDIATE / COMMIT / ROLLBACK）。"""
        with self._write_lock:
            if not self._initialized:
                self.initialize()
            conn = self._ensure_writer_unlocked()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def _get_thread_reader(self) -> sqlite3.Connection:
        existing: sqlite3.Connection | None = getattr(self._local, "reader", None)
        if existing is not None:
            return existing
        if not self.db_path.exists():
            self.initialize()
        ro_uri = f"{self.db_path.as_uri()}?mode=ro"
        conn = sqlite3.connect(
            ro_uri,
            uri=True,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=True,
        )
        conn.row_factory = sqlite3.Row
        apply_read_pragmas(conn)
        self._local.reader = conn
        with self._readers_lock:
            self._readers.add(conn)
        return conn

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        """获取当前线程复用的只读连接（``?mode=ro`` URI）。"""
        conn = self._get_thread_reader()
        yield conn

    def close_all(self) -> None:
        """关闭所有已知只读连接与写连接。"""
        with self._readers_lock:
            for conn in list(self._readers):
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._readers.clear()
        if hasattr(self._local, "reader"):
            delattr(self._local, "reader")
        with self._write_lock:
            if self._writer is not None:
                try:
                    self._writer.close()
                except sqlite3.Error:
                    pass
                self._writer = None
            self._initialized = False
