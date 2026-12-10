"""
卸载服务任务模块

普通应用不使用运行区：
    · 当前版本来自 SQLite current_installed=1 记录
    · 卸载脚本优先取安装回执里的绝对路径
    · 运行检查取回执中的 pid_file
    · 卸载成功后清掉该版本的 current_installed 标记，缓存包保留
"""

import logging
import os
import shutil
import subprocess
from typing import Any, Dict, Optional

from core import app_state_store
from core.task_utils.install_script import InstallScriptError, prepare_script_execution
from utils.app_path import (
    find_cache_version_dir,
    normalize_pid_list,
)
from utils.config_loader import load_config

# ── 全局配置 ──
_CONFIG = load_config()
_APPS_BASE = _CONFIG.get("server", {}).get("apps", "")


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
        # 顶层状态码（平台约定）: 10=UNINSTALLED 已卸载 / 11=UNINSTALL_FAILED 卸载失败
        "status": 10 if success else 11,
        "task_id": task_id,
        "task_type": "uninstall",
        "message": message,
        "data": data or {},
        "error": (
            {}
            if success
            else {
                "error_type": error_type or "UninstallTaskError",
                "error_message": error_message or message,
                "traceback": tb,
            }
        ),
    }


def _resolve_paths(service_name: str, sub_dir: str = "") -> tuple:
    """按 SQLite current_installed=1 记录解析卸载路径。

    返回:
        (error, current, component_dir, version, bin_dir)
    """
    current = app_state_store.get_current_installed(service_name)
    if not current:
        return (
            _build_result(
                "", False, "本地状态表中没有当前安装记录",
                error_type="CurrentInstalledNotFound",
                error_message="没有 current_installed=1 的版本，无需卸载",
            ),
            None, "", "", "",
        )

    file_name = str(current.get("file_name") or current.get("app_name") or service_name).strip()
    version = str(current.get("version") or "").strip()
    if not version:
        return (
            _build_result(
                "", False, "当前安装记录的版本号为空",
                error_type="VersionMissing",
                error_message="无法定位卸载脚本",
            ),
            current, "", "", "",
        )

    component_dir = find_cache_version_dir(file_name, version, sub_dir)
    if not component_dir:
        return (
            _build_result(
                "", False, f"缓存版本目录不存在: {file_name}/{version}",
                error_type="VersionDirNotFound",
                error_message="缓存区中找不到当前版本的卸载脚本目录",
            ),
            current, "", version, "",
        )

    bin_dir = os.path.join(component_dir, "bin")
    if not os.path.isdir(bin_dir):
        return (
            _build_result(
                "", False, f"bin 目录不存在: {bin_dir}",
                error_type="FileNotFoundError",
                error_message=f"bin 目录不存在: {bin_dir}",
            ),
            current, component_dir, version, bin_dir,
        )

    return None, current, component_dir, version, bin_dir


