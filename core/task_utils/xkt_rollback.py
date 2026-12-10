"""显控台回滚任务。

复用通用回滚任务：成功后由 install_task 切换 current_installed，失败恢复旧版本。
"""

from typing import Any, Dict

from core.task_utils.rollback import rollback_task


def xkt_rollback_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 300) -> Dict[str, Any]:
    params = dict(parameters or {})
    params.setdefault("sub_dir", "displayConsole")
    result = rollback_task(params, retry=retry, timeout=timeout)
    result["task_type"] = "xkt_rollback"
    return result
