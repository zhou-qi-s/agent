"""
Agent 本地应用状态库。

说明：
- 不使用独立数据库服务，复用 config.yaml 中 log_collect.database 指向的 SQLite 文件；
- 每个「应用 + 版本」只保留一行状态记录；
- 这一行里用多个状态字段分别保存下载、安装、运行状态：
  download_status / install_status / runtime_status；
- current_installed 是唯一当前安装标记：同一 service_name 下只能有一条为 1，
  其它下载版本都是 0；安装回执路径也保存在同一行，不再依赖独立运行区目录；
- 状态更新是 UPSERT，不追加多条历史记录。
"""
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from utils.config_loader import load_config


_INITIALIZED = False
_LOCK = threading.RLock()

DEFAULT_DB_PATH = "/var/cache/agent/log-collector.db"

STATUS_NOT_DOWNLOADED = "未下载"
STATUS_DOWNLOADED = "已下载"
STATUS_NOT_INSTALLED = "未安装"
STATUS_INSTALLED = "已安装"
STATUS_NOT_RUNNING = "未运行"
STATUS_RUNNING = "运行中"

STATUS_FIELDS = {
    "download_status": {STATUS_NOT_DOWNLOADED, STATUS_DOWNLOADED},
    "install_status": {STATUS_NOT_INSTALLED, STATUS_INSTALLED},
    "runtime_status": {STATUS_NOT_RUNNING, STATUS_RUNNING},
}

_ALIASES = {
    "": STATUS_NOT_DOWNLOADED,
    "未下载": STATUS_NOT_DOWNLOADED,
    "notdownloaded": STATUS_NOT_DOWNLOADED,
    "not_downloaded": STATUS_NOT_DOWNLOADED,
    "NOT_DOWNLOADED": STATUS_NOT_DOWNLOADED,
    "deleted": STATUS_NOT_DOWNLOADED,
    "cache_cleared": STATUS_NOT_DOWNLOADED,
    "已下载": STATUS_DOWNLOADED,
    "downloaded": STATUS_DOWNLOADED,
    "download_success": STATUS_DOWNLOADED,
    "downloaded_and_extracted": STATUS_DOWNLOADED,
    "未安装": STATUS_NOT_INSTALLED,
    "not_installed": STATUS_NOT_INSTALLED,
    "installed": STATUS_INSTALLED,
    "install_success": STATUS_INSTALLED,
    "未运行": STATUS_NOT_RUNNING,
    "not_running": STATUS_NOT_RUNNING,
    "stopped": STATUS_NOT_RUNNING,
    "运行中": STATUS_RUNNING,
    "running": STATUS_RUNNING,
    "started": STATUS_RUNNING,
    "start_success": STATUS_RUNNING,
}


def normalize_status(value: Any) -> str:
    """把任务状态归一化为前端可识别的中文状态。"""
    text = str(value or "").strip()
    if text in _ALIASES:
        return _ALIASES[text]
    return _ALIASES.get(text.lower(), text or STATUS_NOT_DOWNLOADED)


def final_status(row: Dict[str, Any]) -> str:
    """按运行 > 安装 > 下载的顺序汇总成下载弹窗展示状态。"""
    runtime = normalize_status(row.get("runtime_status"))
    install = normalize_status(row.get("install_status"))
    download = normalize_status(row.get("download_status"))
    if runtime == STATUS_RUNNING:
        return STATUS_RUNNING
    if install == STATUS_INSTALLED:
        return STATUS_INSTALLED
    if download == STATUS_DOWNLOADED:
        return STATUS_DOWNLOADED
    return STATUS_NOT_DOWNLOADED


