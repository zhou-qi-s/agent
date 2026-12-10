"""
回滚服务任务模块

普通应用不使用运行区：
    · 当前版本来自 SQLite current_installed=1
    · 目标版本必须是缓存区里已下载的版本
    · 停旧/装新/启新复用 stop_task / install_task / start_task
    · 失败时恢复旧版本为 current_installed=1
"""

import logging
import os
import subprocess
import time
from typing import Any, Dict, List, Optional

from utils.app_path import find_cache_version_dir, normalize_pid_list
from utils.config_loader import load_config
from core import app_state_store
from core.task_utils.install import install_task
from core.task_utils.start import start_task
from core.task_utils.stop import stop_task

# ── 全局配置 ──
_CONFIG = load_config()
_DOWNLOAD_BASE = _CONFIG.get("server", {}).get("download", "")

# 启动后等待确认进程存活的秒数（与 start.py 保持一致）
START_CONFIRM_WAIT = 60


# =============================================================================
# 结果构建
# =============================================================================

def _task_success(result: Dict[str, Any]) -> bool:
    return bool(result.get("success"))


def _task_message(result: Dict[str, Any]) -> str:
    return str(result.get("message", "") or "")


def _has_live_controlled_pid(current: Optional[Dict[str, Any]]) -> bool:
    """当前安装记录的 pid_file 中是否还有存活进程。"""
    if not current:
        return False
    pid_file = str(current.get("pid_file") or "").strip()
    if not pid_file or not os.path.isfile(pid_file):
        return False
    try:
        with open(pid_file, "r", encoding="utf-8") as f:
            pids = normalize_pid_list(f.read())
    except OSError:
        return False
    for pid in pids:
        if os.name == "nt":
            return True
        try:
            os.kill(pid, 0)
            return True
        except (OSError, ProcessLookupError):
            continue
    return False


def _build_result(
    task_id: str,
    success: bool,
    message: str,
    data: Optional[Dict[str, Any]] = None,
    error_type: str = "",
    error_message: str = "",
    tb: str = "",
) -> Dict[str, Any]:
    return {
        "success": success,
        # 顶层状态码（平台约定）: 3=成功 / 13=回滚失败
        "status": 3 if success else 13,
        "task_id": task_id,
        "task_type": "rollback",
        "message": message,
        "data": data or {},
        "error": (
            {}
            if success
            else {
                "error_type": error_type or "RollbackTaskError",
                "error_message": error_message or message,
                "traceback": tb,
            }
        ),
    }


# =============================================================================
# 进程与脚本工具
# =============================================================================

def _get_process_start_ticks(pid: int) -> Optional[int]:
    """读取 /proc/{pid}/stat 中进程的 starttime 字段（自系统启动以来的时钟滴答数）。

    用于后续校验时对比启动时间，防止 kill -9 后 PID 被回收复用导致误判"进程仍存活"。
    返回 None 表示读取失败（进程已不存在或平台不支持）。
    """
    if os.name == "nt":
        return None
    try:
        with open(f"/proc/{pid}/stat", "r") as f:
            stat = f.read().strip()
        # /proc/pid/stat 格式: "pid (comm) state ... starttime ..."
        # starttime 在 comm 之后为 0-indexed: 19
        # （原始 1-indexed 第 22 个字段，减去 pid/comm 两项偏移）
        parts = stat.rsplit(")", 1)
        if len(parts) != 2:
            return None
        fields = parts[1].split()
        if len(fields) < 20:
            return None
        return int(fields[19])  # starttime, 单位为时钟滴答(通常 100Hz)
    except (OSError, FileNotFoundError, ValueError):
        return None


def _is_zombie_or_dead(pid: int) -> bool:
    """检查进程是否为僵尸态(Z)或已死亡(X)，读取 /proc/{pid}/stat 的 state 字段。

    kill 后进程会短暂进入僵尸态，/proc/{pid} 仍存在、os.kill(pid,0) 仍成功，
    但进程实际已终止。此场景下仅靠 os.kill 无法识别，必须检查进程状态。
    """
    if os.name == "nt":
        return False
    try:
        with open(f"/proc/{pid}/stat", "r") as f:
            stat = f.read().strip()
        # 格式: "pid (comm) state ..."
        parts = stat.rsplit(")", 1)
        if len(parts) != 2:
            return False
        fields = parts[1].split()
        if len(fields) == 0:
            return False
        state = fields[0]  # 第一个字段是进程状态
        return state in ("Z", "z", "X", "x")
    except (OSError, FileNotFoundError):
        return False


