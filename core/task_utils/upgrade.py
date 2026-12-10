"""
升级服务任务模块

完整流程：校验目标缓存包 → 停止数据库当前安装版本 → 安装目标版本 → 启动 → 回写 current_installed。

普通应用不再使用运行区：
    · 旧版本唯一来源：SQLite agent_app_state 中 current_installed=1 的记录
    · 旧版本停止脚本/受控 PID：优先取同条记录里的安装回执路径
    · 新版本来源：节点缓存区已下载版本（升级不下载）
    · 成功后由 install_task 把目标版本置为 current_installed=1
    · 失败时恢复旧版本为 current_installed=1，并按需重启旧版本
"""

import logging
import os
import subprocess
import traceback
from typing import Any, Dict, List, Optional

from utils.app_path import find_cache_version_dir, list_cache_versions, normalize_pid_list
from utils.config_loader import load_config
from core import app_state_store
from core.task_utils.install import install_task
from core.task_utils.start import start_task
from core.task_utils.stop import stop_task

# ── 全局配置 ──
_CONFIG = load_config()
_DOWNLOAD_BASE = _CONFIG.get("server", {}).get("download", "")


# =============================================================================
# 结果构建
# =============================================================================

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
        # 顶层状态码（平台约定）: 3=已启动 / 7=升级失败
        "status": 3 if success else 7,
        "task_id": task_id,
        "task_type": "upgrade",
        "message": message,
        "data": data or {},
        "error": (
            {}
            if success
            else {
                "error_type": error_type or "UpgradeTaskError",
                "error_message": error_message or message,
                "traceback": tb,
            }
        ),
    }


def _task_success(result: Dict[str, Any]) -> bool:
    """兼容两种任务返回格式（download 用 result，install/start 用 success）"""
    if "success" in result:
        return bool(result["success"])
    if "result" in result:
        return bool(result["result"])
    return False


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


# =============================================================================
# 进程检测工具
# =============================================================================

def _get_process_start_ticks(pid: int) -> Optional[int]:
    """读取 /proc/{pid}/stat 的 starttime，用于 PID 复用检测。

    kill -9 后 PID 可能被内核回收并被新进程复用，仅靠 PID 存在性判断会误判。
    返回 None 表示读取失败（进程已不存在或平台不支持）。
    """
    if os.name == "nt":
        return None
    try:
        with open(f"/proc/{pid}/stat", "r") as f:
            stat = f.read().strip()
        # 格式: "pid (comm) state ... starttime ..."，starttime 是 ')' 后第 21 个字段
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
    """检查进程是否为僵尸态(Z)或已死亡(X)。

    kill -9 后进程会短暂进入僵尸态，/proc/{pid} 仍存在、os.kill(pid,0) 仍成功，
    但进程实际已终止。此时必须检查 /proc/{pid}/stat 的 state 字段才能识别。
    """
    if os.name == "nt":
        return False
    try:
        with open(f"/proc/{pid}/stat", "r") as f:
            stat = f.read().strip()
        parts = stat.rsplit(")", 1)
        if len(parts) != 2:
            return False
        fields = parts[1].split()
        if len(fields) == 0:
            return False
        return fields[0] in ("Z", "z", "X", "x")
    except (OSError, FileNotFoundError):
        return False


def _process_exists(pid: int, expected_start_ticks: Optional[int] = None) -> bool:
    """检查进程是否真的存活（跨平台）。

    多重校验防止误判：
    1. os.kill(pid, 0) 检查信号发送
    2. /proc/{pid}/stat 状态为 Z(僵尸)/X(死亡) → 视为已停止
    3. 若提供了停止前的 starttime，对比发现 PID 已被复用 → 视为已停止
    """
    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True,
            )
            return str(pid) in proc.stdout
        except Exception:
            return False
    else:
        try:
            os.kill(pid, 0)
            # ── 检查1: 僵尸/已死亡进程视为已停止 ──
            if _is_zombie_or_dead(pid):
                logging.info("[upgrade_task] PID %d 处于僵尸/死亡态，判定为已停止", pid)
                return False
            # ── 检查2: starttime 比对 ──
            # 读不到 starttime 说明 /proc/{pid}/stat 已不可读（进程正在消失），
            # 同样判定为已停止；读到但值不同说明 PID 被复用。
            if expected_start_ticks is not None:
                current_start = _get_process_start_ticks(pid)
                if current_start is None:
                    logging.info("[upgrade_task] PID %d 的 starttime 已不可读（进程正在退出），判定为已停止", pid)
                    return False
                if current_start != expected_start_ticks:
                    logging.warning(
                        "[upgrade_task] PID %d 启动时间已变化，该 PID 已被复用，原进程已停止",
                        pid,
                    )
                    return False
            return True
        except (OSError, ProcessLookupError):
            return False


