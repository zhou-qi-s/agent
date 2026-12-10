"""显控台停止任务。

复用通用停止任务：只停止 SQLite 当前安装记录回执中的受控 PID。
"""

from typing import Any, Dict

from core.task_utils.stop import stop_task


def xkt_stop_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 300) -> Dict[str, Any]:
    params = dict(parameters or {})
    params.setdefault("sub_dir", "displayConsole")
    result = stop_task(params, retry=retry, timeout=timeout)
    result["task_type"] = "xkt_stop"
    return result
