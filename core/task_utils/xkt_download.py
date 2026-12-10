"""显控台下载任务。

与虚拟机应用使用同一套下载实现，仅通过 sub_dir=displayConsole 区分缓存目录。
"""

from typing import Any, Dict

from core.task_utils.download import download_task


def xkt_download_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 300) -> Dict[str, Any]:
    params = dict(parameters or {})
    params.setdefault("sub_dir", "displayConsole")
    result = download_task(params, retry=retry, timeout=timeout)
    result["task_type"] = "xkt_download"
    return result
