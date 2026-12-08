"""日志采集源管理任务处理器。"""

import os
from typing import Any, Dict, Tuple


def _success(action: str, data: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    payload = dict(data or {})
    payload["action"] = action
    return True, payload


def _fail(error: str) -> Tuple[bool, Dict[str, Any]]:
    return False, {"error_type": "LogSourceError", "error_message": error}


def log_source_upsert_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 90):
    try:
        from core.log_collect import upsert_source

        source_id = str(parameters.get("source_id") or "").strip()
        path = str(parameters.get("path") or "").strip()
        if not source_id or not path:
            return _fail("缺少 source_id 或 path")
        status = upsert_source(
            source_id=source_id,
            path=path,
            job=str(parameters.get("job") or "app"),
            namespace=str(parameters.get("namespace") or "{app}"),
            enabled=str(parameters.get("enabled", "true")).lower() not in ("0", "false", "no"),
            start_position=str(parameters.get("start_position") or "end"),
        )
        positions_file = str(parameters.get("positions_file") or "").strip()
        if positions_file and os.path.exists(positions_file):
            from core.log_collect import import_promtail_positions
            imported = import_promtail_positions(source_id, positions_file)
            status["positions"] = imported
        return _success("upsert", status)
    except Exception as e:
        return _fail(str(e))


def log_source_delete_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 90):
    try:
        from core.log_collect import delete_source

        source_id = str(parameters.get("source_id") or "").strip()
        if not source_id:
            return _fail("缺少 source_id")
        return _success("delete", delete_source(source_id))
    except Exception as e:
        return _fail(str(e))


def log_source_status_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 90):
    try:
        from core.log_collect import status_source

        source_id = str(parameters.get("source_id") or "").strip() or None
        return _success("status", status_source(source_id))
    except Exception as e:
        return _fail(str(e))
