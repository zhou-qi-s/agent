"""
版本管理相关的 API 路由

版本、下载/安装/运行状态统一来自 Agent 本地 SQLite；
缓存区目录只用于补全软件 ID 和目录大小，不再读写运行区 state/config.yaml。
"""
import logging
import os
import re
import shutil
from typing import List

import yaml
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from core import app_state_store
from core.task_utils.install_script import (
    DEFAULT_SCRIPT_NAME,
    InstallScriptError,
    list_version_scripts,
    read_process_names,
)
from utils.app_path import find_cache_version_dir, read_state, resolve_sub_dir

router = APIRouter()

# 应用包内元信息文件（版本目录下）
_META_DIR = "config"
_META_FILE = "app.yaml"
# 缓存区里这些目录不是版本目录，不能补录进应用状态表
_RESERVED_CACHE_DIRS = {"runtime", "state", "current", "app", "bin", "config"}


class VersionListResponse(BaseModel):
    """版本列表响应模型"""
    service_name: str
    versions: List[str]
    app_ids: List[str] = []
    # 与 versions 一一对应的 Agent 本地表状态；没有表记录时为「未下载」
    statuses: List[str] = []
    # 独立的下载/安装/运行状态字段
    download_statuses: List[str] = []
    install_statuses: List[str] = []
    runtime_statuses: List[str] = []
    # Agent 本地保存的安装所需元数据
    file_names: List[str] = []
    application_ids: List[str] = []
    app_types: List[int] = []
    # 与 versions 一一对应的目录占用字节数（供「清除缓存」弹窗展示）
    sizes: List[int] = []
    current_version: str = None
    count: int


class ClearCacheRequest(BaseModel):
    """清除缓存请求模型"""
    service_name: str
    # 可选：只清某个版本；与 versions 二选一
    version: str = ""
    # 可选：要清除的版本列表（前端多选）；不传 version 也不传 versions = 清该应用全部已下载版本
    versions: List[str] = []


def _read_app_id(version_dir: str) -> str:
    """
    读取「版本目录」下 config/app.yaml 中的仓库版本 softwareId。

    新版本 Agent 写入 softwareId；老版本目录只有兼容键 appId，继续读取。
    两者都读不到时返回空串，由平台侧按「应用名 + 版本号」兜底查询。
    """
    meta_path = os.path.join(version_dir, _META_DIR, _META_FILE)
    try:
        if not os.path.isfile(meta_path):
            return ""
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = yaml.safe_load(f) or {}
        if not isinstance(meta, dict):
            return ""
        return str(meta.get("softwareId") or meta.get("appId") or "").strip()
    except Exception as e:
        logging.warning("[版本列表] 读取 app.yaml 的 softwareId/appId 失败: %s -> %s", meta_path, e)
        return ""


def _validate_path_segment(value: str, label: str) -> str:
    """服务名/版本号只允许作为单层目录名，拒绝路径穿越。"""
    segment = str(value or "").strip()
    if not segment or segment in (".", "..") or "/" in segment or "\\" in segment:
        raise HTTPException(status_code=400, detail=f"{label} 参数不合法")
    return segment


