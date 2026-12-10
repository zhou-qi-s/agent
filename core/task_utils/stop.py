"""
停止服务任务模块

普通应用不再使用运行区：
    · 当前版本Agent 本地 SQLite 的 current_installed=1 记录确定
    · 停止脚本优先使用安装回执里的绝对路径，回落缓存版本目录 bin/stop.sh
    · pid 来源优先使用安装回执里的 pid_file
    · 停止成功后只清数据库运行标记，保留当前安装标记
"""

import logging
import os
import subprocess
import time
from typing import Any, Dict, Optional

from core import app_state_store
from core.task_utils.install_script import InstallScriptError, prepare_script_execution
from utils.app_path import normalize_pid_list

# 停止后校验进程退出的重试次数（每次间隔 1 秒）
# JVM 等进程收到 SIGTERM 后需要数秒优雅退出，不能执行完立即判定
STOP_CONFIRM_RETRY = 10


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
        "task_id": task_id,
        "task_type": "stop",
        # 5=已停止 / 14=停止失败（原为 6，6 在平台枚举里是“升级中”）
        "status": 5 if success else 14,
        "message": message,
        "data": data or {},
        "error": (
            {}
            if success
            else {
                "error_type": error_type or "StopTaskError",
                "error_message": error_message or message,
                "traceback": tb,
            }
        ),
    }


def _resolve_paths(service_name: str, sub_dir: str = "") -> tuple:
    """
    从 Agent 本地状态表解析当前运行/已安装版本，再定位缓存版本目录。

    返回:
        (error, component_dir, version, bin_dir)
    """
    from utils.app_path import find_cache_version_dir

    current = app_state_store.get_current_installed(service_name)
    if not current:
        return (
            _build_result(
                "", False, f"本地状态表中没有应用 {service_name} 的已安装/运行记录",
                error_type="StateNotFound",
                error_message="请先执行下载并安装",
            ),
            "", "", "",
        )

    file_name = str(current.get("file_name") or current.get("app_name") or service_name).strip()
    version = str(current.get("version") or "").strip()
    if not version:
        return (
            _build_result(
                "", False, "本地状态表中当前版本为空",
                error_type="VersionMissing",
                error_message="本地状态表中没有版本号，无法定位停止脚本",
            ),
            "", "", "",
        )

    component_dir = find_cache_version_dir(file_name, version, sub_dir)
    if not component_dir:
        return (
            _build_result(
                "", False, f"缓存版本目录不存在: {file_name}/{version}",
                error_type="VersionDirNotFound",
                error_message="缓存区中找不到当前版本的脚本目录",
            ),
            "", "", "",
        )

    bin_dir = os.path.join(component_dir, "bin")
    return None, component_dir, version, bin_dir


def _get_process_start_ticks(pid: int) -> Optional[int]:
    """
    读取 /proc/{pid}/stat 中进程的 starttime 字段（自系统启动以来的时钟滴答数）。

    用于后续校验时对比启动时间，防止 kill -9 后 PID 被回收导致误判"进程仍存活"。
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
        # 先按 ')' 分割，右边是 state 及之后的字段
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
    
    kill -9 后进程会短暂进入僵尸态，/proc/{pid} 仍存在、os.kill(pid,0) 仍成功，
    但进程实际已终止。此时仅靠 starttime 对比无法识别，必须检查进程状态。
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

    多重校验防止误判：
    1. os.kill(pid, 0) 检查信号发送
    2. 检查 /proc/{pid}/stat 状态字段，Z(僵尸)或X(已死亡)视为已停止
    3. 对比 starttime，不一致说明 PID 已被回收复用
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
            # ── 检查1: 僵尸/已死亡进程视为已停止 ──
            if _is_zombie_or_dead(pid):
                logging.info(
                    "[stop_task] PID %d 处于僵尸/死亡态，判定为已停止", pid
                )
                return False
            # ── 检查2: starttime 比对 ──
            # 若提供了期望值，则读不到 starttime 说明 /proc/{pid}/stat 已不可读
            # （进程正在消失），同样判定为已停止；读到但值不同说明 PID 被复用。
            if expected_start_ticks is not None:
                current_start = _get_process_start_ticks(pid)
                if current_start is None:
                    logging.info(
                        "[stop_task] PID %d 的 starttime 已不可读（进程正在退出），"
                        "判定为已停止", pid,
                    )
                    return False
                if current_start != expected_start_ticks:
                    logging.warning(
                        "[stop_task] PID %d 启动时间已变化 (之前=%s, 现在=%s)，"
                        "该 PID 已被其他进程复用，原进程已停止",
                        pid, expected_start_ticks, current_start,
                    )
                    return False
            return True
        except (OSError, ProcessLookupError):
            return False


def _execute_script(script_path: str, bin_dir: str, timeout: int,
                    env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """执行停止脚本，返回执行结果。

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


