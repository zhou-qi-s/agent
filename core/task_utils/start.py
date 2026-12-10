"""
启动服务任务模块

基于下载/安装的目录结构，定位组件目录，从 bin/ 读取启动脚本并执行。
"""

import logging
import os
import re
import subprocess
import traceback
from typing import Any, Dict, List, Optional

from core import app_state_store
from core.task_utils.install_script import (
    InstallScriptError,
    prepare_script_execution,
    write_process_names,
)
from utils.config_loader import load_config
from utils.app_path import (
    find_cache_version_dir,
    is_process_alive,
    list_cache_versions,
    read_pid,
    wait_process_alive,
    get_process_names,
    normalize_pid_list,
)

# ── 全局配置 ──
_CONFIG = load_config()
_DOWNLOAD_BASE = _CONFIG.get("server", {}).get("download", "")
_APPS_BASE = _CONFIG.get("server", {}).get("apps", "")

# 启动后等待确认进程存活的秒数（避免"秒退"被误判为启动成功）
START_CONFIRM_WAIT = 60


# =============================================================================
# 结果构建
# =============================================================================

def read_pid_file(pid_file: str) -> str:
    """读取版本目录内的 pid 文件。"""
    try:
        if not pid_file or not os.path.isfile(pid_file):
            return ""
        with open(pid_file, "r", encoding="utf-8") as f:
            return f.read()
    except OSError as e:
        logging.warning("[start_task] 读取 pid 文件失败: %s -> %s", pid_file, e)
        return ""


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
        "task_type": "start",
        "status": 3 if success else 4,
        "message": message,
        "data": data or {},
        "error": (
            {}
            if success
            else {
                "error_type": error_type or "StartTaskError",
                "error_message": error_message or message,
                "traceback": tb,
            }
        ),
    }


def _resolve_paths(service_name: str, version: str, sub_dir: str = "") -> tuple:
    """
    根据 service_name + version 解析启动所需的路径。

    运行区概念已去掉：启动脚本直接从缓存版本目录的 bin/ 执行。

    返回:
        (error, component_dir, version, bin_dir)
    """
    if not _DOWNLOAD_BASE:
        return (
            _build_result(
                "", False, "config.yaml 中未配置 server.download",
                error_type="ConfigMissing",
                error_message="server.download 未配置",
            ),
            "", "", "",
        )

    # ── 1. 校验缓存区版本目录存在 ──
    cache_version_dir = find_cache_version_dir(service_name, version, sub_dir)
    if not cache_version_dir:
        available = list_cache_versions(service_name, sub_dir)
        expected = os.path.join(_DOWNLOAD_BASE, service_name, version)
        return (
            _build_result(
                "", False, f"缓存区中不存在版本 {version}: {expected}",
                data={"service_name": service_name, "version": version,
                      "expected": expected, "available_versions": available},
                error_type="VersionDirNotFound",
                error_message=(f"缓存区中未找到版本 {version}，"
                               f"已下载的版本: {available or '无'}"),
            ),
            "", "", "",
        )

    # 运行区概念已去掉：脚本就在缓存版本目录内
    component_dir = cache_version_dir
    bin_dir = os.path.join(component_dir, "bin")
    if not os.path.isdir(bin_dir):
        return (
            _build_result(
                "", False, f"版本目录中不存在 bin 目录: {bin_dir}",
                data={"service_name": service_name, "version": version, "bin_dir": bin_dir},
                error_type="BinDirNotFound",
                error_message=f"bin 目录不存在: {bin_dir}",
            ),
            "", "", "",
        )

    return None, component_dir, version, bin_dir


def _validate_linux_script(script: str) -> List[str]:
    """校验 Linux 脚本是否符合三项规则，返回违规原因列表（空=通过）"""
    violations: List[str] = []

    # 规则1: 后台启动 — 存在 &（行尾）、nohup、setsid、disown、daemon 等
    has_background = (
        bool(re.search(r'&\s*(?:#.*)?$', script, re.MULTILINE))
        or bool(re.search(r'\b(?:nohup|setsid|disown|daemon)\b', script))
    )
    if not has_background:
        violations.append(
            "规则1（后台启动）: 未发现后台启动命令，请在启动命令末尾加 &，或使用 nohup/setsid 等方式"
        )

    # 规则2: 写入主进程 PID — 必须有 $! 并且把 PID 写入 pid 文件
    # 改造后 pid 统一落在运行区 state/ 下（{apps}/{服务}/state/pid），
    # 为兼容历史包仍接受 runtime/pid。
    has_pid_capture = bool(re.search(r'\$!', script))
    has_pid_file = bool(re.search(r'(?:state|runtime).*[/\\]pid', script, re.IGNORECASE))
    if not has_pid_capture or not has_pid_file:
        violations.append(
            "规则2（写入PID）: 必须用 $! 获取主进程 PID 并写入 state/pid，"
            '示例: echo $! > "$STATE_DIR/pid"'
        )

    # 规则3: 返回退出码 — 必须有 exit 语句
    if not re.search(r'\bexit\b', script):
        violations.append("规则3（退出码）: 脚本末尾必须有 exit 语句，如 exit 0")

    return violations