def _process_exists(pid: int, expected_start_ticks: Optional[int] = None) -> bool:
    """检查进程是否真的存活（跨平台）。

    与 stop.py 保持一致的多重校验，防止误判：
    1. os.kill(pid, 0) 检查信号发送
    2. 检查 /proc/{pid}/stat 状态字段，Z(僵尸)或X(已死亡)视为已停止
    3. 对比 starttime，不一致说明 PID 已被回收复用（原进程已停止）
    """
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True,
            )
            return str(pid) in result.stdout
        except Exception:
            return False
    else:
        try:
            os.kill(pid, 0)
            # 僵尸/已死亡进程视为已停止
            if _is_zombie_or_dead(pid):
                logging.info(
                    "[rollback_task] PID %d 处于僵尸/死亡态，判定为已停止", pid
                )
                return False
            # starttime 比对：读不到说明 /proc/{pid}/stat 已不可读（进程正在消失），
            # 同样判定为已停止；读到但值不同说明 PID 被复用。
            if expected_start_ticks is not None:
                current_start = _get_process_start_ticks(pid)
                if current_start is None:
                    logging.info(
                        "[rollback_task] PID %d 的 starttime 已不可读（进程正在退出），"
                        "判定为已停止", pid,
                    )
                    return False
                if current_start != expected_start_ticks:
                    logging.warning(
                        "[rollback_task] PID %d 启动时间已变化 (之前=%s, 现在=%s)，"
                        "该 PID 已被其他进程复用，原进程已停止",
                        pid, expected_start_ticks, current_start,
                    )
                    return False
            return True
        except (OSError, ProcessLookupError):
            return False