def stop_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 300) -> Dict[str, Any]:
    """
    停止服务任务（执行运行区的 bin/stop.sh 脚本）。

    参数:
        - task_id:      任务ID（必填）
        - service_name: 服务名称（必填），同时也是组件目录名

    流程:
        1. 从 SQLite 的 current_installed=1 记录确定当前版本
        2. 从安装回执或版本目录 config/pid 读取目标进程
        3. 优先执行安装回执里的 stop.sh，回落版本目录 bin/stop.sh
        4. 校验 PID 已退出后清数据库运行标记，并删除回执中的 pid 文件
    """
    task_id = str(parameters.get("task_id", "") or "").strip()
    service_name = str(parameters.get("service_name", "") or "").strip()
    sub_dir = str(parameters.get("sub_dir", "") or "").strip()

    # ── 参数校验 ──
    if not task_id:
        return _build_result("", False, "参数缺失: task_id",
                             error_type="ParameterMissing", error_message="task_id 缺失")
    if not service_name:
        return _build_result(task_id, False, "参数缺失: service_name",
                             error_type="ParameterMissing", error_message="service_name 缺失")

    # ── 路径解析 ──
    error, component_dir, version, bin_dir = _resolve_paths(service_name, sub_dir)
    if error:
        error["task_id"] = task_id
        error["data"] = {
            **(error.get("data") or {}),
            "service_name": service_name,
        }
        return error

    logging.info("[stop_task] 组件目录: %s, 版本: %s, bin目录: %s", component_dir, version, bin_dir)

    # ── 页面编辑内容放入单次执行工作区，不修改缓存包原脚本 ──
    try:
        workspace = prepare_script_execution(
            component_dir,
            parameters.get("install_scripts"),
            parameters.get("execute_script") or "stop.sh",
        )
        script_path = workspace.script_path
    except InstallScriptError as e:
        return _build_result(
            task_id, False, f"停止脚本参数不合法: {e}",
            data={"service_name": service_name, "version": version},
            error_type="InvalidStopScript", error_message=str(e),
        )

    # ── 读取 PID（执行前）──
    # pid 来源优先取安装回执里的绝对路径，回落版本目录 config/pid。
    current = app_state_store.get_current_installed(service_name) or {}
    pid_file = str(current.get("pid_file") or "").strip() or os.path.join(component_dir, "config", "pid")
    stop_script_receipt = str(current.get("stop_script") or "").strip()
    try:
        with open(pid_file, "r", encoding="utf-8") as f:
            pid_list = normalize_pid_list(f.read())
    except Exception:
        pid_list = []
    pid_before = ""
    pid_start_ticks = None

    if pid_list:
        pid_before = ",".join(str(p) for p in pid_list)
        pid_start_ticks = _get_process_start_ticks(pid_list[0])
        logging.info("[stop_task] 读取到 pids=%s（来自 state 状态文件）", pid_list)
        if pid_start_ticks is not None:
            logging.info("[stop_task] 目标进程启动时间戳: %s", pid_start_ticks)
    else:
        logging.info("[stop_task] 状态文件中无 pid，可能服务未启动")

    # ── 定位 stop.sh 脚本 ──
    if script_path is None:
        workspace.cleanup()
        ext = ".bat" if os.name == "nt" else ".sh"
        script_path = stop_script_receipt or os.path.join(bin_dir, f"stop{ext}")
    if not os.path.isfile(script_path):
        workspace.cleanup()
        return _build_result(
            task_id, False, f"停止脚本不存在: {script_path}",
            data={"service_name": service_name, "version": version, "bin_dir": bin_dir},
            error_type="FileNotFoundError",
            error_message=f"停止脚本不存在: {script_path}",
        )

    base_data = {
        "service_name": service_name,
        "version": version,
        "component_dir": component_dir,
        "bin_dir": bin_dir,
        "script_path": script_path,
        "pid_file": pid_file,
        "pid_before": pid_before,
    }

    # ── 执行停止脚本 ──
    # 环境变量告知脚本实际安装位置（INSTALL_PATH）与状态目录（AGENT_STATE_DIR）
    install_path = str(current.get("install_path") or "").strip() or component_dir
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
        "[stop_task] 脚本执行完成, exit_code=%s, stdout=%s, stderr=%s",
        exec_result["exit_code"], exec_result.get("stdout", ""), exec_result.get("stderr", ""),
    )

    if not exec_result["success"]:
        return _build_result(
            task_id, False, f"停止脚本执行失败 (exit_code={exec_result['exit_code']})",
            data={
                **base_data,
                "exit_code": exec_result["exit_code"],
                "stdout": exec_result.get("stdout", ""),
                "stderr": exec_result.get("stderr", ""),
            },
            error_type="ScriptExecutionError",
            error_message=exec_result.get("stderr", "") or f"脚本退出码: {exec_result['exit_code']}",
        )

    # ── 校验进程是否已销毁（多 PID 逐一检查，带等待重试）──
    # 停止脚本多为 pkill/kill，被停止的进程（如 JVM）可能需要数秒优雅退出，
    # 因此需轮询等待，不能执行完立即判定。
    if pid_list:
        still_alive = []
        for pid_int in pid_list:
            exp_start = pid_start_ticks if pid_int == pid_list[0] else None
            alive = True
            for attempt in range(STOP_CONFIRM_RETRY):
                try:
                    if not _process_exists(pid_int, exp_start):
                        alive = False
                        break
                except Exception:
                    alive = False
                    break
                time.sleep(1)
            if alive:
                still_alive.append(str(pid_int))
        if still_alive:
            return _build_result(
                task_id, False, f"进程 {', '.join(still_alive)} 仍然存活，停止失败",
                data={
                    **base_data,
                    "status": "stop_failed",
                    "pid": pid_before,
                    "process_still_alive": True,
                    "exit_code": exec_result["exit_code"],
                },
                error_type="ProcessStillAlive",
                error_message=f"PID {', '.join(still_alive)} 进程仍然存活",
                )
        logging.info("[stop_task] 所有进程 %s 已销毁", pid_before)
    else:
        logging.info("[stop_task] 未找到 PID 文件，可能服务未启动，跳过进程校验")

    # 运行区状态文件不再更新；运行状态只保存在 Agent 本地 SQLite。

    # ── 删除 pid 文件（state/pid）──
    if pid_file and os.path.isfile(pid_file):
        try:
            os.remove(pid_file)
            logging.info("[stop_task] pid 文件已删除: %s", pid_file)
        except Exception as e:
            logging.warning("[stop_task] 删除 pid 文件失败: %s", e)

    try:
        app_state_store.mark_stopped(service_name)
    except Exception as e:
        logging.warning("[stop_task] 写入 Agent 应用状态表失败: %s", e)

    return _build_result(task_id, True, "进程已停止", data={
        **base_data,
        "status": "stopped",
        "pids": pid_list,
        "pid": pid_before,
        "process_alive": False,
        "runtime": False,
        "exit_code": exec_result["exit_code"],
        "pid_file_deleted": not (pid_file and os.path.isfile(pid_file)),
    })


# ── 自测入口 ──

if __name__ == "__main__":

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    result = stop_task(
        {
            "task_id": "test-stop-001",
            "service_name": "hellogitworld-master",
        },
    )

    print("\n" + "=" * 60)
    print("  停止任务结果")
    print("=" * 60)
    print(f"  task_id : {result.get('task_id', '')}")
    print(f"  成功    : {result['success']}")
    print(f"  消息    : {result['message']}")
    data = result.get("data", {})
    if data:
        for key in ("service_name", "version", "status", "pid", "process_alive", "pid_file_deleted", "exit_code", "bin_dir", "script_path"):
            print(f"  {key}: {data.get(key, 'N/A')}")
    if not result["success"]:
        err = result.get("error", {})
        print(f"  错误类型: {err.get('error_type', '')}")
        print(f"  错误信息: {err.get('error_message', '')}")
    print("=" * 60)
