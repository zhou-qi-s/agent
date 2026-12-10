"""
进程查询相关的 API 路由

运行区已取消。版本号来自 SQLite/下载区元数据，
进程按 app.yaml 声明的进程名全机匹配。
"""
import logging
import os
import socket
import time
from datetime import datetime
from typing import Any, Dict

import psutil
import yaml
from fastapi import APIRouter, HTTPException, Query

from core.process.process_info import _process_exists
from utils.app_path import (
    SUB_DIR_XKT,
    resolve_sub_dir,
)
from utils.config_loader import load_config
from utils.util import get_ip

router = APIRouter()

_CONFIG = load_config()
_DOWNLOAD_BASE = _CONFIG.get("server", {}).get("download", "")

# 平台下发的 type → 应用类别层：1=普通/虚拟机（无分层）、3=显控台
_SUB_DIR_BY_TYPE = {3: SUB_DIR_XKT}

# CPU 使用率不能按「每次请求新建 Process 后第一次 cpu_percent()」取：
# psutil 第一次非阻塞采样固定返回 0.0，页面每 5 秒刷新时看到的永远是 0。
# 这里按 PID 保存上一次 cpu_times，跨请求计算间隔内真实使用率。
_CPU_BASELINE: Dict[int, Dict[str, float]] = {}
_IO_SAMPLE_SECONDS = 0.5


def _cpu_percent(pid: int, proc: psutil.Process) -> float:
    try:
        times = proc.cpu_times()
        now = time.time()
        current = float(times.user) + float(times.system)
        baseline = _CPU_BASELINE.get(pid)
        _CPU_BASELINE[pid] = {"value": current, "time": now}
        if not baseline:
            return 0.0
        delta = current - baseline["value"]
        elapsed = now - baseline["time"]
        if delta < 0 or elapsed <= 0:
            return 0.0
        return round(delta / elapsed * 100.0, 2)
    except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError):
        _CPU_BASELINE.pop(pid, None)
        return 0.0


def _safe(func, default=None):
    """psutil 安全调用，捕获进程相关异常"""
    try:
        return func()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return default


def _build_process_item(proc: psutil.Process,
                        io1_map: dict = None,
                        io2_map: dict = None) -> Dict[str, Any]:
    """
    构建单个进程的信息字典（含端口、命令行、状态等丰富信息）。

    io1_map / io2_map: 批量 IO 采样结果 {pid: io_counters}，
        避免每个进程单独 sleep(0.1)，大幅减少耗时。
    """
    pid = proc.pid

    with proc.oneshot():
        name = _safe(proc.name, "")
        cpu_percent = _cpu_percent(pid, proc)
        memory_info = _safe(proc.memory_info)
        memory_percent = _safe(proc.memory_percent, 0.0)
        num_threads = _safe(proc.num_threads, 0)
        create_time = _safe(proc.create_time)
        status = _safe(proc.status, "") or ""
        username = _safe(proc.username, "") or ""
        cmdline = _safe(proc.cmdline, []) or []
        cwd = _safe(proc.cwd, "") or ""

    item: Dict[str, Any] = {
        "pid": pid,
        "process_name": name,
        "cpu_percent": cpu_percent,
        "memory_rss_bytes": getattr(memory_info, "rss", 0) if memory_info else 0,
        "memory_vms_bytes": getattr(memory_info, "vms", 0) if memory_info else 0,
        "memory_percent": memory_percent,
        "num_threads": num_threads,
        "create_time": datetime.fromtimestamp(create_time).isoformat() if create_time else None,
        "status": status,
        "username": username,
        "cmdline": cmdline,
        "cwd": cwd,
        "ports": [],
        "io_read_bytes_per_sec": 0.0,
        "io_write_bytes_per_sec": 0.0,
        "uptime_seconds": 0,
    }

    # 运行时长
    ct = _safe(proc.create_time)
    if ct:
        item["uptime_seconds"] = int(time.time() - ct)

    # 监听端口
    ports: list = []
    for conn in _safe(lambda: proc.connections(kind="inet"), []) or []:
        if getattr(conn, "status", "") == "LISTEN":
            ports.append({
                "ip": getattr(conn.laddr, "ip", "") or "",
                "port": getattr(conn.laddr, "port", 0) or 0,
                "type": "tcp" if getattr(conn, "type", 0) == socket.SOCK_STREAM else "udp",
            })
    item["ports"] = ports

    # IO 瞬时速率：从批量采样结果中计算，避免单独 sleep
    if io1_map and io2_map and pid in io1_map and pid in io2_map:
        try:
            io1 = io1_map[pid]
            io2 = io2_map[pid]
            item["io_read_bytes_per_sec"] = (
                getattr(io2, "read_bytes", 0) - getattr(io1, "read_bytes", 0)
            ) / _IO_SAMPLE_SECONDS
            item["io_write_bytes_per_sec"] = (
                getattr(io2, "write_bytes", 0) - getattr(io1, "write_bytes", 0)
            ) / _IO_SAMPLE_SECONDS
        except Exception:
            pass

    return item


