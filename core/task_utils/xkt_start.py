"""显控台启动任务。

复用通用启动任务：当前版本只认 SQLite current_installed=1，脚本路径优先取安装回执。
"""

from typing import Any, Dict

from core.task_utils.start import start_task


def xkt_start_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 300) -> Dict[str, Any]:
    params = dict(parameters or {})
    params.setdefault("sub_dir", "displayConsole")
    result = start_task(params, retry=retry, timeout=timeout)
    result["task_type"] = "xkt_start"
    return result
