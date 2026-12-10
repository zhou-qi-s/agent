"""
安装任务模块

职责：执行已下载版本目录中的 bin/install.sh。

版本目录（server.download）：
    {download}/{file_name}/{version}/{app,bin,config}

不再使用 server.apps 运行区，不建立软链接，也不写 state/config.yaml。
安装状态只写入 Agent 本地 SQLite 的 agent_app_state.install_status。
"""

import logging
import os
import traceback
from typing import Any, Dict, Optional

import yaml

from core import app_state_store
from core.executor.shell import Shell
from core.task_utils.install_script import InstallScriptError, prepare_script_execution
from utils.config_loader import load_config
from utils.app_path import (
    find_cache_version_dir,
    list_cache_versions,
)

# ── 全局配置 ──
_CONFIG = load_config()
_DOWNLOAD_BASE = _CONFIG.get("server", {}).get("download", "")

# ── 结果构建 ──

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
        # 顶层状态码（平台约定）: 8=INSTALLED 已安装 / 9=INSTALL_FAILED 安装失败
        "status": 8 if success else 9,
        "task_id": task_id,
        "task_type": "install",
        "message": message,
        "data": data or {},
        "error": (
            {}
            if success
            else {
                "error_type": error_type or "InstallTaskError",
                "error_message": error_message or message,
                "traceback": tb,
            }
        ),
    }


# ── 安装脚本定位 ──

def _find_install_script(version_dir: str) -> Optional[str]:
    """在 {version_dir}/bin/ 下查找 install.sh 脚本"""
    bin_dir = os.path.join(version_dir, "bin")
    if not os.path.isdir(bin_dir):
        return None
    script_path = os.path.join(bin_dir, "install.sh")
    if os.path.isfile(script_path):
        return script_path
    return None