@router.get("/install_script", response_model=dict)
async def get_install_script(
    service_name: str = Query(..., description="应用名称（缓存区目录名）"),
    version: str = Query(..., description="已下载的版本号"),
    sub_dir: str = Query("", description="类别子目录：displayConsole/plugin，留空自动探测"),
):
    """
    读取缓存版本目录 bin/ 下的脚本，供安装弹窗拉取后编辑。
    节点上没有脚本时返回 install.sh 的空模板位（exists=false）。
    """
    service_name = _validate_path_segment(service_name, "service_name")
    version = _validate_path_segment(version, "version")
    sub_dir = str(sub_dir or "").strip().strip("/\\")
    if sub_dir and sub_dir not in ("displayConsole", "plugin"):
        raise HTTPException(status_code=400, detail="sub_dir 参数不合法")
    if not sub_dir:
        sub_dir = resolve_sub_dir(service_name)

    from core.utils import load_config

    config = load_config()
    download_dir = config.get("server", {}).get("download", "")
    if not download_dir:
        raise HTTPException(status_code=500, detail="下载目录未配置")

    version_dir = find_cache_version_dir(service_name, version, sub_dir)
    if not version_dir:
        raise HTTPException(status_code=404, detail=f"缓存区中没有版本 {version}，请先下载")

    try:
        scripts = list_version_scripts(version_dir)
    except InstallScriptError as e:
        raise HTTPException(status_code=400, detail=str(e))

    execute_script = DEFAULT_SCRIPT_NAME
    if not any(script["name"] == DEFAULT_SCRIPT_NAME and script.get("exists") for script in scripts):
        execute_script = scripts[0]["name"] if scripts else DEFAULT_SCRIPT_NAME

    return {
        "code": 200,
        "message": "获取成功",
        "data": {
            "service_name": service_name,
            "version": version,
            "sub_dir": sub_dir,
            "version_dir": version_dir,
            "execute_script": execute_script,
            "scripts": scripts,
            # 供启动/安装弹窗展示编辑；平台巡检按此处的值匹配进程
            "process_names": read_process_names(version_dir),
        },
    }


def _read_meta_version(version_dir: str) -> str:
    """读取版本目录 config/app.yaml 的展示版本号。"""
    meta_path = os.path.join(version_dir, _META_DIR, _META_FILE)
    try:
        if not os.path.isfile(meta_path):
            return ""
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = yaml.safe_load(f) or {}
        return str(meta.get("version", "") or "").strip() if isinstance(meta, dict) else ""
    except Exception as e:
        logging.warning("[版本列表] 读取 app.yaml version 失败: %s -> %s", meta_path, e)
        return ""


def _find_app_dirs(download_dir: str, sub_dir: str, service_name: str) -> dict:
    """
    返回 {展示版本: 目录绝对路径}。

    新模型：{download}/{应用ID}/{softwareId}/，目录名是 softwareId，
    展示版本从 config/app.yaml 或本地状态表读取。
    兼容旧模型：{download}/{应用名}/{展示版本}/ 和 {download}/{应用名}.{展示版本}/。
    """
    base = os.path.join(download_dir, sub_dir) if sub_dir else download_dir
    result = {}
    if not os.path.isdir(base):
        return result

    sid_to_version = {}
    try:
        for row in app_state_store.list_current_status(service_name):
            sid = str(row.get("software_id") or "").strip()
            ver = str(row.get("version") or "").strip()
            if sid and ver:
                sid_to_version[sid] = ver
    except Exception as e:
        logging.warning("[缓存区] 读取状态表版本映射失败: %s -> %s", service_name, e)

    # A. 标准结构：第一层目录是应用身份，第二层是新模型的 softwareId 或旧模型的版本号
    std = os.path.join(base, service_name)
    if os.path.isdir(std) and not os.path.islink(std):
        try:
            for name in os.listdir(std):
                p = os.path.join(std, name)
                if name.startswith(".") or name in _RESERVED_CACHE_DIRS or not os.path.isdir(p) or os.path.islink(p):
                    continue
                version = sid_to_version.get(name, "")
                if not version:
                    version = _read_meta_version(p) or name
                # 新模型目录里 app.yaml 可能还没落库，必须用 softwareId 目录本身做键的兜底
                result.setdefault(version, p)
        except OSError as e:
            logging.warning("[缓存区] 列出目录失败: %s -> %s", std, e)

    # B. 平铺结构：{service_name}.{version}
    prefix = service_name + "."
    try:
        for name in os.listdir(base):
            p = os.path.join(base, name)
            if name.startswith(".") or name in _RESERVED_CACHE_DIRS or not os.path.isdir(p) or os.path.islink(p):
                continue
            if name.startswith(prefix) and len(name) > len(prefix):
                ver = name[len(prefix):]
                if re.search(r'(YYJCRJ|XNJ|XKT|CJ)', ver, re.IGNORECASE):
                    continue
                version_path = os.path.join(p, ver)
                result.setdefault(_read_meta_version(version_path if os.path.isdir(version_path) else p) or ver,
                                  version_path if os.path.isdir(version_path) else p)
    except OSError as e:
        logging.warning("[缓存区] 列出目录失败: %s -> %s", base, e)
    return result