def _db_path() -> str:
    config = load_config() or {}
    configured = (config.get("log_collect") or {}).get("database")
    return str(configured or DEFAULT_DB_PATH)


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS agent_app_state (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_name TEXT NOT NULL,
            app_name TEXT NOT NULL,
            file_name TEXT NOT NULL DEFAULT '',
            version TEXT NOT NULL,
            software_id TEXT NOT NULL DEFAULT '',
            application_id TEXT,
            app_type INTEGER,
            download_status TEXT NOT NULL DEFAULT '未下载',
            install_status TEXT NOT NULL DEFAULT '未安装',
            runtime_status TEXT NOT NULL DEFAULT '未运行',
            current_installed INTEGER NOT NULL DEFAULT 0,
            install_path TEXT NOT NULL DEFAULT '',
            start_script TEXT NOT NULL DEFAULT '',
            stop_script TEXT NOT NULL DEFAULT '',
            uninstall_script TEXT NOT NULL DEFAULT '',
            pid_file TEXT NOT NULL DEFAULT '',
            detail TEXT,
            source TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(service_name, app_name, version, software_id)
        )
    """)
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_app_state_unique
        ON agent_app_state(service_name, app_name, version, software_id)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_agent_app_state_name
        ON agent_app_state(service_name, app_name, version)
    """)
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_app_state_current_installed
        ON agent_app_state(service_name) WHERE current_installed = 1
    """)
    conn.commit()


def _migrate_legacy_status_table(conn: sqlite3.Connection, columns: set) -> None:
    """把早期单 status 列结构迁移成多状态字段结构。"""
    conn.execute("DROP INDEX IF EXISTS idx_agent_app_state_unique")
    conn.execute("DROP INDEX IF EXISTS idx_agent_app_state_name")
    conn.execute("DROP INDEX IF EXISTS idx_agent_app_state_lookup")
    conn.execute("ALTER TABLE agent_app_state RENAME TO agent_app_state_old_20261208")
    _create_schema(conn)

    legacy_rows = conn.execute(
        "SELECT * FROM agent_app_state_old_20261208 ORDER BY id ASC"
    ).fetchall()
    latest = {}
    for row in legacy_rows:
        item = dict(row)
        key = (
            item.get("service_name") or "",
            item.get("app_name") or "",
            item.get("version") or "",
            item.get("software_id") or "",
        )
        latest[key] = item

    now = int(time.time())
    for (service_name, app_name, version, software_id), item in latest.items():
        if not service_name or not version:
            continue
        status = normalize_status(item.get("status"))
        values = {
            "download_status": STATUS_NOT_DOWNLOADED,
            "install_status": STATUS_NOT_INSTALLED,
            "runtime_status": STATUS_NOT_RUNNING,
        }
        for field, allowed in STATUS_FIELDS.items():
            if status in allowed:
                values[field] = status
                break
        conn.execute("""
            INSERT OR REPLACE INTO agent_app_state(
                service_name, app_name, version, software_id, application_id, app_type,
                download_status, install_status, runtime_status,
                detail, source, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            service_name, app_name, version, software_id,
            item.get("application_id") or "", item.get("app_type"),
            values["download_status"], values["install_status"], values["runtime_status"],
            item.get("detail") or "legacy migration", item.get("source") or "legacy",
            int(item.get("created_at") or now), now
        ))
    conn.commit()


def _connect() -> sqlite3.Connection:
    global _INITIALIZED
    path = _db_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    if not _INITIALIZED:
        with _LOCK:
            if not _INITIALIZED:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                exists = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='agent_app_state'"
                ).fetchone()
                if exists:
                    columns = {row["name"] for row in conn.execute("PRAGMA table_info(agent_app_state)")}
                    if "download_status" not in columns:
                        _migrate_legacy_status_table(conn, columns)
                    columns = {row["name"] for row in conn.execute("PRAGMA table_info(agent_app_state)")}
                    if "file_name" not in columns:
                        conn.execute("ALTER TABLE agent_app_state ADD COLUMN file_name TEXT NOT NULL DEFAULT ''")
                        conn.execute("UPDATE agent_app_state SET file_name=app_name WHERE file_name=''")
                        conn.commit()
                    new_columns = {
                        "current_installed": "INTEGER NOT NULL DEFAULT 0",
                        "install_path": "TEXT NOT NULL DEFAULT ''",
                        "start_script": "TEXT NOT NULL DEFAULT ''",
                        "stop_script": "TEXT NOT NULL DEFAULT ''",
                        "uninstall_script": "TEXT NOT NULL DEFAULT ''",
                        "pid_file": "TEXT NOT NULL DEFAULT ''",
                    }
                    changed = False
                    for name, ddl in new_columns.items():
                        if name not in columns:
                            conn.execute(f"ALTER TABLE agent_app_state ADD COLUMN {name} {ddl}")
                            changed = True
                    columns = {row["name"] for row in conn.execute("PRAGMA table_info(agent_app_state)")}
                    if changed:
                        # 迁移已有安装状态：优先运行中，其次已安装；每个应用只保留一个 1。
                        conn.execute("UPDATE agent_app_state SET current_installed=0")
                        rows = conn.execute("""
                            SELECT id, service_name, install_status, runtime_status, updated_at
                            FROM agent_app_state
                        """).fetchall()
                        latest: Dict[str, Any] = {}
                        for row in rows:
                            if normalize_status(row["runtime_status"]) == STATUS_RUNNING:
                                rank = 2
                            elif normalize_status(row["install_status"]) == STATUS_INSTALLED:
                                rank = 1
                            else:
                                continue
                            key = str(row["service_name"] or "")
                            candidate = (rank, int(row["updated_at"] or 0), int(row["id"] or 0), int(row["id"] or 0))
                            if key not in latest or candidate > latest[key][0]:
                                latest[key] = (candidate, int(row["id"] or 0))
                        for _, row_id in latest.values():
                            conn.execute(
                                "UPDATE agent_app_state SET current_installed=1 WHERE id=?", (row_id,)
                            )
                        conn.commit()
                _create_schema(conn)
                _INITIALIZED = True
    return conn