def _validate_windows_script(script: str) -> List[str]:
    """校验 Windows 批处理脚本是否符合三项规则，返回违规原因列表（空=通过）"""
    violations: List[str] = []

    # 规则1: 后台启动 — start /b、start ""、wmic process call create、Start-Process 等
    has_background = bool(re.search(
        r'\bstart\s+/b\b'
        r'|\bstart\s+""'
        r'|\bstart\s+"[^"]*"\b'
        r'|\bStart-Process\b',
        script, re.IGNORECASE,
    ))
    if not has_background:
        violations.append(
            '规则1（后台启动）: 未发现后台启动命令，请使用 start /b、start ""、'
            '或 PowerShell Start-Process -WindowStyle Hidden'
        )

    # 规则2: 写入主进程 PID — 必须有 state/runtime 与 \pid 的组合字样
    #  匹配: state\pid、state/pid、runtime\pid、!STATE_DIR!\pid 等
    #  （改造后 pid 统一落在 state/ 下，为兼容历史包仍接受 runtime/pid）
    if not re.search(r'(?:state|runtime).*[\\/]pid', script, re.IGNORECASE):
        violations.append(
            r'规则2（写入PID）: 必须将主进程 PID 写入 state\pid，'
            r'示例: echo !PID! > "!STATE_DIR!\pid"'
        )

    # 规则3: 返回退出码 — 必须有 exit /b 或 exit
    if not re.search(r'\bexit\b', script):
        violations.append("规则3（退出码）: 脚本末尾必须有 exit /b 0 或 exit 0")

    return violations


def _validate_script(script: str) -> List[str]:
    """校验脚本是否符合三项规则，返回违规原因列表（空列表=通过）"""
    if os.name == "nt":
        return _validate_windows_script(script)
    else:
        return _validate_linux_script(script)


def _read_script(bin_dir: str, script_path: str = "") -> tuple:
    """
    从 bin/ 目录读取启动脚本，返回 (script_content, script_path)。
    传 script_path 时读取页面覆盖后的脚本；文件不存在时返回 ("", "")。
    """
    ext = ".bat" if os.name == "nt" else ".sh"
    script_path = script_path or os.path.join(bin_dir, f"start{ext}")

    if not os.path.isfile(script_path):
        return "", ""

    # 兼容多种编码：UTF-8 失败回退 GB18030（Windows 编辑器保存的中文注释常为 GBK/GB2312），
    # 避免误报 "未找到启动脚本"（实际是文件读不出）。
    content = None
    for enc in ("utf-8", "gb18030"):
        try:
            with open(script_path, "r", encoding=enc) as f:
                content = f.read()
            break
        except (UnicodeDecodeError, OSError):
            continue
    if content is None:
        try:
            with open(script_path, "rb") as f:
                content = f.read().decode("utf-8", errors="replace")
        except Exception as e:
            logging.error("[start_task] 读取启动脚本失败: %s, %s", script_path, e)
            return "", ""
    return content, script_path


