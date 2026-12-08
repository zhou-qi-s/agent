"""
Agent 内置 Loki 日志采集模块

替代 promtail：
- 读取 config.yaml 的 log_collect 全局路径
- 支持 Redis 任务动态新增/删除日志源
- 使用 SQLite 保存文件位置、待推送批次和失败重试状态
- 直接调用 Loki /loki/api/v1/push
"""

import glob
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from utils.config_loader import load_config
from utils.logger import logger


_STOP_EVENT = threading.Event()
_THREADS: List[threading.Thread] = []
_DB_INITIALIZED = False
_DB_LOCK = threading.Lock()
_SKIP_FILES: Dict[str, float] = {}
_SKIP_SECONDS = 300


DEFAULT_DB_PATH = "/var/cache/agent/log-collector.db"


def _config() -> Dict[str, Any]:
    return load_config() or {}


def _log_config() -> Dict[str, Any]:
    return (_config().get("log_collect") or {})


def _db_path() -> str:
    return str(_log_config().get("database") or DEFAULT_DB_PATH)


def _host() -> str:
    try:
        from utils.util import get_ip
        return get_ip() or "unknown"
    except Exception:
        return "unknown"


def _connection() -> sqlite3.Connection:
    global _DB_INITIALIZED
    os.makedirs(os.path.dirname(_db_path()) or ".", exist_ok=True)
    conn = sqlite3.connect(_db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    if not _DB_INITIALIZED:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS sources (
                id TEXT PRIMARY KEY,
                path TEXT NOT NULL,
                job TEXT NOT NULL,
                namespace_template TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                start_position TEXT NOT NULL DEFAULT 'end',
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS file_positions (
                source_id TEXT NOT NULL,
                path TEXT NOT NULL,
                dev INTEGER NOT NULL,
                ino INTEGER NOT NULL,
                offset INTEGER NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY(source_id, path, dev, ino)
            );
            CREATE TABLE IF NOT EXISTS pending_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                streams TEXT NOT NULL,
                byte_size INTEGER NOT NULL,
                retry_count INTEGER NOT NULL DEFAULT 0,
                next_retry_at INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
        """)
        conn.commit()
        _DB_INITIALIZED = True
    return conn


def _global_source_id(path: str) -> str:
    digest = hashlib.md5(("global:" + path).encode("utf-8")).hexdigest()[:16]
    return "global:" + digest


def _app_name_from_path(path: str, pattern: str) -> str:
    prefix = pattern.split("*")[0]
    if not prefix:
        prefix = os.path.dirname(path) + "/"
    if not prefix.endswith("/"):
        prefix = prefix.rsplit("/", 1)[0] + "/"
    remainder = path[len(prefix):] if path.startswith(prefix) else os.path.basename(path)
    first = remainder.split("/", 1)[0]
    return first[:-4] if first.endswith(".log") else first


def _namespace_for(source: sqlite3.Row, path: str) -> str:
    template = source["namespace_template"] or "app"
    if template == "{app}":
        return _app_name_from_path(path, source["path"])
    return template


def _loki_url() -> str:
    return str(_log_config().get("loki_url") or "").strip()


def _int_config(name: str, default: int, minimum: int = 1) -> int:
    try:
        value = int(_log_config().get(name, default))
        return value if value >= minimum else default
    except Exception:
        return default


def upsert_source(source_id: str, path: str, job: str = "app",
                  namespace: str = "{app}", enabled: bool = True,
                  start_position: str = "end") -> Dict[str, Any]:
    if not source_id or not path:
        raise ValueError("source_id 和 path 不能为空")
    if start_position not in ("beginning", "end"):
        start_position = "end"
    with _DB_LOCK, _connection() as conn:
        conn.execute("""
            INSERT INTO sources(id,path,job,namespace_template,enabled,start_position,updated_at)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
              path=excluded.path, job=excluded.job,
              namespace_template=excluded.namespace_template,
              enabled=excluded.enabled, start_position=excluded.start_position,
              updated_at=excluded.updated_at
        """, (source_id, path, job or "app", namespace or "{app}", 1 if enabled else 0,
              start_position, int(time.time())))
    return status_source(source_id)


def delete_source(source_id: str) -> Dict[str, Any]:
    with _DB_LOCK, _connection() as conn:
        conn.execute("DELETE FROM sources WHERE id=?", (source_id,))
        conn.execute("DELETE FROM file_positions WHERE source_id=?", (source_id,))
    return {"source_id": source_id, "deleted": True}


def status_source(source_id: Optional[str] = None) -> Dict[str, Any]:
    with _connection() as conn:
        if source_id:
            row = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
            if row is None:
                return {"source_id": source_id, "exists": False}
            pending = conn.execute("SELECT COUNT(*) AS n FROM pending_batches").fetchone()["n"]
            return {
                "source_id": row["id"],
                "exists": True,
                "path": row["path"],
                "job": row["job"],
                "namespace": row["namespace_template"],
                "enabled": bool(row["enabled"]),
                "pending": pending,
            }
        sources = [dict(r) for r in conn.execute("SELECT * FROM sources").fetchall()]
        pending = conn.execute("SELECT COUNT(*) AS n FROM pending_batches").fetchone()["n"]
        return {"sources": sources, "pending": pending}


def _sync_global_sources() -> None:
    paths = _log_config().get("paths") or []
    job = str(_log_config().get("job") or "app")
    namespace = str(_log_config().get("namespace") or "{app}")
    start_position = str(_log_config().get("start_position") or "end")
    seen = []
    for path in paths:
        path = str(path or "").strip()
        if not path:
            continue
        source_id = _global_source_id(path)
        seen.append(source_id)
        upsert_source(source_id, path, job, namespace, True, start_position)
    if seen:
        placeholders = ",".join("?" for _ in seen)
        with _DB_LOCK, _connection() as conn:
            conn.execute("DELETE FROM sources WHERE id LIKE 'global:%%' AND id NOT IN (%s)" % placeholders, seen)


def _position_for(conn: sqlite3.Connection, source: sqlite3.Row, path: str,
                  st: os.stat_result, start_position: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM file_positions WHERE source_id=? AND path=? AND dev=? AND ino=?",
        (source["id"], path, st.st_dev, st.st_ino)
    ).fetchone()
    if row is not None:
        return row
    offset = 0 if start_position == "beginning" else st.st_size
    conn.execute("""
        INSERT INTO file_positions(source_id,path,dev,ino,offset,size,mtime_ns,updated_at)
        VALUES(?,?,?,?,?,?,?,?)
    """, (source["id"], path, st.st_dev, st.st_ino, offset, st.st_size,
          st.st_mtime_ns, int(time.time())))
    return conn.execute(
        "SELECT * FROM file_positions WHERE source_id=? AND path=? AND dev=? AND ino=?",
        (source["id"], path, st.st_dev, st.st_ino)
    ).fetchone()


def _append_stream(stream_map: Dict[str, Dict[str, Any]], labels: Dict[str, str],
                   lines: List[str], base_ts: int) -> None:
    key = json.dumps(labels, sort_keys=True, ensure_ascii=False)
    stream = stream_map.setdefault(key, {"stream": labels, "values": []})
    for idx, line in enumerate(lines):
        line = line.rstrip("\r\n")
        if not line.strip():
            continue
        stream["values"].append([str(base_ts + idx), line])


def collect_once() -> int:
    """采集一轮，返回本次入队的批次数。"""
    if not _log_config().get("enabled", False):
        return 0
    _sync_global_sources()
    max_lines = _int_config("batch_lines", 500)
    max_bytes = _int_config("batch_bytes", 1048576, 1024)
    spool_max = _int_config("spool_max_mb", 512, 1) * 1024 * 1024
    read_bytes = _int_config("read_bytes_per_file", 4194304, 4096)

    with _connection() as conn:
        spool = conn.execute("SELECT COALESCE(SUM(byte_size),0) AS n FROM pending_batches").fetchone()["n"]
        if spool >= spool_max:
            logger.warning("[日志采集] 本地队列已达上限 %sMB，暂停读取文件", spool_max // 1024 // 1024)
            return 0

        sources = conn.execute("SELECT * FROM sources WHERE enabled=1").fetchall()
        queued = 0
        for source in sources:
            for path in glob.glob(source["path"]):
                if not os.path.isfile(path):
                    continue
                skipped_until = _SKIP_FILES.get(path, 0)
                if skipped_until > time.time():
                    continue
                try:
                    st = os.stat(path)
                    cursor = _position_for(conn, source, path, st, source["start_position"])
                    if cursor["dev"] != st.st_dev or cursor["ino"] != st.st_ino:
                        continue
                    offset = cursor["offset"]
                    if st.st_size < offset:
                        offset = 0
                    with open(path, "rb") as fh:
                        fh.seek(offset)
                        data = fh.read(read_bytes)
                    consumed = 0
                    stream_map: Dict[str, Dict[str, Any]] = {}
                    lines: List[str] = []
                    byte_size = 0
                    while True:
                        nl = data.find(b"\n", consumed)
                        if nl < 0:
                            break
                        raw = data[consumed:nl + 1]
                        consumed = nl + 1
                        text = raw.decode("utf-8", "replace")
                        lines.append(text)
                        byte_size += len(raw)
                        if len(lines) >= max_lines or byte_size >= max_bytes:
                            labels = {
                                "job": source["job"],
                                "host": _host(),
                                "namespace": _namespace_for(source, path),
                                "filename": path,
                            }
                            _append_stream(stream_map, labels, lines, int(time.time() * 1e9))
                            lines = []
                            byte_size = 0
                    if lines:
                        labels = {
                            "job": source["job"],
                            "host": _host(),
                            "namespace": _namespace_for(source, path),
                            "filename": path,
                        }
                        _append_stream(stream_map, labels, lines, int(time.time() * 1e9))
                    elif data and len(data) >= read_bytes:
                        # 单行超过读取窗口：按一个截断行推送并前进，避免永久卡在同一偏移
                        labels = {
                            "job": source["job"],
                            "host": _host(),
                            "namespace": _namespace_for(source, path),
                            "filename": path,
                        }
                        truncated = data.decode("utf-8", "replace") + " [TRUNCATED]"
                        _append_stream(stream_map, labels, [truncated], int(time.time() * 1e9))
                        consumed = len(data)

                    new_offset = offset + consumed
                    if stream_map:
                        streams = list(stream_map.values())
                        payload_size = sum(len(json.dumps(s, ensure_ascii=False)) for s in streams)
                        conn.execute("""
                            INSERT INTO pending_batches(streams,byte_size,retry_count,next_retry_at,created_at)
                            VALUES(?,?,0,0,?)
                        """, (json.dumps(streams, ensure_ascii=False), payload_size, int(time.time())))
                        queued += 1
                    if new_offset != offset:
                        conn.execute("""
                            UPDATE file_positions SET offset=?,size=?,mtime_ns=?,updated_at=?
                            WHERE source_id=? AND path=? AND dev=? AND ino=?
                        """, (new_offset, st.st_size, st.st_mtime_ns, int(time.time()),
                              source["id"], path, st.st_dev, st.st_ino))
                except PermissionError as e:
                    _SKIP_FILES[path] = time.time() + _SKIP_SECONDS
                    logger.warning("[日志采集] 读取 %s 无权限，5分钟内跳过: %s", path, e)
                except Exception as e:
                    _SKIP_FILES[path] = time.time() + _SKIP_SECONDS
                    logger.warning("[日志采集] 读取 %s 失败，5分钟内跳过: %s", path, e)
        return queued


def _loki_push(payload: Dict[str, Any]) -> Tuple[bool, str]:
    url = _loki_url()
    if not url:
        return False, "未配置 loki_url"
    timeout = _int_config("request_timeout", 10)
    try:
        resp = requests.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )
        if 200 <= resp.status_code < 300:
            return True, ""
        return False, "HTTP %s: %s" % (resp.status_code, resp.text[:200])
    except Exception as e:
        return False, str(e)


def push_once() -> int:
    """推送一轮待发送批次，返回成功数。"""
    if not _loki_url():
        return 0
    now = int(time.time())
    with _connection() as conn:
        rows = conn.execute(
            "SELECT * FROM pending_batches WHERE next_retry_at<=? ORDER BY id LIMIT 20",
            (now,)
        ).fetchall()
    success = 0
    for row in rows:
        try:
            streams = json.loads(row["streams"])
        except Exception as e:
            with _DB_LOCK, _connection() as conn:
                conn.execute("DELETE FROM pending_batches WHERE id=?", (row["id"],))
            logger.warning("[日志采集] 批次 %s JSON 损坏，已丢弃: %s", row["id"], e)
            continue
        ok, error = _loki_push({"streams": streams})
        with _DB_LOCK, _connection() as conn:
            if ok:
                conn.execute("DELETE FROM pending_batches WHERE id=?", (row["id"],))
                success += 1
            else:
                retry = row["retry_count"] + 1
                delay = min(300, 2 ** min(retry, 8))
                conn.execute("""
                    UPDATE pending_batches SET retry_count=?,next_retry_at=?,last_error=? WHERE id=?
                """, (retry, int(time.time()) + delay, error[:1000], row["id"]))
                if retry <= 3 or retry % 10 == 0:
                    logger.warning("[日志采集] 推送失败，批次=%s retry=%s error=%s", row["id"], retry, error)
    return success


def _scan_loop() -> None:
    interval = _int_config("scan_interval", 5)
    while not _STOP_EVENT.is_set():
        try:
            collect_once()
        except Exception as e:
            logger.warning("[日志采集] 扫描异常: %s", e)
        _STOP_EVENT.wait(interval)


def _push_loop() -> None:
    interval = _int_config("flush_interval", 2)
    while not _STOP_EVENT.is_set():
        try:
            push_once()
        except Exception as e:
            logger.warning("[日志采集] 推送线程异常: %s", e)
        _STOP_EVENT.wait(interval)


def import_promtail_positions(source_id: str, positions_file: str) -> Dict[str, Any]:
    """从 promtail positions yaml 导入 path/offset；解析失败时从 EOF 开始。"""
    imported = 0
    failed = 0
    try:
        import yaml
        with open(positions_file, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        positions = data.get("positions", data) if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning("[日志采集] 读取 promtail positions 失败 %s: %s", positions_file, e)
        return {"source_id": source_id, "imported": 0, "failed": 1, "error": str(e)}

    for path, offset in (positions.items() if isinstance(positions, dict) else []):
        path = str(path or "")
        if not path:
            continue
        try:
            value = int(offset)
            st = os.stat(path)
            with _DB_LOCK, _connection() as conn:
                conn.execute("""
                    INSERT INTO file_positions(source_id,path,dev,ino,offset,size,mtime_ns,updated_at)
                    VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(source_id,path,dev,ino) DO UPDATE SET
                      offset=excluded.offset,size=excluded.size,
                      mtime_ns=excluded.mtime_ns,updated_at=excluded.updated_at
                """, (source_id, path, st.st_dev, st.st_ino, value, st.st_size,
                      st.st_mtime_ns, int(time.time())))
            imported += 1
        except Exception:
            failed += 1
    with _DB_LOCK, _connection() as conn:
        conn.execute(
            "INSERT INTO meta(key,value) VALUES('promtail_positions_migrated','1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'"
        )
    return {"source_id": source_id, "imported": imported, "failed": failed}


def _cleanup_legacy_promtail() -> None:
    try:
        from core.promtail import cleanup_stale_promtail
        cleanup_stale_promtail()
    except Exception as e:
        logger.warning("[日志采集] 清理旧 promtail 失败: %s", e)


def start_log_collector() -> bool:
    if not _log_config().get("enabled", False):
        logger.info("日志采集未启用，跳过 Agent 内置采集器")
        return False
    _STOP_EVENT.clear()
    _cleanup_legacy_promtail()
    with _connection() as conn:
        conn.execute("SELECT 1")
    _sync_global_sources()
    if not any(name == "log-collector-scan" for name in [t.name for t in _THREADS]):
        scan_thread = threading.Thread(target=_scan_loop, name="log-collector-scan", daemon=True)
        push_thread = threading.Thread(target=_push_loop, name="log-collector-push", daemon=True)
        scan_thread.start()
        push_thread.start()
        _THREADS.extend([scan_thread, push_thread])
    logger.info("Agent 内置 Loki 日志采集器已启动，db=%s", _db_path())
    return True


def stop_log_collector() -> None:
    _STOP_EVENT.set()
    for thread in _THREADS:
        try:
            thread.join(timeout=5)
        except Exception:
            pass
    _THREADS.clear()
    logger.info("Agent 内置 Loki 日志采集器已停止")