@router.get("/list", response_model=dict)
async def get_service_versions(
    service_name: str = Query(..., description="应用名称")
):
    """
    根据应用名称返回该应用的版本状态。

    状态来源：Agent 本地 SQLite 应用状态表 agent_app_state。
    - 表里没有记录 → 未下载；
    - 表里有记录但最新状态是「未下载」 → 未下载；
    - 表里最新状态是「已下载/已安装/运行中」 → 按表里的状态返回。

    缓存区目录只用于补全 appId 和目录大小，不再决定"是否已下载"。
    """
    from core.utils import load_config

    config = load_config()
    download_dir = config.get("server", {}).get("download", "")
    sub_dir = resolve_sub_dir(service_name)
    app_dir = os.path.join(download_dir, sub_dir, service_name) if download_dir and sub_dir \
        else os.path.join(download_dir, service_name) if download_dir else ""

    # 当前版本来自 Agent 本地状态表：current_version 表示运行中，installed_version 表示唯一当前安装版本。
    current_version = None
    installed_version = None
    current_installed = app_state_store.get_current_installed(service_name)
    if current_installed:
        installed_version = str(current_installed.get("version") or "").strip() or None

    # Agent 本地应用状态表：每个版本只取最新一条状态；历史状态仍保留在表里
    state_rows = app_state_store.list_current_status(service_name)
    version_dirs = _find_app_dirs(download_dir, sub_dir, service_name) if download_dir else {}

    # 首次接入该应用时，把已经在缓存区里的版本补录为「已下载」。
    # 如果表里已有任何状态（包括明确的「未下载」），就不再按目录猜测，避免覆盖人工清理记录。
    if not state_rows and version_dirs:
        for version, path in version_dirs.items():
            app_state_store.update_status(
                service_name=service_name,
                version=version,
                field="download_status",
                status=app_state_store.STATUS_DOWNLOADED,
                software_id=_read_app_id(path),
                app_name=service_name,
                file_name=service_name,
                detail="import existing cache directory",
                source="cache_import",
            )
        state_rows = app_state_store.list_current_status(service_name)

    items = {}
    for row in state_rows:
        version = str(row.get("version") or "").strip()
        if not version:
            continue
        key = (version, str(row.get("software_id") or "").strip(), str(row.get("app_name") or service_name).strip())
        items[key] = {
            "version": version,
            "software_id": str(row.get("software_id") or "").strip(),
            "file_name": str(row.get("file_name") or row.get("software_id") or service_name).strip(),
            "app_name": str(row.get("app_name") or service_name).strip(),
            "download_status": app_state_store.normalize_status(row.get("download_status")),
            "install_status": app_state_store.normalize_status(row.get("install_status")),
            "runtime_status": app_state_store.normalize_status(row.get("runtime_status")),
            "status": app_state_store.normalize_status(row.get("status")),
            "application_id": str(row.get("application_id") or "").strip(),
            "app_type": row.get("app_type"),
            "size": 0,
        }

    # 目录只补充 appId / size；表里有状态就以表为准（包括「未下载」）
    for version, path in version_dirs.items():
        sid = _read_app_id(path)
        exact = (version, sid, service_name)
        match = items.get(exact)
        if match is None:
            for key, value in items.items():
                if key[0] == version and (not key[1] or key[1] == sid):
                    match = value
                    break
        if match is None:
            match = {
                "version": version,
                "software_id": sid,
                "app_name": os.path.basename(os.path.dirname(path)) or service_name,
                "download_status": app_state_store.STATUS_NOT_DOWNLOADED,
                "install_status": app_state_store.STATUS_NOT_INSTALLED,
                "runtime_status": app_state_store.STATUS_NOT_RUNNING,
                "status": app_state_store.STATUS_NOT_DOWNLOADED,
                "application_id": "",
                "app_type": None,
                "size": 0,
            }
            items[(version, sid, service_name)] = match
        match["size"] = _dir_size(path)
        if not match["software_id"] and sid:
            match["software_id"] = sid

    ordered = sorted(items.values(), key=lambda x: str(x.get("version") or ""), reverse=True)
    for item in ordered:
        if item.get("runtime_status") == app_state_store.STATUS_RUNNING:
            current_version = item["version"]
            break
    versions = [str(x["version"]) for x in ordered]
    app_ids = [str(x.get("software_id") or "") for x in ordered]
    statuses = [str(x.get("status") or app_state_store.STATUS_NOT_DOWNLOADED) for x in ordered]
    download_statuses = [str(x.get("download_status") or app_state_store.STATUS_NOT_DOWNLOADED) for x in ordered]
    install_statuses = [str(x.get("install_status") or app_state_store.STATUS_NOT_INSTALLED) for x in ordered]
    runtime_statuses = [str(x.get("runtime_status") or app_state_store.STATUS_NOT_RUNNING) for x in ordered]
    file_names = [str(x.get("file_name") or x.get("software_id") or service_name) for x in ordered]
    application_ids = [str(x.get("application_id") or "") for x in ordered]
    app_types = [int(x.get("app_type")) if x.get("app_type") is not None else 0 for x in ordered]
    sizes = [int(x.get("size") or 0) for x in ordered]
    logging.info("[版本列表] service=%s versions=%s statuses=%s sizes=%s current=%s",
                 service_name, versions, statuses, sizes, current_version)

    return {
        "code": 200,
        "message": "获取成功",
        "data": {
            "service_name": service_name,
            "versions": versions,
            "app_ids": app_ids,
            "statuses": statuses,
            "download_statuses": download_statuses,
            "install_statuses": install_statuses,
            "runtime_statuses": runtime_statuses,
            "file_names": file_names,
            "application_ids": application_ids,
            "app_types": app_types,
            "sizes": sizes,
            "current_version": current_version,
            "installed_version": installed_version,
            "count": len(versions)
        }
    }