def _execute_script(script_path: str, bin_dir: str, timeout: int,
                    env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """执行启动脚本，返回执行结果。

    env: 传给脚本的额外环境变量（INSTALL_PATH / AGENT_STATE_DIR 等，
         与当前进程环境合并后下发）。

    返回字段: success, exit_code, stdout, stderr
    """
    try:
        if env:
            merged_env = os.environ.copy()
            merged_env.update({str(k): str(v) for k, v in env.items()})
        else:
            merged_env = None
        if os.name == "nt":
            proc = subprocess.Popen(
                [script_path],
                cwd=bin_dir,
                env=merged_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                shell=True,
            )
        else:
            proc = subprocess.Popen(
                ["bash", script_path],
                cwd=bin_dir,
                env=merged_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # ★信任脚本模式：超时【不杀】。前台常驻的启动脚本（脚本不退出 = 应用在跑）
            # 是合法形态；杀掉脚本等于杀掉应用。标记 still_running 交由进程巡检判活。
            logging.warning(
                "[start_task] 启动脚本 %ss 未退出（前台常驻？），保留进程不杀: %s",
                timeout, script_path,
            )
            return {
                "success": True,
                "still_running": True,
                "exit_code": None,
                "stdout": "",
                "stderr": f"启动脚本超过 {timeout}s 未退出（前台常驻？已保留进程，由进程巡检判活）",
            }

        return {
            "success": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": stdout.strip() if stdout else "",
            "stderr": stderr.strip() if stderr else "",
        }
    except Exception as e:
        return {
            "success": False,
            "exit_code": -1,
            "stdout": "",
            "stderr": f"脚本执行异常: {e}",
        }


# =============================================================================
# 进程端口查询
# =============================================================================
# 注：原 _update_application_yml() 已移除。
#     它将监听端口写入组件的 application.yml（组件描述文件），
#     但该文件既无人生成、也无人消费：
#       · Agent 侧 Nacos 注册已改读 runtime/config.yaml（见 nacos_register.py 变更 v3）
#       · 后端平台从未读取该文件（IP/端口一律取自数据库实体 NodeEntity/ApplicationEntity）
#       · /api/component/register 接口后端亦未实现
#     故连同其专用的 _get_listening_ports() 一并删除，避免无用的文件 I/O。


def _get_listening_ports(pid: int):
    """
    获取指定进程的 TCP 监听端口列表（返回数据给调用方使用，不再落盘）。
    """
    try:
        import psutil
        proc = psutil.Process(pid)
        ports = set()
        for conn in proc.net_connections(kind='tcp'):
            if conn.status == 'LISTEN' and conn.laddr:
                ports.add(conn.laddr.port)
        return sorted(ports)
    except Exception:
        return []


# =============================================================================
# 主入口
# =============================================================================

def _guess_sole_installed_app():
    """兼容旧调用：仅当数据库里只有一个当前安装版本时用它兜底。"""
    try:
        rows = app_state_store.list_current_status()
        installed = [r for r in rows if int(r.get("current_installed") or 0) == 1]
        if len(installed) != 1:
            return None
        row = installed[0]
        name = str(row.get("service_name") or "").strip()
        version = str(row.get("version") or "").strip()
        return (name, version) if name and version else None
    except Exception:
        return None


def start_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 300) -> Dict[str, Any]:
    """
    启动服务任务 — 从运行区的 bin/ 目录读取启动脚本并执行。

    参数:
        - task_id:      任务ID（必填）
        - service_name: 服务名称（必填），同时也是组件目录名
        - version:      版本号（必填，后端下发）

    脚本强制规则（执行前校验，不通过则拒绝）:
        1. 后台启动应用（不阻塞终端）
        2. 主进程 PID 写入 state/pid（兼容历史包的 runtime/pid）
        3. 脚本返回退出码

    流程:
        1. 校验缓存区存在该版本目录 {download}/{service_name}/{version}/
        2. 在运行区定位组件目录 {apps}/{service_name}/（install 建立的软链接结构）
        3. 从 {apps}/{service_name}/bin/start.sh 读取启动脚本（经 current 软链接）
        4. 校验脚本是否符合三项规则
        5. 执行启动脚本
        6. 读取 state/pid 中的主进程 PID，等待 60 秒确认存活后写入运行状态
    """
    task_id = str(parameters.get("task_id", "") or "").strip()
    service_name = str(parameters.get("service_name", "") or "").strip()
    version = str(parameters.get("version", "") or "").strip()
    sub_dir = str(parameters.get("sub_dir", "") or "").strip()

    # 平台未携带应用信息时，按数据库唯一当前安装版本兜底（不看运行区目录）。
    if not service_name or not version:
        guessed = _guess_sole_installed_app()
        if guessed:
            service_name = service_name or guessed[0]
            version = version or guessed[1]
            logging.warning(
                "[start_task] 任务未携带 service_name/version，按数据库唯一当前安装版本兜底: %s %s",
                service_name, version)

    # ── 参数校验 ──
    if not task_id:
        return _build_result("", False, "参数缺失: task_id",
                             error_type="ParameterMissing", error_message="task_id 缺失")
    if not service_name:
        return _build_result(task_id, False, "参数缺失: service_name",
                             error_type="ParameterMissing", error_message="service_name 缺失")
    if not version:
        return _build_result(task_id, False, "参数缺失: version",
                             error_type="ParameterMissing",
                             error_message="version 参数缺失，启动需明确指定版本")

    # ── 路径解析：普通应用只按数据库当前安装记录 + 缓存版本目录 ──
    current = app_state_store.get_current_installed(service_name)
    if not current:
        return _build_result(
            task_id, False, f"本地状态表中没有应用 {service_name} 的当前安装记录",
            data={"service_name": service_name, "version": version},
            error_type="CurrentInstalledNotFound",
            error_message="请先执行下载并安装",
        )
    current_version = str(current.get("version") or "").strip()
    if version and current_version and version != current_version:
        return _build_result(
            task_id, False,
            f"版本 {version} 不是当前安装版本 {current_version}，请先安装该版本",
            data={"service_name": service_name, "version": version,
                  "current_version": current_version},
            error_type="NotCurrentInstalled",
            error_message="只能启动数据库中 current_installed=1 的版本",
        )
    version = current_version
    error, component_dir, version, bin_dir = _resolve_paths(service_name, version, sub_dir)
    if error:
        error["task_id"] = task_id
        error["data"] = {
            **(error.get("data") or {}),
            "service_name": service_name,
        }
        return error

    # 安装回执中的实际路径优先；没有回执时回落缓存版本目录。
    install_path = str(current.get("install_path") or "").strip() or component_dir
    if os.path.isfile(str(current.get("start_script") or "")):
        override_path = str(current.get("start_script"))
    else:
        override_path = ""
    pid_file = str(current.get("pid_file") or "").strip() or os.path.join(component_dir, "config", "pid")

    logging.info("[start_task] 组件目录: %s, 版本: %s, bin目录: %s", component_dir, version, bin_dir)

    # ── 页面编辑后的进程名先写回版本目录 config/app.yaml ──
    # 巡检是按 app.yaml 的 processes 全机匹配进程的，所以必须在启动前落地；
    # 没下发进程名时保持原配置不动（老调用方不受影响）。
    if parameters.get("process_names") and not override_path:
        try:
            names = write_process_names(component_dir, parameters.get("process_names"))
            logging.info("[start_task] 进程名已写回 app.yaml: %s", names)
        except InstallScriptError as e:
            return _build_result(
                task_id, False, f"进程名称参数不合法: {e}",
                data={"service_name": service_name, "version": version},
                error_type="InvalidProcessName", error_message=str(e),
            )

    # ── 幂等：pid 文件里的进程还活着就直接返回成功，避免重复启动导致端口占用 ──
    alive_pids = [pid for pid in normalize_pid_list(read_pid_file(pid_file)) if is_process_alive(pid)]
    if alive_pids:
        logging.info("[start_task] 应用已在运行，跳过重复启动: pids=%s", alive_pids)
        try:
            app_state_store.mark_running(service_name, version)
        except Exception as e:
            logging.warning("[start_task] 写入 Agent 应用状态表失败: %s", e)
        return _build_result(
            task_id, True, "应用已在运行",
            data={
                "status": "started",
                "already_running": True,
                "service_name": service_name,
                "version": version,
                "component_dir": component_dir,
                "pids": alive_pids,
                "processes": get_process_names(alive_pids),
                "runtime": True,
            },
        )

    # ── 页面编辑后的脚本放入单次执行工作区，不修改缓存包原脚本 ──
    # 数据库回执里有实际 start.sh 时优先用它；页面显式编辑脚本才覆盖本次执行。
    receipt_start_script = override_path
    try:
        workspace = prepare_script_execution(
            install_path,
            parameters.get("install_scripts"),
            parameters.get("execute_script") or "start.sh",
        )
        if parameters.get("install_scripts") or parameters.get("execute_script"):
            override_path = workspace.script_path or receipt_start_script
        else:
            override_path = receipt_start_script
    except InstallScriptError as e:
        return _build_result(
            task_id, False, f"启动脚本参数不合法: {e}",
            data={"service_name": service_name, "version": version},
            error_type="InvalidStartScript", error_message=str(e),
        )

    # ── 从安装回执或 bin/ 读取启动脚本 ──
    script_content, script_path = _read_script(bin_dir, override_path or "")
    if not script_content:
        workspace.cleanup()
        return _build_result(
            task_id, False,
            f"启动脚本不存在: {override_path or os.path.join(bin_dir, 'start.' + ('bat' if os.name == 'nt' else 'sh'))}",
            data={"service_name": service_name, "version": version, "bin_dir": bin_dir,
                  "install_path": install_path},
            error_type="ScriptNotFound",
            error_message=f"未找到启动脚本: {bin_dir}/start.*",
        )

    logging.info("[start_task] 启动脚本已读取: %s", script_path)

    # ── 脚本规则校验（降级为警告）──
    # ★信任脚本模式：不再强制"后台启动/写PID/exit"三规则——脚本怎么写是用户自由
    #（前台常驻、systemd 托管等都是合法形态），校验结果只记日志与回报数据。
    violations = _validate_script(script_content)
    if violations:
        logging.warning(
            "[start_task] 启动脚本未符合推荐规则（不阻断）: %s", "; ".join(violations)
        )

    # ── pid 路径 ──
    state_dir = os.path.dirname(pid_file) or os.path.join(component_dir, "config")
    try:
        os.makedirs(state_dir, exist_ok=True)
    except Exception as e:
        workspace.cleanup()
        return _build_result(
            task_id, False, f"创建 pid 状态目录失败: {e}",
            data={"service_name": service_name, "version": version,
                  "state_dir": state_dir},
            error_type="StateDirCreateError",
            error_message=str(e),
        )

    # ── 执行启动脚本 ──
    script_env = {
        "APP_NAME": service_name,
        "VERSION": version,
        "INSTALL_PATH": install_path,
        "AGENT_STATE_DIR": state_dir,
    }
    base_data = {
        "service_name": service_name,
        "version": version,
        "component_dir": component_dir,
        "bin_dir": os.path.dirname(script_path) or bin_dir,
        "script_path": script_path,
        "state_dir": state_dir,
        "pid_file": pid_file,
        "install_path": install_path,
    }
    exec_timeout = min(timeout, 60)  # 脚本自身应在数秒内返回
    try:
        exec_result = _execute_script(script_path, base_data["bin_dir"], exec_timeout, env=script_env)
    finally:
        workspace.cleanup()
    logging.info(
        "[start_task] 脚本执行完成, exit_code=%s, stdout=%s, stderr=%s",
        exec_result["exit_code"], exec_result.get("stdout", ""), exec_result.get("stderr", ""),
    )

    if not exec_result["success"]:
        return _build_result(
            task_id, False, f"启动脚本执行失败 (exit_code={exec_result['exit_code']})",
            data={
                **base_data,
                "exit_code": exec_result["exit_code"],
                "stdout": exec_result.get("stdout", ""),
                "stderr": exec_result.get("stderr", ""),
            },
            error_type="ScriptExecutionError",
            error_message=exec_result.get("stderr", "") or f"脚本退出码: {exec_result['exit_code']}",
        )

    # ── 读取脚本写入的 PID ──
    # 脚本没写 pid 时仍按信任脚本模式放行（前台常驻/systemd 托管等场景）；
    # 写了 pid 就必须确认进程在 START_CONFIRM_WAIT 秒内仍存活，避免"启动成功但秒退"。
    pid_value = read_pid_file(pid_file)
    pids = normalize_pid_list(pid_value)
    if pids:
        logging.info("[start_task] 脚本写入了 PID: %s，等待确认进程存活", pids)
        if not wait_process_alive(service_name, pids, START_CONFIRM_WAIT):
            processes = get_process_names(pids)
            return _build_result(
                task_id, False,
                f"启动脚本已执行，但进程 {pids} 未保持存活",
                data={
                    **base_data,
                    "status": "start_failed",
                    "pids": pids,
                    "processes": processes,
                    "exit_code": exec_result["exit_code"],
                    "stdout": exec_result.get("stdout", ""),
                    "stderr": exec_result.get("stderr", ""),
                    "hint": "请查看应用日志（APP_DIR/logs）确认启动失败原因",
                },
                error_type="ProcessNotAlive",
                error_message="启动脚本返回成功，但进程在确认等待期间退出（可能是数据库连接失败或应用启动异常）",
            )
    else:
        logging.info("[start_task] 脚本未写 pid 文件（信任脚本模式，不做进程存活强制）")

    # 运行状态只保存在 Agent 本地 SQLite。
    processes = get_process_names(pids) if pids else []
    logging.info("[start_task] 运行状态已更新: pids=%s processes=%s", pids, processes)

    # ── 探测监听端口（仅用于上报展示，不再写文件）──
    listen_ports = _get_listening_ports(pids[0]) if pids else []
    if listen_ports:
        logging.info("[start_task] 监听端口: %s", listen_ports)

    try:
        app_state_store.mark_running(service_name, version)
    except Exception as e:
        logging.warning("[start_task] 写入 Agent 应用状态表失败: %s", e)

    return _build_result(task_id, True, "启动成功", data={
        **base_data,
        "status": "started",
        "pids": pids,
        "processes": processes,
        "listen_ports": listen_ports,
        "runtime": True,
        "exit_code": exec_result["exit_code"],
        "stdout": exec_result.get("stdout", ""),
    })


# ── 自测入口 ──

if __name__ == "__main__":

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    if os.name == "nt":
        test_script = (
            "@echo off\n"
            "chcp 65001 >nul\n"
            "setlocal enabledelayedexpansion\n"
            'set "RUNTIME_DIR=%~dp0..\\runtime"\n'
            'if not exist "!RUNTIME_DIR!" mkdir "!RUNTIME_DIR!"\n'
            "powershell -Command \"$p=Start-Process -FilePath 'cmd' -ArgumentList '/c ping -n 6 127.0.0.1 > nul' -WindowStyle Hidden -PassThru; $p.Id | Out-File -FilePath '!RUNTIME_DIR!\\pid' -Encoding ascii -NoNewline\"\n"
            "exit /b 0\n"
        )
    else:
        test_script = (
            "#!/bin/bash\n"
            "set -e\n"
            'BIN_DIR="$(cd "$(dirname "$0")" && pwd)"\n'
            'RUNTIME_DIR="$BIN_DIR/../runtime"\n'
            'mkdir -p "$RUNTIME_DIR"\n'
            "sleep 5 &\n"
            'echo $! > "$RUNTIME_DIR/pid"\n'
            "exit 0\n"
        )

    # 模拟已下载 + 已安装状态：
    #   缓存区写入 {download}/{service}/{version}/bin/start.sh
    #   运行区建立 {apps}/{service}/bin -> current/bin 软链接
    test_service = "hellogitworld-master"
    test_version = "1.0.0"
    ext = ".bat" if os.name == "nt" else ".sh"

    if _DOWNLOAD_BASE:
        cache_bin = os.path.join(_DOWNLOAD_BASE, test_service, test_version, "bin")
        os.makedirs(cache_bin, exist_ok=True)
        script_file = os.path.join(cache_bin, f"start{ext}")
        if not os.path.isfile(script_file):
            with open(script_file, "w", encoding="utf-8", newline="\n") as f:
                f.write(test_script)
            if os.name != "nt":
                os.chmod(script_file, 0o755)

    if _APPS_BASE:
        apps_component = os.path.join(_APPS_BASE, test_service)
        os.makedirs(apps_component, exist_ok=True)
        current_link = os.path.join(apps_component, "current")
        if not os.path.islink(current_link):
            try:
                os.symlink(os.path.join(_DOWNLOAD_BASE, test_service, test_version), current_link)
            except OSError:
                pass
        bin_link = os.path.join(apps_component, "bin")
        if not os.path.islink(bin_link):
            try:
                os.symlink(os.path.join("current", "bin"), bin_link)
            except OSError:
                pass

    result = start_task(
        {
            "task_id": "test-start-001",
            "service_name": test_service,
            "version": test_version,
        },
    )

    print("\n" + "=" * 60)
    print("  启动任务结果")
    print("=" * 60)
    print(f"  task_id : {result.get('task_id', '')}")
    print(f"  成功    : {result['success']}")
    print(f"  消息    : {result['message']}")
    data = result.get("data", {})
    if data:
        for key in ("service_name", "version", "status", "pid", "exit_code", "bin_dir", "script_path", "pid_file"):
            print(f"  {key}: {data.get(key, 'N/A')}")
    if not result["success"]:
        err = result.get("error", {})
        print(f"  错误类型: {err.get('error_type', '')}")
        print(f"  错误信息: {err.get('error_message', '')}")
    print("=" * 60)