def _to_int(value: Any) -> Optional[int]:
    try:
        return int(str(value).strip()) if str(value or "").strip() else None
    except (TypeError, ValueError):
        return None


def find_rows_by_software_id(service_name: str, software_id: Any) -> List[Dict[str, Any]]:
    """按应用身份 + 仓库包ID查状态行；softwareId 是物理缓存目录身份。"""
    sid = str(software_id or "").strip()
    name = str(service_name or "").strip()
    if not name or not sid:
        return []
    conn = _connect()
    try:
        with _LOCK:
            rows = conn.execute("""
                SELECT * FROM agent_app_state
                 WHERE service_name=? AND software_id=?
                 ORDER BY updated_at DESC, id DESC
            """, (name, sid)).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def find_version_by_software_id(service_name: str, software_id: Any) -> str:
    """由应用身份 + 仓库包ID反查展示版本号。"""
    rows = find_rows_by_software_id(service_name, software_id)
    return str(rows[0].get("version") or "").strip() if rows else ""


def find_service_by_software_id(software_id: Any) -> str:
    """按仓库包ID反查应用身份；用于兼容老调用方只传 file_name 的场景。"""
    sid = str(software_id or "").strip()
    if not sid:
        return ""
    conn = _connect()
    try:
        with _LOCK:
            row = conn.execute("""
                SELECT service_name FROM agent_app_state
                 WHERE software_id=?
                 ORDER BY updated_at DESC, id DESC LIMIT 1
            """, (sid,)).fetchone()
    finally:
        conn.close()
    return str(row["service_name"] or "").strip() if row else ""


def find_software_id_by_version(service_name: str, version: Any) -> str:
    """由应用身份 + 展示版本反查仓库包ID（缓存目录名）。"""
    name = str(service_name or "").strip()
    ver = str(version or "").strip()
    if not name or not ver:
        return ""
    conn = _connect()
    try:
        with _LOCK:
            row = conn.execute("""
                SELECT software_id FROM agent_app_state
                 WHERE service_name=? AND version=?
                 ORDER BY updated_at DESC, id DESC LIMIT 1
            """, (name, ver)).fetchone()
    finally:
        conn.close()
    return str(row["software_id"] or "").strip() if row else ""


