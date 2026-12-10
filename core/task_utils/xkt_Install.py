"""显控台安装任务。

与虚拟机应用使用同一套 SQLite current_installed 模型，仅缓存目录多一层 displayConsole。
"""

from typing import Any, Dict

from core.task_utils.install import install_task


def xkt_install_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 300) -> Dict[str, Any]:
    params = dict(parameters or {})
    params.setdefault("sub_dir", "displayConsole")
    result = install_task(params, retry=retry, timeout=timeout)
    result["task_type"] = "xkt_install"
    return result
