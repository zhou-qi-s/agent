"""显控台卸载任务。

复用通用卸载任务：当前版本来自 SQLite current_installed=1，不清理运行区目录。
"""

from typing import Any, Dict

from core.task_utils.uninstall import uninstall_task


def xkt_uninstall_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 300) -> Dict[str, Any]:
    params = dict(parameters or {})
    params.setdefault("sub_dir", "displayConsole")
    result = uninstall_task(params, retry=retry, timeout=timeout)
    result["task_type"] = "xkt_uninstall"
    return result