def update_status(service_name: str, version: str, field: str, status: Any,
                  software_id: Any = None, application_id: Any = None,
                  app_name: Any = None, app_type: Any = None,
                  detail: Any = None, source: Any = None,
                  file_name: Any = None) -> Dict[str, Any]:
    """更新某个应用版本的单个状态字段。每个应用版本只保留一行。"""
    service_name = str(service_name or "").strip()
    version = str(version or "").strip()
    if not service_name or not version or field not in STATUS_FIELDS:
        return {}

    value = normalize_status(status)
    if value not in STATUS_FIELDS[field]:
        return {}

    # 新模型：version 是展示版本（3.9.2），software_id 是缓存目录身份（1401）。
    # 老调用方只传 version，这里尝试从既有状态行补软件ID，避免 UPSERT 出重复行。
    if not str(software_id or "").strip():
        rows = list_current_status(service_name)
        matched = [row for row in rows if str(row.get("version") or "").strip() == version]
        if matched:
            software_id = str(matched[0].get("software_id") or "").strip()

    now = int(time.time())
    software_id = str(software_id or "").strip()
    app_name = str(app_name or service_name).strip()
    file_name = str(file_name or app_name).strip()
    # INSERT 分支必须把本次状态放进对应字段，否则 ON CONFLICT 的
    # "{field}=excluded.{field}" 会拿到默认值，把"已下载/已安装/运行中"写回去。
    initial_values = {
        "download_status": STATUS_NOT_DOWNLOADED,
        "install_status": STATUS_NOT_INSTALLED,
        "runtime_status": STATUS_NOT_RUNNING,
    }
    initial_values[field] = value
    conn = _connect()
    try:
        with _LOCK:
            conn.execute("""
                INSERT INTO agent_app_state(
                    service_name, app_name, file_name, version, software_id, application_id, app_type,
                    download_status, install_status, runtime_status,
                    detail, source, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(service_name, app_name, version, software_id) DO UPDATE SET
                    file_name=COALESCE(NULLIF(excluded.file_name, ''), agent_app_state.file_name),
                    application_id=COALESCE(NULLIF(excluded.application_id, ''), agent_app_state.application_id),
                    app_type=COALESCE(excluded.app_type, agent_app_state.app_type),
                    {field}=excluded.{field},
                    detail=excluded.detail,
                    source=excluded.source,
                    updated_at=excluded.updated_at
            """.format(field=field), (
                service_name, app_name, file_name, version, software_id,
                str(application_id or "").strip(), _to_int(app_type),
                initial_values["download_status"], initial_values["install_status"], initial_values["runtime_status"],
                str(detail or "").strip(), str(source or "").strip(), now, now
            ))
            row = conn.execute("""
                SELECT * FROM agent_app_state
                WHERE service_name=? AND app_name=? AND version=? AND software_id=?
            """, (service_name, app_name, version, software_id)).fetchone()
            conn.commit()
    finally:
        conn.close()
    return dict(row) if row else {}


def _resolve_service_name(name: str) -> str:
    """应用名就是 service_name；不做别名猜测，不用进程名或目录名反推。"""
    return str(name or "").strip()


def mark_installed(service_name: str, version: str, software_id: Any = None,
                   application_id: Any = None, file_name: Any = None,
                   app_type: Any = None, install_path: str = "",
                   start_script: str = "", stop_script: str = "",
                   uninstall_script: str = "", pid_file: str = "") -> Dict[str, Any]:
    """安装成功后只保留一个已安装版本，其他版本安装状态归零。

    current_installed 是唯一权威字段：目标版本置 1，同应用其它版本全部置 0。
    安装回执路径保存在同一行，供启动/停止/升级/卸载使用。
    """
    service_name = _resolve_service_name(service_name)
    row = update_status(
        service_name=service_name,
        version=version,
        field="install_status",
        status=STATUS_INSTALLED,
        software_id=software_id,
        application_id=application_id,
        app_name=service_name,
        file_name=file_name,
        app_type=app_type,
        detail="install success",
        source="install_task",
    )
    conn = _connect()
    try:
        with _LOCK:
            now = int(time.time())
            conn.execute("UPDATE agent_app_state SET current_installed=0 WHERE service_name=?",
                         (service_name,))
            conn.execute("""
                UPDATE agent_app_state
                SET install_status=CASE WHEN version=? THEN ? ELSE ? END,
                    runtime_status=CASE WHEN version=? THEN runtime_status ELSE ? END,
                    current_installed=CASE WHEN version=? THEN 1 ELSE 0 END,
                    install_path=CASE WHEN ?='' THEN install_path ELSE ? END,
                    start_script=CASE WHEN ?='' THEN start_script ELSE ? END,
                    stop_script=CASE WHEN ?='' THEN stop_script ELSE ? END,
                    uninstall_script=CASE WHEN ?='' THEN uninstall_script ELSE ? END,
                    pid_file=CASE WHEN ?='' THEN pid_file ELSE ? END,
                    updated_at=?
                WHERE service_name=?
            """, (
                version, STATUS_INSTALLED, STATUS_NOT_INSTALLED,
                version, STATUS_NOT_RUNNING,
                version,
                str(install_path or ""), str(install_path or ""),
                str(start_script or ""), str(start_script or ""),
                str(stop_script or ""), str(stop_script or ""),
                str(uninstall_script or ""), str(uninstall_script or ""),
                str(pid_file or ""), str(pid_file or ""),
                now, service_name,
            ))
            conn.commit()
            row = conn.execute("""
                SELECT * FROM agent_app_state
                WHERE service_name=? AND version=? AND (?='' OR software_id=?)
                ORDER BY updated_at DESC, id DESC LIMIT 1
            """, (service_name, version, str(software_id or ""), str(software_id or ""))).fetchone()
    finally:
        conn.close()
    return dict(row) if row else row