def _read_install_receipt(version_dir: str) -> Dict[str, str]:
    """读取脚本写入 version_dir/state/manifest.yaml 的安装回执。

    脚本可以把应用安装到任意目录，Agent 不再建立运行区；实际路径由脚本回执提供。
    没有回执时按包内默认结构返回空串，由调用方回落到版本目录。
    """
    manifest = os.path.join(version_dir, "state", "manifest.yaml")
    if not os.path.isfile(manifest):
        manifest = os.path.join(version_dir, "config", "manifest.yaml")
    if not os.path.isfile(manifest):
        return {}
    try:
        with open(manifest, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception as e:
        logging.warning("[安装任务] 读取安装回执失败: %s -> %s", manifest, e)
        return {}
    if not isinstance(data, dict):
        return {}
    result = {}
    for key in ("install_path", "start_script", "stop_script", "uninstall_script", "pid_file"):
        result[key] = str(data.get(key) or "").strip()
    return result


# ── 主入口 ──

def install_task(parameters: Dict[str, Any], retry: int = 0, timeout: int = 300) -> Dict[str, Any]:
    """
    安装任务 — 把缓存区的指定版本部署到运行区，并执行 bin/install.sh。

    必传参数:
        - task_id:   任务ID
        - file_name: 应用名称（与下载时的 file_name 一致）
        - version:   要安装的版本号（后端下发）
    可选参数:
        - retry:     重试次数（暂未使用，保留兼容）
        - timeout:   脚本执行超时秒数
    ★信任脚本模式：安装位置由脚本自己决定（写死在脚本里），平台不下发、
      不要求回执；应用是否在跑由 app.yaml name 的进程巡检刷新。
    """
    task_id = str(parameters.get("task_id", "") or "").strip()
    file_name = str(parameters.get("file_name", "") or "").strip()
    version = str(parameters.get("version", "") or "").strip()
    service_name = str(parameters.get("service_name", "") or "").strip() or file_name
    software_id = str(parameters.get("softwareId") or parameters.get("software_id")
                       or parameters.get("file_name") or "").strip()
    sub_dir = str(parameters.get("sub_dir", "") or "").strip()

    # ── 参数校验 ──
    if not task_id:
        return _build_result(
            task_id,
            False,
            "参数缺失: task_id",
            error_type="ParameterMissing",
            error_message="task_id 参数缺失",
        )
    if not file_name:
        return _build_result(
            task_id,
            False,
            "参数缺失: file_name",
            error_type="ParameterMissing",
            error_message="file_name 参数缺失",
        )
    if not version:
        return _build_result(
            task_id,
            False,
            "参数缺失: version",
            error_type="ParameterMissing",
            error_message="version 参数缺失，安装需明确指定要部署的版本",
        )
    if not _DOWNLOAD_BASE:
        return _build_result(
            task_id,
            False,
            "config.yaml 中未配置 server.download 基础路径",
            error_type="ConfigMissing",
            error_message="server.download 未配置，无法定位组件目录",
        )

    base_path = _DOWNLOAD_BASE

    # ── 第一步：在下载（缓存）目录下查找该应用「指定版本」的目录 ──
    # 目标路径：{server.download}/{file_name}/{version}/
    # 查找逻辑抽到 utils/app_path.py，其他任务模块（start/stop/upgrade 等）可复用。
    version_dir = find_cache_version_dir(service_name, version, sub_dir)
    if not version_dir:
        expected = os.path.join(base_path, sub_dir, service_name, software_id)
        component_dir = os.path.join(base_path, sub_dir, service_name)
        logging.error(f"[安装任务] 版本目录不存在: {expected}")
        # 区分「应用目录都没有」与「应用在但版本缺失」，便于排查
        if not os.path.isdir(component_dir):
            return _build_result(
                task_id,
                False,
                f"组件目录不存在: {component_dir}",
                data={"base_path": base_path, "file_name": file_name,
                      "component_dir": component_dir},
                error_type="ComponentDirNotFound",
                error_message=f"下载目录下未找到应用 {file_name}，请先执行下载任务",
            )
        available = list_cache_versions(service_name, sub_dir)
        return _build_result(
            task_id,
            False,
            f"版本目录不存在: {expected}",
            data={"base_path": base_path, "file_name": file_name,
                  "version": version, "version_dir": expected,
                  "available_versions": available},
            error_type="VersionDirNotFound",
            error_message=(f"缓存区中未找到版本 {version}，"
                           f"已下载的版本: {available or '无'}"),
        )
    component_dir = os.path.dirname(version_dir)
    logging.info(f"[安装任务] 缓存版本目录: {version_dir}")

    # ★运行区概念已移除：不建软链接、不写 state/config.yaml、不检查 runtime。
    # 安装就是直接在已下载版本目录执行 bin/install.sh（或页面指定/编辑的脚本）。
    app_dir = version_dir

    try:
        # 页面编辑内容仅在本次任务生效；缓存包原脚本保持不变。
        workspace = prepare_script_execution(
            app_dir,
            parameters.get("install_scripts"),
            parameters.get("execute_script"),
        )
        script_path = workspace.script_path
    except InstallScriptError as e:
        return _build_result(
            task_id,
            False,
            f"安装脚本参数不合法: {e}",
            data={"component_dir": component_dir, "version": version},
            error_type="InvalidInstallScript",
            error_message=str(e),
        )

    if script_path is None:
        workspace.cleanup()
        bin_dir = os.path.join(app_dir, "bin")
        execute_script = str(parameters.get("execute_script") or "install.sh").strip()
        return _build_result(
            task_id,
            False,
            f"未找到安装脚本: {bin_dir}/{execute_script}",
            data={"component_dir": component_dir, "version": version,
                  "bin_dir": bin_dir, "execute_script": execute_script},
            error_type="InstallScriptNotFound",
            error_message=f"未在 {bin_dir} 中找到 {execute_script}",
        )

    logging.info(f"[安装任务] 定位到安装脚本: {script_path}")

    # ── 组装脚本环境变量 ──
    # AGENT_STATE_DIR：Agent 的状态目录，脚本如有 pid/日志记账需求可用（可忽略）。
    # ★2026-11-05（第八轮 D6）：INSTALL_PATH 必须下发 —— 与 start.sh/stop.sh 保持一致，
    #   也与《应用包上传说明》4.2 的要求一致（脚本用 $INSTALL_PATH 定位安装位置）。
    #   默认值 = 运行区组件目录 {server.apps}/{应用名}（脚本可用它、也可自己改到别处）。
    #   ★不下发时按文档写的脚本会把文件落到根目录（/runtime、/t8proc），属高危问题。
    script_env = {
        "APP_NAME": service_name,
        "VERSION": version,
        "INSTALL_PATH": app_dir,
        "AGENT_STATE_DIR": os.path.join(app_dir, "state"),
    }

    # ── 执行安装脚本 ──
    # leave_on_timeout=True：脚本超时未退出不杀（可能在前台常驻），转后台观察，
    # task 层会在脚本真正退出后补报终态。
    script_timeout = timeout if timeout > 0 else 300
    try:
        result = Shell.run_script(
            script_path=script_path,
            timeout=script_timeout,
            env=script_env,
            leave_on_timeout=True,
            task_id=task_id,
        )
    except Exception as e:
        workspace.cleanup()
        logging.error(f"[安装任务] 安装脚本执行异常: {e}")
        return _build_result(
            task_id,
            False,
            f"安装脚本执行异常: {e}",
            data={
                "status": "install_error",
                "file_name": file_name,
                "version": version,
                "script_path": script_path,
            },
            error_type=type(e).__name__,
            error_message=str(e),
            tb=traceback.format_exc(),
        )
    workspace.cleanup()

    if result.success:
        logging.info(f"[安装任务] 安装脚本执行成功: {script_path}")
        receipt = _read_install_receipt(app_dir)
        install_path = receipt.get("install_path") or app_dir
        start_script = receipt.get("start_script") or os.path.join(install_path, "bin", "start.sh")
        stop_script = receipt.get("stop_script") or os.path.join(install_path, "bin", "stop.sh")
        uninstall_script = receipt.get("uninstall_script") or os.path.join(install_path, "bin", "uninstall.sh")
        pid_file = receipt.get("pid_file") or os.path.join(install_path, "config", "pid")
        try:
            app_state_store.mark_installed(
                service_name=service_name,
                version=version,
                software_id=software_id,
                application_id=parameters.get("application_id"),
                file_name=file_name,
                app_type=parameters.get("app_type"),
                install_path=install_path,
                start_script=start_script,
                stop_script=stop_script,
                uninstall_script=uninstall_script,
                pid_file=pid_file,
            )
        except Exception as e:
            logging.warning("[安装任务] 写入 Agent 应用状态表失败: %s", e)
        return _build_result(
            task_id,
            True,
            "安装成功",
            data={
                "status": "installed",
                "file_name": file_name,
                "version": version,
                "script_path": script_path,
                "work_dir": install_path,
                "install_path": install_path,
                "start_script": start_script,
                "stop_script": stop_script,
                "exit_code": result.code,
                "stdout": result.stdout,
            },
        )
    elif getattr(result, "still_running", False):
        # 挂起：Shell 层已登记，task 层会置「执行中」并安排观察补报。
        logging.warning(f"[安装任务] 安装脚本转为后台观察: {script_path}")
        return _build_result(
            task_id,
            False,
            "安装脚本仍在执行中（已转后台观察，不会被终止）",
            data={
                "status": "install_running",
                "file_name": file_name,
                "version": version,
                "script_path": script_path,
                "stdout": result.stdout,
            },
            error_type="ScriptStillRunning",
            error_message=result.stderr,
        )
    else:
        logging.error(f"[安装任务] 安装脚本执行失败: exit_code={result.code}, stderr={result.stderr}")
        return _build_result(
            task_id,
            False,
            f"安装脚本执行失败 (exit_code={result.code})",
            data={
                "status": "install_failed",
                "file_name": file_name,
                "version": version,
                "script_path": script_path,
                "exit_code": result.code,
                "stdout": result.stdout,
                "stderr": result.stderr,
            },
            error_type="InstallScriptError",
            error_message=result.stderr or f"安装脚本返回非零退出码: {result.code}",
        )


# ── 自测入口 ──

if __name__ == "__main__":
    import json

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    test_file_name = "hellogitworld-master"
    test_version = "3.9.2"

    result = install_task(
        {
            "task_id": "test-install-001",
            "file_name": test_file_name,
            "version": test_version,
        },
        retry=0,
        timeout=300,
    )

    print("\n" + "=" * 60)
    print("  安装任务结果")
    print("=" * 60)
    print(f"  task_id : {result.get('task_id', '')}")
    print(f"  成功    : {result['success']}")
    print(f"  状态    : {result.get('status', 'N/A')}")
    print(f"  消息    : {result['message']}")
    data = result.get("data", {})
    if data:
        print(f"  安装状态: {data.get('status', 'N/A')}")
        print(f"  文件名  : {data.get('file_name', 'N/A')}")
        print(f"  版本    : {data.get('version', 'N/A')}")
        print(f"  脚本    : {data.get('script_path', 'N/A')}")
        print(f"  退出码  : {data.get('exit_code', 'N/A')}")
        stdout = data.get("stdout", "")
        if stdout:
            print(f"  输出    :")
            for line in stdout.split("\n")[:10]:
                print(f"    {line}")
    if not result["success"]:
        err = result.get("error", {})
        print(f"  错误类型: {err.get('error_type', '')}")
        print(f"  错误信息: {err.get('error_message', '')}")
    print("=" * 60)