def _execute_script(script_path: str, bin_dir: str, timeout: int,
                    env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """执行脚本，返回执行结果。

    env: 传给脚本的额外环境变量（INSTALL_PATH / AGENT_STATE_DIR 等）。

    返回字段: success, exit_code, stdout, stderr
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
        return {
            "success": False,
            "exit_code": -1,
            "stdout": "",
            "stderr": f"脚本执行超时 ({timeout}s)",
        }
    except Exception as e:
        return {
            "success": False,
            "exit_code": -1,
            "stdout": "",
            "stderr": f"脚本执行异常: {e}",
        }


# =============================================================================
# 主入口
# =============================================================================

def uninstall_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 300) -> Dict[str, Any]:
    """
    卸载服务任务（执行运行区的 bin/uninstall.sh 脚本）。

    参数:
        - task_id:      任务ID（必填）
        - service_name: 服务名称（必填），同时也是组件目录名

    流程:
        1. 在运行区 {server.apps}/{service_name}/ 定位组件，从 state 读版本号
        2. 检查服务是否仍在运行（state.runtime 为真且存在存活 pid）
           - 在运行 → 返回失败，提示先停止服务
           - 已停止 → 执行 bin/uninstall.sh 卸载脚本
        3. 卸载成功 → 清空运行状态（pids=[] / processes=[] / runtime=false）
    """
    task_id = str(parameters.get("task_id", "") or "").strip()
    service_name = str(parameters.get("service_name", "") or "").strip()
    requested_version = str(parameters.get("version", "") or "").strip()
    sub_dir = str(parameters.get("sub_dir", "") or "").strip()

    # ── 参数校验 ──
    if not task_id:
        return _build_result("", False, "参数缺失: task_id",
                             error_type="ParameterMissing", error_message="task_id 缺失")
    if not service_name:
        return _build_result(task_id, False, "参数缺失: service_name",
                             error_type="ParameterMissing", error_message="service_name 缺失")

    # ── 路径解析 ──
    error, current, component_dir, version, bin_dir = _resolve_paths(service_name, sub_dir)
    if error:
        error["task_id"] = task_id
        error["data"] = {
            **(error.get("data") or {}),
            "service_name": service_name,
        }
        return error
    if requested_version and requested_version != version:
        return _build_result(
            task_id, False,
            f"版本 {requested_version} 不是当前安装版本 {version}，请先安装该版本",
            data={"service_name": service_name, "version": requested_version,
                  "current_version": version},
            error_type="NotCurrentInstalled",
            error_message="只能卸载数据库中 current_installed=1 的版本",
        )

    install_path = str(current.get("install_path") or "").strip() or component_dir
    pid_file = str(current.get("pid_file") or "").strip() or os.path.join(component_dir, "config", "pid")
    uninstall_script_receipt = str(current.get("uninstall_script") or "").strip()

    logging.info("[uninstall_task] 组件目录: %s, 版本: %s, bin目录: %s", component_dir, version, bin_dir)

    # ── 页面编辑内容放入单次执行工作区，不修改缓存包原脚本 ──
    try:
        workspace = prepare_script_execution(
            component_dir,
            parameters.get("install_scripts"),
            parameters.get("execute_script") or "uninstall.sh",
        )
        script_path = workspace.script_path
    except InstallScriptError as e:
        return _build_result(
            task_id, False, f"卸载脚本参数不合法: {e}",
            data={"service_name": service_name, "version": version},
            error_type="InvalidUninstallScript", error_message=str(e),
        )

    base_data = {
        "service_name": service_name,
        "version": version,
        "component_dir": component_dir,
        "bin_dir": bin_dir,
    }

    # ── 检查服务是否仍在运行 ──
    # 受控 PID 只来自安装回执里的 pid_file，不使用全机进程名匹配结果。
    try:
        with open(pid_file, "r", encoding="utf-8") as f:
            pid_list = normalize_pid_list(f.read())
    except Exception:
        pid_list = []
    alive_pids = [pid for pid in pid_list if os.path.exists(f"/proc/{pid}")] if os.name != "nt" else pid_list
    if alive_pids:
        pid_value = ",".join(str(p) for p in alive_pids)
        logging.error("[uninstall_task] 服务仍在运行，拒绝卸载: pids=%s", alive_pids)
        workspace.cleanup()
        return _build_result(
            task_id, False, f"服务仍在运行 (PID: {pid_value})，请先执行停止任务",
            data={
                **base_data,
                "status": "uninstall_blocked",
                "pids": alive_pids,
                "pid": pid_value,
                "runtime": True,
            },
            error_type="ServiceRunning",
            error_message=f"进程 {pid_value} 仍在运行，请先执行停止任务",
        )

    # ── 定位 uninstall.sh 脚本 ──
    if script_path is None:
        workspace.cleanup()
        ext = ".bat" if os.name == "nt" else ".sh"
        script_path = uninstall_script_receipt or os.path.join(bin_dir, f"uninstall{ext}")
    if not os.path.isfile(script_path):
        workspace.cleanup()
        return _build_result(
            task_id, False, f"卸载脚本不存在: {script_path}",
            data=base_data,
            error_type="FileNotFoundError",
            error_message=f"卸载脚本不存在: {script_path}",
        )

    # ── 执行卸载脚本 ──
    script_dir = os.path.dirname(script_path) or bin_dir
    script_env = {
        "APP_NAME": service_name,
        "VERSION": version,
        "INSTALL_PATH": install_path,
        "AGENT_STATE_DIR": os.path.dirname(pid_file) or os.path.join(install_path, "config"),
    }
    exec_timeout = min(timeout, 60)
    try:
        exec_result = _execute_script(script_path, script_dir, exec_timeout, env=script_env)
    finally:
        workspace.cleanup()
    logging.info(
        "[uninstall_task] 脚本执行完成, exit_code=%s, stdout=%s, stderr=%s",
        exec_result["exit_code"], exec_result.get("stdout", ""), exec_result.get("stderr", ""),
    )

    if not exec_result["success"]:
        return _build_result(
            task_id, False, f"卸载脚本执行失败 (exit_code={exec_result['exit_code']})",
            data={
                **base_data,
                "exit_code": exec_result["exit_code"],
                "stdout": exec_result.get("stdout", ""),
                "stderr": exec_result.get("stderr", ""),
            },
            error_type="ScriptExecutionError",
            error_message=exec_result.get("stderr", "") or f"脚本退出码: {exec_result['exit_code']}",
        )

    # ── 清理运行状态 ──
    cleared = []
    if pid_file and os.path.isfile(pid_file):
        try:
            os.remove(pid_file)
            cleared.append("pid 文件")
        except Exception as e:
            logging.warning("[uninstall_task] 删除 pid 文件失败: %s", e)

    try:
        app_state_store.mark_uninstalled(service_name, version)
    except Exception as e:
        logging.warning("[uninstall_task] 写入 Agent 应用状态表失败: %s", e)

    return _build_result(task_id, True, "卸载完成", data={
        **base_data,
        "status": "uninstalled",
        "cleared": cleared,
        "exit_code": exec_result["exit_code"],
    })


# ── 自测入口 ──

if __name__ == "__main__":

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    result = uninstall_task(
        {
            "task_id": "test-uninstall-001",
            "service_name": "hellogitworld-master",
        },
    )

    print("\n" + "=" * 60)
    print("  卸载任务结果")
    print("=" * 60)
    print(f"  task_id : {result.get('task_id', '')}")
    print(f"  成功    : {result['success']}")
    print(f"  消息    : {result['message']}")
    data = result.get("data", {})
    if data:
        for key in ("service_name", "version", "status", "exit_code", "bin_dir", "script_path"):
            print(f"  {key}: {data.get(key, 'N/A')}")
    if not result["success"]:
        err = result.get("error", {})
        print(f"  错误类型: {err.get('error_type', '')}")
        print(f"  错误信息: {err.get('error_message', '')}")
    print("=" * 60)