def mark_running(service_name: str, version: str) -> None:
    """启动成功后只保留一个运行中版本。"""
    service_name = _resolve_service_name(service_name)
    conn = _connect()
    try:
        with _LOCK:
            conn.execute("""
                UPDATE agent_app_state
                SET install_status=CASE WHEN version=? THEN '已安装' ELSE install_status END,
                    runtime_status=CASE WHEN version=? THEN '运行中' ELSE '未运行' END,
                    updated_at=?
                WHERE service_name=?
            """, (version, version, int(time.time()), service_name))
            conn.commit()
    finally:
        conn.close()


def mark_stopped(service_name: str) -> None:
    """停止成功后清除运行标记，但保留安装状态和当前安装标记。"""
    service_name = _resolve_service_name(service_name)
    conn = _connect()
    try:
        with _LOCK:
            conn.execute("""
                UPDATE agent_app_state
                SET runtime_status='未运行', updated_at=?
                WHERE service_name=?
            """, (int(time.time()), service_name))
            conn.commit()
    finally:
        conn.close()


def mark_uninstalled(service_name: str, version: str) -> None:
    """卸载成功后清除该版本的安装/运行/当前安装标记。"""
    service_name = _resolve_service_name(service_name)
    conn = _connect()
    try:
        with _LOCK:
            conn.execute("""
                UPDATE agent_app_state
                SET install_status=?, runtime_status=?, current_installed=0,
                    install_path='', start_script='', stop_script='',
                    uninstall_script='', pid_file='', updated_at=?
                WHERE service_name=? AND version=?
            """, (STATUS_NOT_INSTALLED, STATUS_NOT_RUNNING, int(time.time()),
                  service_name, str(version or "").strip()))
            conn.commit()
    finally:
        conn.close()


def restore_installed(service_name: str, version: str) -> None:
    """回滚时恢复旧版本为唯一当前安装版本。"""
    service_name = _resolve_service_name(service_name)
    conn = _connect()
    try:
        with _LOCK:
            conn.execute("UPDATE agent_app_state SET current_installed=0 WHERE service_name=?",
                         (service_name,))
            conn.execute("""
                UPDATE agent_app_state
                SET install_status=?, runtime_status=?, current_installed=1, updated_at=?
                WHERE service_name=? AND version=?
            """, (STATUS_INSTALLED, STATUS_NOT_RUNNING, int(time.time()),
                  service_name, str(version or "").strip()))
            conn.commit()
    finally:
        conn.close()


def get_current_installed(name: str) -> Optional[Dict[str, Any]]:
    """查唯一当前安装版本：current_installed=1。"""
    target = str(name or "").strip()
    if not target:
        return None
    conn = _connect()
    try:
        with _LOCK:
            row = conn.execute("""
                SELECT * FROM agent_app_state
                WHERE service_name=? AND current_installed=1
                LIMIT 1
            """, (target,)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def find_current_version(name: str) -> Optional[Dict[str, Any]]:
    """兼容旧调用：优先返回唯一当前安装版本。"""
    target = str(name or "").strip()
    if not target:
        return None
    current = get_current_installed(target)
    if current:
        return current
    matched = list_current_status(target)
    for row in matched:
        if normalize_status(row.get("runtime_status")) == STATUS_RUNNING:
            return row
    for row in matched:
        if normalize_status(row.get("install_status")) == STATUS_INSTALLED:
            return row
    return matched[0] if matched else None


def record_status(service_name: str, version: str, status: Any, **kwargs: Any) -> Dict[str, Any]:
    """兼容旧调用：根据状态值自动选择 download/install/runtime 字段。"""
    value = normalize_status(status)
    for field, allowed in STATUS_FIELDS.items():
        if value in allowed:
            return update_status(service_name, version, field, value, **kwargs)
    return {}


def list_current_status(service_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """返回应用版本状态；每行都有独立的下载、安装、运行字段。"""
    sql = "SELECT * FROM agent_app_state"
    params = []
    if service_name:
        sql += " WHERE service_name=?"
        params.append(str(service_name).strip())
    sql += " ORDER BY updated_at DESC, id DESC"

    conn = _connect()
    try:
        with _LOCK:
            rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    result = []
    for row in rows:
        item = dict(row)
        item["download_status"] = normalize_status(item.get("download_status"))
        item["install_status"] = normalize_status(item.get("install_status"))
        item["runtime_status"] = normalize_status(item.get("runtime_status"))
        item["status"] = final_status(item)
        result.append(item)
    return result