def _collect_all_pids(pids: list) -> list:
    """展开所有根 PID 及其子进程 PID，去重后返回"""
    alive_pids = set()
    for pid in list(_CPU_BASELINE.keys()):
        if not _process_exists(pid):
            alive_pids.add(pid)
    for pid in alive_pids:
        _CPU_BASELINE.pop(pid, None)

    all_pids = []
    seen = set()
    for pid in pids:
        if pid not in seen and _process_exists(pid):
            seen.add(pid)
            all_pids.append(pid)
            try:
                proc = psutil.Process(pid)
                for child in proc.children(recursive=True):
                    if child.pid not in seen:
                        seen.add(child.pid)
                        all_pids.append(child.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    return all_pids


def _batch_io_sample(all_pids: list):
    """
    批量 IO 采样：一次 sleep(0.1) 获取所有进程的 IO 速率。
    返回 (io1_map, io2_map)，均为 {pid: io_counters}。
    """
    io1_map = {}
    for pid in all_pids:
        try:
            proc = psutil.Process(pid)
            io1_map[pid] = proc.io_counters()
        except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError):
            pass

    time.sleep(_IO_SAMPLE_SECONDS)

    io2_map = {}
    for pid in all_pids:
        if pid in io1_map:
            try:
                proc = psutil.Process(pid)
                io2_map[pid] = proc.io_counters()
            except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError):
                pass

    return io1_map, io2_map


def _get_process_tree(pid: int, io1_map: dict = None, io2_map: dict = None) -> Dict[str, Any]:
    """获取父进程和所有子进程信息，返回 { "parent": {...}, "children": [...] }"""
    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return {"parent": None, "children": []}
    except psutil.AccessDenied:
        return {"parent": None, "children": []}

    # 父进程信息
    parent_info = _build_process_item(proc, io1_map, io2_map)

    # 子进程信息
    children_list = []
    try:
        for child in proc.children(recursive=True):
            try:
                children_list.append(_build_process_item(child, io1_map, io2_map))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass

    return {"parent": parent_info, "children": children_list}


@router.get("/query")
async def query_process_by_service(
        service_name: str = Query(..., description="服务名称"),
        type: int = Query(1, description="服务类型: 1=普通服务, 3=显控台(路径加displayConsole)"),
):
    """
    根据服务名称查询进程信息。

    流程:
        1. 在运行区定位服务目录 {apps}/{service_name}
        2. 读取 state/config.yaml 获取版本号与 pids 数组
        3. 检查各 PID 是否存活
        4. 获取进程名、CPU、内存、IO、端口等信息，自动去重

    type 参数:
        type=1（默认）: 普通服务（虚拟机），路径 {apps}/{service_name}
        type=3: 显控台服务，路径 {apps}/displayConsole/{service_name}
        type=4: 插件服务，路径   {apps}/plugin/{service_name}

    返回:
        进程名、PID、是否存活、CPU、内存、IO、端口等信息
    """
    if not _DOWNLOAD_BASE:
        raise HTTPException(status_code=500, detail="config.yaml 中未配置 server.download")

    # 先按平台下发的 type 判定类别层；type 与目录不符（或未下发）时自动探测，
    # 避免显控台/插件服务被误判成"运行区服务目录不存在"
    # 类型显式指定的类别优先；普通应用不再依赖运行区目录存在。
    sub_dir = _SUB_DIR_BY_TYPE.get(type) or ""
    if not sub_dir:
        sub_dir = resolve_sub_dir(service_name)

    # ── 虚拟机应用（type=1）/ 显控台（type=3）：按包内 app.yaml 的 processes 全机匹配 ──
    # ★2026-11-05：现场只有缓存区，应用可能装在任意目录，甚至没有 state/pid。
    #   判据只看「app.yaml 声明的 name 与节点进程名一致」，与安装位置、pid 文件无关。
    #   ★显控台与虚拟机统一口径，不再依赖启动脚本写的 pid。
    #   name 与真实进程名对不上属于应用包的问题（包脚本必须在启动时用同名进程）。
    if sub_dir in ("", "displayConsole"):
        from core.process.process_info import (
            _resolve_version,
            _read_proc_names,
            _match_processes_by_name,
        )
        version = _resolve_version(service_name, sub_dir)
        proc_names = _read_proc_names(service_name, version, sub_dir)
        proc_name = proc_names[0] if proc_names else ""
        # 安装位置由 start.sh 决定，可能在任意目录；这里只按 app.yaml 的进程名全机匹配。
        matched = _match_processes_by_name(proc_names)

        all_pids = _collect_all_pids(matched)
        io1_map, io2_map = _batch_io_sample(all_pids)

        processes: list = []
        seen_pids: set = set()
        for pid in matched:
            if pid in seen_pids:
                continue
            seen_pids.add(pid)
            tree = _get_process_tree(pid, io1_map, io2_map)
            if tree["parent"]:
                processes.append(tree["parent"])
            for child in tree["children"]:
                if child["pid"] not in seen_pids:
                    seen_pids.add(child["pid"])
                    processes.append(child)

        return {
            "code": 200,
            "message": "查询成功",
            "ip": get_ip(),
            "data": processes,
            "summary": {
                "total_processes": len(processes),
                "total_cpu_percent": round(sum(p.get("cpu_percent", 0) or 0 for p in processes), 2),
                "total_memory_rss_bytes": sum(p.get("memory_rss_bytes", 0) or 0 for p in processes),
                "total_memory_vms_bytes": sum(p.get("memory_vms_bytes", 0) or 0 for p in processes),
                "total_memory_percent": round(sum(p.get("memory_percent", 0) or 0 for p in processes), 2),
                "total_threads": sum(p.get("num_threads", 0) or 0 for p in processes),
                "total_io_read_bytes_per_sec": round(sum(p.get("io_read_bytes_per_sec", 0) or 0 for p in processes), 2),
                "total_io_write_bytes_per_sec": round(sum(p.get("io_write_bytes_per_sec", 0) or 0 for p in processes), 2),
            },
            "service_name": service_name,
            "version": version,
            "proc_name": proc_name,
            "process_names": proc_names,
            "query_time": datetime.now().isoformat(),
        }

    raise HTTPException(status_code=404, detail="不支持的应用类型")
