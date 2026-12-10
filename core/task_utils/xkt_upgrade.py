"""显控台升级任务。

复用通用升级任务：旧版本来自 SQLite current_installed=1，不操作运行区软链接。
"""

from typing import Any, Dict

from core.task_utils.upgrade import upgrade_task


def xkt_upgrade_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 300) -> Dict[str, Any]:
    params = dict(parameters or {})
    params.setdefault("sub_dir", "displayConsole")
    result = upgrade_task(params, retry=retry, timeout=timeout)
    result["task_type"] = "xkt_upgrade"
    return result