def _execute_script(script_path: str, bin_dir: str, timeout: int) -> Dict[str, Any]:
    """执行脚本，返回 {success, exit_code, stdout, stderr}"""
    try:
        if os.name == "nt":
            proc = subprocess.run(
                [script_path],
                cwd=bin_dir,
                timeout=timeout,
                capture_output=True,
                text=True,
                shell=True,
            )
        else:
            proc = subprocess.run(
                ["bash", script_path],
                cwd=bin_dir,
                timeout=timeout,
                capture_output=True,
                text=True,
            )
        return {
            "success": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    except subprocess.TimeoutExpired:
        return {"success": False, "exit_code": -1, "stdout": "", "stderr": f"脚本执行超时 ({timeout}s)"}
    except Exception as e:
        return {"success": False, "exit_code": -1, "stdout": "", "stderr": f"脚本执行异常: {e}"}


# =============================================================================
# 路径解析
# =============================================================================

def _resolve_paths(service_name: str, target_version: str) -> tuple:
    """按数据库当前安装记录解析回滚参数。

    返回:
        (error, current, current_version, target_version_dir)
    """
    if not _DOWNLOAD_BASE:
        return (
            _build_result(
                "", False, "config.yaml 中未配置 server.download",
                error_type="ConfigMissing",
                error_message="server.download 未配置",
            ),
            None, "", "",
        )

    current = app_state_store.get_current_installed(service_name)
    if not current:
        return (
            _build_result(
                "", False, f"本地状态表中没有应用 {service_name} 的当前安装版本",
                error_type="CurrentInstalledNotFound",
                error_message="没有 current_installed=1 的版本，无法回滚",
            ),
            None, "", "",
        )
    current_version = str(current.get("version") or "").strip()

    target_version_dir = find_cache_version_dir(service_name, target_version, sub_dir)
    if not target_version_dir:
        return (
            _build_result(
                "", False,
                f"目标版本目录不存在: {os.path.join(_DOWNLOAD_BASE, service_name, target_version)}",
                error_type="TargetVersionNotFound",
                error_message=f"目标版本 {target_version} 未下载，无法回滚",
            ),
            current, current_version, "",
        )

    return None, current, current_version, target_version_dir


# =============================================================================
# 主入口
# =============================================================================

def rollback_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 300) -> Dict[str, Any]:
    """回滚到缓存区里已下载的指定版本，按数据库 current_installed=1 记录执行。"""
    task_id = str(parameters.get("task_id", "") or "").strip()
    service_name = str(parameters.get("service_name", "") or "").strip()
    target_version = str(parameters.get("version", "") or "").strip()
    sub_dir = str(parameters.get("sub_dir", "") or "").strip()

    missing: List[str] = []
    for key, val in [
        ("task_id", task_id),
        ("service_name", service_name),
        ("version", target_version),
    ]:
        if not val:
            missing.append(key)
    if missing:
        return _build_result(
            task_id, False, f"参数缺失: {', '.join(missing)}",
            error_type="ParameterMissing",
            error_message=f"缺失参数: {', '.join(missing)}",
        )

    steps: List[Dict[str, Any]] = []
    error, current, current_version, target_version_dir = _resolve_paths(service_name, target_version)
    if error:
        error["task_id"] = task_id
        error["data"] = {
            **(error.get("data") or {}),
            "service_name": service_name,
            "target_version": target_version,
            "steps": steps,
        }
        return error

    logging.info("[rollback_task] service=%s, current=%s, target=%s",
                 service_name, current_version or "(无)", target_version)

    if current_version == target_version:
        return _build_result(task_id, True, f"当前版本已是 {target_version}，无需回滚", data={
            "service_name": service_name,
            "version": target_version,
            "status": "already_on_target",
            "steps": steps,
        })

    # ── Step 1: 停止当前安装版本 ──
    was_running = (
        app_state_store.normalize_status(current.get("runtime_status"))
        == app_state_store.STATUS_RUNNING
        or _has_live_controlled_pid(current)
    )
    if was_running:
        stop_result = stop_task({
            "task_id": f"{task_id}-stop",
            "service_name": service_name,
            "sub_dir": sub_dir,
        }, retry=0, timeout=min(timeout, 60))
        steps.append({
            "step": "stop_current",
            "success": _task_success(stop_result),
            "message": _task_message(stop_result),
            "data": stop_result.get("data", {}),
        })
        if not _task_success(stop_result):
            return _build_result(
                task_id, False, f"停止当前版本失败: {_task_message(stop_result)}",
                data={"service_name": service_name, "current_version": current_version,
                      "target_version": target_version, "steps": steps},
                error_type="RollbackStopFailed",
                error_message=_task_message(stop_result),
            )
    else:
        steps.append({
            "step": "stop_current", "success": True,
            "message": "当前版本未运行，跳过停止",
        })

    # ── Step 2: 安装目标版本（成功后 current_installed 指向目标版本）──
    software_id = str(parameters.get("softwareId") or parameters.get("software_id")
                      or app_state_store.find_software_id_by_version(service_name, target_version)
                      or service_name).strip()
    install_params: Dict[str, Any] = {
        "task_id": task_id,
        "service_name": service_name,
        "file_name": software_id,
        "version": target_version,
        "sub_dir": sub_dir,
    }
    for _key in ("install_scripts", "execute_script", "app_id", "softwareId",
                 "software_id", "application_id", "app_type"):
        if _key in parameters and parameters[_key] is not None:
            install_params[_key] = parameters[_key]

    install_result = install_task(install_params, retry=retry, timeout=timeout)
    steps.append({
        "step": "install_target",
        "success": _task_success(install_result),
        "message": _task_message(install_result),
        "data": install_result.get("data", {}),
    })
    if not _task_success(install_result):
        app_state_store.restore_installed(service_name, current_version)
        return _build_result(
            task_id, False, f"安装目标版本失败，已恢复当前安装版本: {_task_message(install_result)}",
            data={"service_name": service_name, "current_version": current_version,
                  "target_version": target_version, "steps": steps},
            error_type="RollbackInstallFailed",
            error_message=_task_message(install_result),
        )

    # ── Step 3: 原版本在运行才启动目标版本 ──
    if not was_running:
        steps.append({
            "step": "start_target", "success": True,
            "message": "原版本未运行，回滚后保持未运行",
        })
        return _build_result(task_id, True,
                             f"回滚完成: {current_version or '无'} → {target_version}",
                             data={"status": "rollback_done", "service_name": service_name,
                                   "old_version": current_version, "current_version": target_version,
                                   "target_version_dir": target_version_dir, "steps": steps})

    start_result = start_task({
        "task_id": task_id,
        "service_name": service_name,
        "version": target_version,
        "sub_dir": sub_dir,
    }, retry=retry, timeout=timeout)
    steps.append({
        "step": "start_target",
        "success": _task_success(start_result),
        "message": _task_message(start_result),
        "data": start_result.get("data", {}),
    })
    if not _task_success(start_result):
        app_state_store.restore_installed(service_name, current_version)
        recovery = start_task({
            "task_id": f"{task_id}-recover",
            "service_name": service_name,
            "version": current_version,
            "sub_dir": sub_dir,
        }, retry=0, timeout=timeout)
        steps.append({
            "step": "recover_old",
            "success": _task_success(recovery),
            "message": "旧版本恢复启动" + ("成功" if _task_success(recovery) else "失败"),
            "data": recovery.get("data", {}),
        })
        return _build_result(
            task_id, False, f"启动目标版本失败，已恢复当前安装版本: {_task_message(start_result)}",
            data={"service_name": service_name, "current_version": current_version,
                  "target_version": target_version, "steps": steps},
            error_type="RollbackStartFailed",
            error_message=_task_message(start_result),
        )

    return _build_result(task_id, True,
                         f"回滚完成: {current_version or '无'} → {target_version}",
                         data={"status": "rollback_done", "service_name": service_name,
                               "old_version": current_version, "current_version": target_version,
                               "target_version_dir": target_version_dir, "steps": steps})




# ── 自测入口 ──

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    result = rollback_task({
        "task_id": "test-rollback-001",
        "service_name": "hellogitworld-master",
        "version": "1.0.0",
    })

    print("\n" + "=" * 60)
    print("  回滚任务结果")
    print("=" * 60)
    print(f"  task_id : {result.get('task_id', '')}")
    print(f"  成功    : {result['success']}")
    print(f"  消息    : {result['message']}")
    data = result.get("data", {})
    if data:
        for key in ("service_name", "old_version", "current_version", "status", "pid", "component_dir"):
            print(f"  {key}: {data.get(key, 'N/A')}")
    steps = data.get("steps", [])
    if steps:
        print("\n  步骤详情:")
        for s in steps:
            status = "OK" if s.get("success") else "FAIL"
            print(f"  [{status}] {s.get('step')}: {s.get('message')}")
    if not result["success"]:
        err = result.get("error", {})
        print(f"  错误类型: {err.get('error_type', '')}")
        print(f"  错误信息: {err.get('error_message', '')}")
    print("=" * 60)