def _dir_size(path: str) -> int:
    """统计目录占用字节数（不跟随软链接，读不到的条目跳过）。"""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            fp = os.path.join(root, name)
            try:
                if not os.path.islink(fp):
                    total += os.path.getsize(fp)
            except OSError:
                continue
    return total


def _mark_not_downloaded(service_name: str, version: str, software_id: str = "",
                         detail: str = "", source: str = "clear_cache") -> None:
    """清缓存/缓存缺失时，下载、安装、运行三个状态字段一起归零。"""
    for field, status in (
        ("download_status", app_state_store.STATUS_NOT_DOWNLOADED),
        ("install_status", app_state_store.STATUS_NOT_INSTALLED),
        ("runtime_status", app_state_store.STATUS_NOT_RUNNING),
    ):
        app_state_store.update_status(
            service_name=service_name,
            version=version,
            field=field,
            status=status,
            software_id=software_id,
            app_name=service_name,
            detail=detail,
            source=source,
        )


@router.post("/clear_cache", response_model=dict)
async def clear_service_cache(req: ClearCacheRequest):
    """
    清除节点「缓存区」里该应用已下载的版本目录（用于释放磁盘）。

    ★ 安全约束（很重要，别去掉）：
      · **保留运行区当前安装/运行的版本** —— 运行区 current/app/bin/config 都是指向
        缓存区版本目录的软链接，删了它服务直接起不来（重新下载也救不回"已安装"状态）。
      · 跳过隐藏目录（下载中的 `.staging` 等中间态），避免打断正在进行的下载。
      · 只指定单个 version 且它正是已安装版本 → 400 拒绝（明确告诉调用方不能删）；
        多选 versions 里含已安装版本 → 只跳过它并在 skipped 里说明，不影响其它版本删除。

    请求：
        {service_name, versions: ["3.9.2", ...]}  前端「清除缓存」弹窗多选
        {service_name, version: "3.9.2"}          单版本（兼容旧调用）
        {service_name}                            不传版本 = 清该应用全部已下载版本
    返回：data.{deleted[], skipped[], missing[], kept_version, freed_bytes, freed_mb, app_dir}
    """
    from core.utils import load_config

    service_name = (req.service_name or "").strip()
    if not service_name:
        raise HTTPException(status_code=400, detail="service_name 不能为空")

    config = load_config()
    download_dir = config.get("server", {}).get("download", "")
    if not download_dir:
        raise HTTPException(status_code=500, detail="下载目录未配置")

    sub_dir = resolve_sub_dir(service_name)
    app_dir = os.path.join(download_dir, sub_dir, service_name) if sub_dir \
        else os.path.join(download_dir, service_name)

    # 当前安装版本只认 SQLite 的 current_installed=1，必须保留。
    current_installed = app_state_store.get_current_installed(service_name)
    kept_version = str(current_installed.get("version") or "").strip() if current_installed else ""

    only_version = (req.version or "").strip()
    want_versions = [str(v).strip() for v in (req.versions or []) if str(v).strip()]
    # 单版本模式 = 只传了 version（没传 versions）
    single_mode = bool(only_version) and not want_versions
    if single_mode and kept_version and only_version == kept_version:
        raise HTTPException(
            status_code=400,
            detail=f"版本 {only_version} 是当前安装版本（current_installed=1），不能清除（要删请先卸载）"
        )

    # ★2026-11-09（第九轮 D7）：两种缓存区结构都要能清 —— 原来只认
    #   {download}/{service}/{version}，现场是平铺的 {service}.{version}，
    #   于是返回 deleted=[]、freed=0，"清除缓存"等于没干活。
    version_dirs = _find_app_dirs(download_dir, sub_dir, service_name)
    if not version_dirs:
        return {
            "code": 200,
            "message": "该应用在节点缓存区没有目录，无需清理",
            "data": {
                "service_name": service_name,
                "app_dir": app_dir,
                "deleted": [],
                "skipped": [],
                "missing": [],
                "kept_version": kept_version,
                "freed_bytes": 0,
                "freed_mb": 0,
            },
        }

    deleted = []
    skipped = []
    freed = 0
    # 请求了、但缓存区里已经找不到的版本（被并发删过 / 名字写错）
    requested = want_versions if want_versions else ([only_version] if single_mode else [])
    missing = [v for v in requested if v not in version_dirs]
    for version in missing:
        _mark_not_downloaded(
            service_name=service_name,
            version=version,
            detail="cache missing",
            source="clear_cache",
        )

    for name in sorted(version_dirs.keys()):
        full = version_dirs[name]
        # 指定了要删哪些版本时，其余目录原样保留（不写进 skipped，避免干扰前端提示）
        if requested and name not in requested:
            continue
        if kept_version and name == kept_version:
            skipped.append({"version": name, "reason": "当前安装/运行的版本，已保留"})
            continue

        size = _dir_size(full)
        software_id = _read_app_id(full)
        try:
            shutil.rmtree(full)
            deleted.append({"version": name, "size": size})
            freed += size
            _mark_not_downloaded(
                service_name=service_name,
                version=name,
                software_id=software_id,
                detail="cache cleared",
                source="clear_cache",
            )
            logging.info("[清除缓存] 已删除版本目录: %s (%d bytes)", full, size)
        except Exception as e:
            skipped.append({"version": name, "reason": f"删除失败: {e}"})
            logging.warning("[清除缓存] 删除版本目录失败: %s -> %s", full, e)

    freed_mb = round(freed / 1048576.0, 2)
    logging.info("[清除缓存] service=%s app_dir=%s deleted=%s kept=%s freed=%d bytes",
                 service_name, app_dir, [d["version"] for d in deleted], kept_version, freed)
    return {
        "code": 200,
        "message": f"已清除 {len(deleted)} 个版本，释放 {freed_mb} MB",
        "data": {
            "service_name": service_name,
            "app_dir": app_dir,
            "deleted": deleted,
            "skipped": skipped,
            "missing": missing,
            "kept_version": kept_version,
            "freed_bytes": freed,
            "freed_mb": freed_mb,
        },
    }
