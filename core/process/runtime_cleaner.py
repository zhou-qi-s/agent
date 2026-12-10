"""
运行状态兜底清理模块

运行区已取消。运行状态统一保存在 SQLite（agent_app_state）中：
    runtime_status = 运行中，pid_file = 启动脚本回执里的 PID 文件

本模块作为兜底，独立于 process_info 运行：
    遍历 SQLite 中 runtime_status='运行中' 的服务
      · 读取 pid_file 中的 PID
      · PID 全部失效 → 写回 runtime_status='未运行'
"""

import logging
from typing import Any, Dict, List

from core import app_state_store


def clean_dead_runtimes() -> Dict[str, Any]:
    """检查 SQLite 中标记为运行中的应用，进程不存在则纠正为未运行。"""
    checked, corrected = 0, 0
    errors: List[str] = []

    try:
        rows = app_state_store.list_current_status()
    except Exception as e:
        logging.warning("[RuntimeCleaner] 读取 Agent 状态表失败: %s", e)
        return {"success": False, "checked": 0, "corrected": 0,
                "errors": [str(e)]}

    for row in rows:
        service_name = str(row.get("service_name") or "").strip()
        if not service_name:
            continue
        if app_state_store.normalize_status(row.get("runtime_status")) != app_state_store.STATUS_RUNNING:
            continue

        checked += 1
        pid_file = str(row.get("pid_file") or "").strip()
        pids: List[int] = []
        if pid_file:
            try:
                import os
                if os.path.isfile(pid_file):
                    with open(pid_file, "r", encoding="utf-8") as f:
                        pids = [int(x.strip()) for x in f if x.strip().lstrip("-").isdigit()]
            except Exception as e:
                errors.append(f"{service_name}: {e}")

        alive = []
        for pid in pids:
            try:
                import psutil
                if psutil.pid_exists(pid):
                    alive.append(pid)
            except Exception:
                pass

        if alive:
            continue

        try:
            app_state_store.mark_stopped(service_name)
            corrected += 1
            logging.warning("[RuntimeCleaner] 服务 %s 已无存活进程，纠正为未运行", service_name)
        except Exception as e:
            errors.append(f"{service_name}: {e}")

    return {
        "success": not errors,
        "checked": checked,
        "corrected": corrected,
        "errors": errors,
    }
