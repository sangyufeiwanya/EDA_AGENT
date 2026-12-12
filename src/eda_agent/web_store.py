"""Persistent Web run records, event streams and stage input files."""

import hashlib
import json
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from .spec import DesignError


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@contextmanager
def history_owner(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise DesignError("此工作目录的 Web 运行记录正被另一个服务使用") from error
        yield


class RunStore:
    LOCK_RETRIES = 6

    def __init__(self, path: Path | None):
        self.lock = threading.RLock()
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path if path is not None else ":memory:", timeout=60, check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous = NORMAL;
            PRAGMA busy_timeout = 60000;
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY,
                created REAL NOT NULL,
                record TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                seq INTEGER NOT NULL,
                stage TEXT NOT NULL,
                kind TEXT NOT NULL,
                event TEXT NOT NULL,
                PRIMARY KEY (run_id, seq)
            );
            CREATE INDEX IF NOT EXISTS events_stage ON events(run_id, stage, seq);
            CREATE INDEX IF NOT EXISTS events_kind ON events(run_id, kind, seq);
            CREATE TABLE IF NOT EXISTS checkpoints (
                run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                stage TEXT NOT NULL,
                state TEXT NOT NULL,
                files TEXT NOT NULL,
                PRIMARY KEY (run_id, stage)
            );
            CREATE TABLE IF NOT EXISTS contents (
                run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                digest TEXT NOT NULL,
                body BLOB NOT NULL,
                PRIMARY KEY (run_id, digest)
            );
            CREATE TABLE IF NOT EXISTS blobs (
                digest TEXT PRIMARY KEY,
                body BLOB NOT NULL
            );
        """)

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def _write(self, action):
        """Run one transaction, retrying when another process briefly locks the database."""
        delay = 0.25
        for attempt in range(self.LOCK_RETRIES):
            try:
                with self.db:
                    return action()
            except sqlite3.OperationalError as error:
                message = str(error).lower()
                if attempt == self.LOCK_RETRIES - 1 or ("locked" not in message and "busy" not in message):
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 4)

    def save(self, record: dict) -> None:
        with self.lock:
            self._write(lambda: self.db.execute("""INSERT INTO runs VALUES (?, ?, ?)
                               ON CONFLICT(id) DO UPDATE SET record=excluded.record""",
                            (record["id"], record["created"], _json(record))))

    def load(self) -> list[dict]:
        with self.lock:
            return [json.loads(record) for record, in self.db.execute("SELECT record FROM runs ORDER BY created DESC")]

    def delete(self, run_id: str) -> None:
        def action() -> None:
            self.db.execute("DELETE FROM runs WHERE id = ?", (run_id,))
            referenced = {
                digest
                for files_json, in self.db.execute("SELECT files FROM checkpoints")
                for digest in json.loads(files_json).values()
            }
            for digest, in self.db.execute("SELECT digest FROM blobs").fetchall():
                if digest not in referenced:
                    self.db.execute("DELETE FROM blobs WHERE digest = ?", (digest,))

        with self.lock:
            self._write(action)

    def add_event(self, run_id: str, event: dict) -> None:
        with self.lock:
            self._write(lambda: self.db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?)",
                            (run_id, event["seq"], event["stage"], event["kind"], _json(event))))

    def last_sequence(self, run_id: str) -> int:
        with self.lock:
            return self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM events WHERE run_id = ?", (run_id,)).fetchone()[0]

    def events(self, run_id: str, since: int, *, stage: str | None = None, progress: bool = False,
               limit: int = 180) -> tuple[list[dict], bool]:
        sql = "SELECT event FROM events WHERE run_id = ? AND seq > ?"
        args = [run_id, since]
        if stage is not None:
            sql += " AND stage = ?"
            args.append(stage)
        if progress:
            sql += " AND kind = 'progress'"
        sql += " ORDER BY seq LIMIT ?"
        with self.lock:
            rows = self.db.execute(sql, (*args, limit + 1)).fetchall()
        return [json.loads(row[0]) for row in rows[:limit]], len(rows) > limit

    def capture(self, run_id: str, stage: str, state: dict, output: Path) -> None:
        manifest = {}

        def write() -> None:
            if state.get("project_initialized"):
                if output.is_symlink() or output.is_junction():
                    raise DesignError("阶段检查点需要实际工程目录")
                for path in _project_files(output):
                    content = path.read_bytes()
                    digest = hashlib.sha256(content).hexdigest()
                    manifest[path.relative_to(output).as_posix()] = digest
                    self.db.execute("INSERT OR IGNORE INTO blobs VALUES (?, ?)", (digest, content))
            self.db.execute("INSERT OR REPLACE INTO checkpoints VALUES (?, ?, ?, ?)",
                            (run_id, stage, _json(state), _json(manifest)))

        with self.lock:
            self._write(write)

    def stages(self, run_id: str, *, version: int) -> list[str]:
        with self.lock:
            return [stage for stage, in self.db.execute(
                "SELECT stage FROM checkpoints WHERE run_id = ? AND json_extract(state, '$._version') = ? ORDER BY rowid",
                (run_id, version))]

    def copy_checkpoint(self, source: str, target: str, stage: str, *, source_stage: str | None = None,
                        prepare: Callable[[dict], None] | None = None,
                        required_file: tuple[str, str] | None = None) -> None:
        def write() -> None:
            state, manifest = self._checkpoint(source, source_stage or stage)
            if required_file and manifest.get(required_file[0]) != required_file[1]:
                raise DesignError("所选草稿与原检查点的文件摘要不符")
            if prepare:
                prepare(state)
            for digest in set(manifest.values()):
                if self.db.execute("SELECT 1 FROM blobs WHERE digest = ?", (digest,)).fetchone() is None:
                    self.db.execute(
                        "INSERT OR IGNORE INTO blobs SELECT digest, body FROM contents WHERE run_id = ? AND digest = ?",
                        (source, digest),
                    )
            self.db.execute("INSERT INTO checkpoints VALUES (?, ?, ?, ?)", (target, stage, _json(state), _json(manifest)))

        with self.lock:
            self._write(write)

    def restore(self, run_id: str, stage: str, output: Path) -> dict:
        with self.lock:
            state, manifest = self._checkpoint(run_id, stage)
            if not state.get("project_initialized"):
                return state
            output.mkdir(parents=True, exist_ok=False)
            for name, digest in manifest.items():
                path = (output / name).resolve()
                if not path.is_relative_to(output):
                    raise DesignError(f"阶段检查点包含无效路径：{name}")
                row = self.db.execute("SELECT body FROM blobs WHERE digest = ?", (digest,)).fetchone()
                if row is None:
                    row = self.db.execute("SELECT body FROM contents WHERE run_id = ? AND digest = ?",
                                          (run_id, digest)).fetchone()
                if row is None:
                    raise DesignError(f"阶段检查点缺少文件：{name}")
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as file:
                    file.write(row[0])
        return state

    def _checkpoint(self, run_id: str, stage: str) -> tuple[dict, dict]:
        row = self.db.execute("SELECT state, files FROM checkpoints WHERE run_id = ? AND stage = ?",
                              (run_id, stage)).fetchone()
        if row is None:
            raise DesignError("该阶段没有可用的检查点")
        return json.loads(row[0]), json.loads(row[1])


def _project_files(output: Path):
    for directory, names, files in os.walk(output):
        folder = Path(directory)
        names[:] = [name for name in names if not (
            name.startswith(".") or name.endswith("-backups")
            or (folder / name).is_symlink() or (folder / name).is_junction()
        )]
        for name in files:
            path = folder / name
            # AI and tool transcripts dominate checkpoint size and are regenerated on demand.
            if (not name.startswith(".") and not name.endswith((".lck", ".tmp", ".kicad_prl", ".log"))
                    and path != output / "summary.json" and not path.is_symlink()):
                yield path