def _execute_script(script_path: str, bin_dir: str, timeout: int,
                    env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """执行脚本，返回 {success, exit_code, stdout, stderr}

    env: 传给脚本的额外环境变量（INSTALL_PATH / AGENT_STATE_DIR 等）。
    """
    try:
        if env:
            merged_env = os.environ.copy()
            merged_env.update({str(k): str(v) for k, v in env.items()})
        else:
            merged_env = None
        if os.name == "nt":
            proc = subprocess.run(
                [script_path],
                cwd=bin_dir,
                env=merged_env,
                timeout=timeout,
                capture_output=True,
                text=True,
                shell=True,
            )
        else:
            proc = subprocess.run(
                ["bash", script_path],
                cwd=bin_dir,
                env=merged_env,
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
# 回滚
# =============================================================================

def _rollback(
    service_name: str,
    current_version: str,
    new_version: str,
    was_running: bool,
    timeout: int,
) -> List[str]:
    """回滚到数据库里的旧当前安装版本，不操作运行区软链接。"""
    rollback_steps: List[str] = []

    if not current_version:
        rollback_steps.append("无旧版本可回滚")
        return rollback_steps

    try:
        app_state_store.restore_installed(service_name, current_version)
        rollback_steps.append(f"数据库当前安装版本已恢复为: {current_version}")
        logging.info("[upgrade_task][rollback] %s", rollback_steps[-1])
    except Exception as e:
        msg = f"恢复数据库当前安装版本失败: {e}"
        logging.error("[upgrade_task][rollback] %s", msg)
        rollback_steps.append(msg)

    if was_running:
        start_result = start_task({
            "task_id": "rollback-start",
            "service_name": service_name,
            "version": current_version,
        }, retry=0, timeout=timeout)
        if _task_success(start_result):
            msg = "旧版本已重新启动"
            logging.info("[upgrade_task][rollback] %s", msg)
        else:
            msg = f"旧版本重启失败: {_task_message(start_result)}"
            logging.error("[upgrade_task][rollback] %s", msg)
        rollback_steps.append(msg)
    else:
        rollback_steps.append("旧版本升级前未运行，无需重启")

    return rollback_steps


# =============================================================================
# 主入口
# =============================================================================

def upgrade_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 300) -> Dict[str, Any]:
    """按数据库当前安装版本执行升级：校验目标包 → 停旧 → 装新 → 启新 → 失败回滚。

    旧版本唯一来源是 current_installed=1 的记录；停止脚本和受控 PID 来自该记录的回执。
    新版本必须已在节点缓存区下载。升级不下载、不碰运行区软链接。
    """
    task_id = str(parameters.get("task_id", "") or "").strip()
    service_name = str(parameters.get("service_name", "") or "").strip()
    new_version = str(parameters.get("version", "") or "").strip()
    sub_dir = str(parameters.get("sub_dir", "") or "").strip()

    missing: List[str] = []
    for key, val in [
        ("task_id", task_id),
        ("service_name", service_name),
        ("version", new_version),
    ]:
        if not val:
            missing.append(key)
    if missing:
        return _build_result(
            task_id, False, f"参数缺失: {', '.join(missing)}",
            error_type="ParameterMissing",
            error_message=f"缺失参数: {', '.join(missing)}",
        )

    if not _DOWNLOAD_BASE:
        return _build_result(
            task_id, False, "config.yaml 中未配置 server.download",
            error_type="ConfigMissing",
            error_message="server.download 未配置",
        )

    # ── 旧版本唯一来源：数据库 current_installed=1 ──
    current = app_state_store.get_current_installed(service_name)
    if not current:
        return _build_result(
            task_id, False, f"本地状态表中没有应用 {service_name} 的当前安装版本",
            data={"service_name": service_name, "new_version": new_version},
            error_type="CurrentInstalledNotFound",
            error_message="请先下载并安装一个版本，升级需要当前安装版本",
        )

    current_version = str(current.get("version") or "").strip()
    logging.info("[upgrade_task] 当前安装版本: %s, 新版本: %s",
                 current_version or "(无)", new_version)

    if current_version == new_version:
        return _build_result(
            task_id, True, f"版本 {new_version} 正在使用，无需升级",
            data={
                "status": "already_uptodate",
                "service_name": service_name,
                "version": current_version,
            },
        )

    # ── 先校验目标缓存包，避免停了旧服务才发现新版本没下载 ──
    cache_version_dir = find_cache_version_dir(service_name, new_version, sub_dir)
    if not cache_version_dir:
        available = list_cache_versions(service_name)
        return _build_result(
            task_id, False, f"版本 {new_version} 未下载到节点，请先执行「下载」任务",
            data={"service_name": service_name, "current_version": current_version,
                  "new_version": new_version, "available_versions": available},
            error_type="VersionNotDownloaded",
            error_message=f"缓存区中未找到版本 {new_version}，已下载的版本: {available or '无'}",
        )

    steps: List[Dict[str, Any]] = [{
        "step": "check_cache", "success": True,
        "message": f"使用缓存区已下载版本（跳过下载）: {cache_version_dir}",
    }]

    # ── 停旧版本：stop_task 只认 current_installed=1 的记录和它的安装回执 ──
    was_running = (
        app_state_store.normalize_status(current.get("runtime_status"))
        == app_state_store.STATUS_RUNNING
        or _has_live_controlled_pid(current)
    )
    if was_running:
        logging.info("[upgrade_task] 停止当前安装版本 %s", current_version)
        stop_result = stop_task({
            "task_id": f"{task_id}-stop",
            "service_name": service_name,
            "sub_dir": sub_dir,
        }, retry=0, timeout=min(timeout, 60))
        steps.append({
            "step": "stop_old",
            "success": _task_success(stop_result),
            "message": _task_message(stop_result),
            "data": stop_result.get("data", {}),
        })
        if not _task_success(stop_result):
            rollback_info = _rollback(service_name, current_version, new_version, True, timeout)
            return _build_result(
                task_id, False, f"停止旧版本失败，已回滚: {_task_message(stop_result)}",
                data={"service_name": service_name, "current_version": current_version,
                      "new_version": new_version, "steps": steps, "rollback": rollback_info},
                error_type="UpgradeStopFailed",
                error_message=_task_message(stop_result),
            )
    else:
        steps.append({
            "step": "stop_old", "success": True,
            "message": "旧版本未运行，跳过停止",
        })

    # ── 安装新版本：install_task 成功后会把新版本置为 current_installed=1 ──
    logging.info("[upgrade_task] 开始安装新版本 %s", new_version)
    software_id = str(parameters.get("softwareId") or parameters.get("software_id")
                      or app_state_store.find_software_id_by_version(service_name, new_version)
                      or service_name).strip()
    install_params: Dict[str, Any] = {
        "task_id": task_id,
        "service_name": service_name,
        "file_name": software_id,
        "version": new_version,
        "sub_dir": sub_dir,
    }
    for _key in ("install_scripts", "execute_script", "app_id", "softwareId",
                 "software_id", "application_id", "app_type"):
        if _key in parameters and parameters[_key] is not None:
            install_params[_key] = parameters[_key]
    install_result = install_task(install_params, retry=retry, timeout=timeout)
    steps.append({
        "step": "install",
        "success": _task_success(install_result),
        "message": _task_message(install_result),
        "data": install_result.get("data", {}),
    })

    if not _task_success(install_result):
        rollback_info = _rollback(service_name, current_version, new_version, was_running, timeout)
        return _build_result(
            task_id, False, f"安装新版本失败，已回滚: {_task_message(install_result)}",
            data={"service_name": service_name, "current_version": current_version,
                  "new_version": new_version, "steps": steps, "rollback": rollback_info},
            error_type="UpgradeInstallFailed",
            error_message=_task_message(install_result),
        )

    # ── 启动新版本：start_task 只启动 current_installed=1 的版本 ──
    logging.info("[upgrade_task] 启动新版本 %s", new_version)
    start_result = start_task({
        "task_id": task_id,
        "service_name": service_name,
        "version": new_version,
        "sub_dir": sub_dir,
    }, retry=retry, timeout=timeout)
    start_data = start_result.get("data", {})
    steps.append({
        "step": "start",
        "success": _task_success(start_result),
        "message": _task_message(start_result),
        "data": start_data,
    })

    if not _task_success(start_result):
        rollback_info = _rollback(service_name, current_version, new_version, was_running, timeout)
        return _build_result(
            task_id, False, f"启动新版本失败，已回滚: {_task_message(start_result)}",
            data={"service_name": service_name, "current_version": current_version,
                  "new_version": new_version, "steps": steps, "rollback": rollback_info},
            error_type="UpgradeStartFailed",
            error_message=_task_message(start_result),
        )

    return _build_result(task_id, True, "升级完成", data={
        "status": "upgraded",
        "service_name": service_name,
        "old_version": current_version,
        "new_version": new_version,
        "pid": start_data.get("pid", ""),
        "work_dir": install_result.get("data", {}).get("work_dir", ""),
        "steps": steps,
    })


# ── 自测入口 ──

if __name__ == "__main__":
    import json

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    if os.name == "nt":
        test_start_script = (
            "@echo off\n"
            "chcp 65001 >nul\n"
            "setlocal enabledelayedexpansion\n"
            'set "RUNTIME_DIR=%~dp0..\\runtime"\n'
            'if not exist "!RUNTIME_DIR!" mkdir "!RUNTIME_DIR!"\n'
            'powershell -Command "$p=Start-Process -FilePath \'cmd\' -ArgumentList \'/c ping -n 6 127.0.0.1 > nul\' -WindowStyle Hidden -PassThru; $p.Id | Out-File -FilePath \'!RUNTIME_DIR!\\pid\' -Encoding ascii -NoNewline"\n'
            "exit /b 0\n"
        )
    else:
        test_start_script = (
            "#!/bin/bash\n"
            "set -e\n"
            'BIN_DIR="$(cd "$(dirname "$0")" && pwd)"\n'
            'RUNTIME_DIR="$BIN_DIR/../runtime"\n'
            'mkdir -p "$RUNTIME_DIR"\n'
            "sleep 5 &\n"
            'echo $! > "$RUNTIME_DIR/pid"\n'
            "exit 0\n"
        )

    if os.name == "nt":
        test_stop_script = (
            "@echo off\n"
            "chcp 65001 >nul\n"
            "setlocal enabledelayedexpansion\n"
            'set "RUNTIME_DIR=%~dp0..\\runtime"\n'
            'set "PID_FILE=!RUNTIME_DIR!\\pid"\n'
            'if exist "!PID_FILE!" (\n'
            '    set /p PID=<"!PID_FILE!"\n'
            '    taskkill /PID !PID! /F >nul 2>&1\n'
            '    del "!PID_FILE!" 2>nul\n'
            ")\n"
            "exit /b 0\n"
        )
    else:
        test_stop_script = (
            "#!/bin/bash\n"
            "set -e\n"
            'BIN_DIR="$(cd "$(dirname "$0")" && pwd)"\n'
            'RUNTIME_DIR="$BIN_DIR/../runtime"\n'
            'PID_FILE="$RUNTIME_DIR/pid"\n'
            'if [ -f "$PID_FILE" ]; then\n'
            '    PID=$(cat "$PID_FILE")\n'
            '    kill "$PID" 2>/dev/null || true\n'
            '    rm -f "$PID_FILE"\n'
            "fi\n"
            "exit 0\n"
        )

    result = upgrade_task({
        "task_id": "test-upgrade-001",
        "service_name": "hellogitworld-master",
        "version": "2.0.0",
        "script": test_start_script,
        "stop_script": test_stop_script,
        "download_url": "https://github.com/githubtraining/hellogitworld/archive/refs/heads/master.zip",
        "file_suffix": ".zip",
        "displayName": "Hello Git World v2",
        "description": "升级测试",
        "serviceName": "radar-service",
        "groupName": "DEFAULT_GROUP",
        "clusterName": "DEFAULT",
        "weight": 1.0,
        "healthy": True,
        "enabled": True,
        "ephemeral": True,
        "metadata": {"version": "2.0", "protocol": "http"},
    })

    print("\n" + "=" * 60)
    print("  升级任务结果")
    print("=" * 60)
    print(f"  task_id : {result.get('task_id', '')}")
    print(f"  成功    : {result['success']}")
    print(f"  消息    : {result['message']}")
    data = result.get("data", {})
    if data:
        for key in ("service_name", "old_version", "new_version", "status", "pid"):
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
