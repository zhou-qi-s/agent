"""
安装脚本读取与覆盖工具

安装弹窗会把节点缓存区版本目录 bin/ 下的脚本拉到页面编辑，
提交时随安装任务下发 install_scripts / execute_script。
这里统一负责：
    1. 校验脚本名（只允许 bin/ 下的 .sh 文件，防路径穿越）
    2. 校验脚本内容与数量上限
    3. 读取已有脚本供前端展示
    4. 执行前把编辑后的脚本写入版本目录并赋予可执行权限

脚本只写入缓存区版本目录，不新增运行区软链接；
Agent 安装状态仍由 core.app_state_store.mark_installed 写入 SQLite。
"""

import logging
import os
import re
import shutil
import uuid
from typing import Any, Dict, List, Optional, Tuple

import yaml

SCRIPT_DIR_NAME = "bin"
DEFAULT_SCRIPT_NAME = "install.sh"
MAX_SCRIPT_BYTES = 512 * 1024
MAX_SCRIPT_COUNT = 20

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.sh$")

# 进程名元信息（版本目录 config/app.yaml）
_META_DIR_NAME = "config"
_META_FILE_NAME = "app.yaml"
MAX_PROCESS_NAME_LEN = 64
MAX_PROCESS_NAME_COUNT = 20
# 只排除分隔符与路径字符：进程名可以是中文/带空格的真实名称，巡检侧也是按原样字符串匹配
_BAD_PROCESS_NAME_CHARS = re.compile(r"[,，\s/\\]")


class InstallScriptError(ValueError):
    """脚本参数不合法或写入失败"""


def validate_script_name(name: Any) -> str:
    """校验脚本文件名，只允许 bin/ 下简单的 .sh 文件名。"""
    script_name = str(name or "").strip()
    separators = [os.sep]
    if os.altsep:
        separators.append(os.altsep)
    if not _SAFE_NAME_RE.fullmatch(script_name):
        raise InstallScriptError(f"非法的脚本文件名: {script_name or '(空)'}")
    if script_name.startswith(".") or ".." in script_name:
        raise InstallScriptError(f"非法的脚本文件名: {script_name}")
    for sep in separators:
        if sep and sep in script_name:
            raise InstallScriptError(f"非法的脚本文件名: {script_name}")
    return script_name


def normalize_execute_script(execute_script: Any) -> str:
    """校验要执行的脚本名，留空时默认 install.sh。"""
    name = str(execute_script or "").strip()
    if not name:
        return DEFAULT_SCRIPT_NAME
    return validate_script_name(name)


def normalize_script_overrides(raw: Any) -> List[Dict[str, str]]:
    """
    规范化平台下发的脚本覆盖内容。

    接受两种格式（兼容不同调用方）：
        [{"name": "install.sh", "content": "..."}, ...]
        {"install.sh": "..."}
    """
    if raw is None:
        return []
    if isinstance(raw, dict):
        pairs: List[Tuple[Any, Any]] = list(raw.items())
    elif isinstance(raw, list):
        pairs = []
        for item in raw:
            if not isinstance(item, dict):
                raise InstallScriptError("脚本覆盖项必须是对象")
            pairs.append((item.get("name"), item.get("content", "")))
    else:
        raise InstallScriptError("install_scripts 必须是数组或对象")

    if len(pairs) > MAX_SCRIPT_COUNT:
        raise InstallScriptError(f"脚本数量超过上限 {MAX_SCRIPT_COUNT}")

    result: List[Dict[str, str]] = []
    seen = set()
    for name, content in pairs:
        script_name = validate_script_name(name)
        if script_name in seen:
            raise InstallScriptError(f"脚本文件名重复: {script_name}")
        seen.add(script_name)
        content = "" if content is None else str(content)
        if len(content.encode("utf-8")) > MAX_SCRIPT_BYTES:
            raise InstallScriptError(f"脚本内容超过 {MAX_SCRIPT_BYTES} 字节: {script_name}")
        result.append({"name": script_name, "content": content})
    return result


def list_version_scripts(version_dir: str) -> List[Dict[str, Any]]:
    """读取缓存版本目录 bin/ 下的 .sh 脚本；没有 install.sh 时补一个空模板位。"""
    scripts: List[Dict[str, Any]] = []
    bin_dir = os.path.join(version_dir, SCRIPT_DIR_NAME)
    if os.path.isdir(bin_dir):
        for name in sorted(os.listdir(bin_dir)):
            try:
                validate_script_name(name)
            except InstallScriptError:
                continue
            path = os.path.join(bin_dir, name)
            if not os.path.isfile(path) or os.path.islink(path):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
            except OSError as e:
                raise InstallScriptError(f"读取脚本失败: {name} -> {e}")
            scripts.append({"name": name, "content": content, "exists": True})

    if not any(script["name"] == DEFAULT_SCRIPT_NAME for script in scripts):
        scripts.insert(0, {"name": DEFAULT_SCRIPT_NAME, "content": "", "exists": False})
    return scripts


def apply_script_overrides(
    version_dir: str,
    overrides: Any,
    execute_script: Any = "",
) -> Optional[str]:
    """
    把编辑后的脚本写入版本目录，返回本次应执行的脚本绝对路径。

    没有下发覆盖内容时返回 execute_script（或 install.sh）对应的已有脚本路径；
    目标脚本不存在时返回 None，由调用方走原来的「未找到安装脚本」逻辑。
    """
    execute_name = normalize_execute_script(execute_script)
    items = normalize_script_overrides(overrides)
    bin_dir = os.path.join(version_dir, SCRIPT_DIR_NAME)

    if items:
        if os.path.islink(bin_dir):
            raise InstallScriptError("版本目录的 bin 是软链接，拒绝写入脚本")
        os.makedirs(bin_dir, exist_ok=True)

    for item in items:
        path = os.path.join(bin_dir, item["name"])
        if os.path.islink(path):
            os.unlink(path)
        elif os.path.exists(path) and not os.path.isfile(path):
            raise InstallScriptError(f"脚本路径不是普通文件: {item['name']}")
        with open(path, "w", encoding="utf-8") as f:
            f.write(item["content"])
        os.chmod(path, 0o755)

    script_path = os.path.join(bin_dir, execute_name)
    return script_path if os.path.isfile(script_path) and not os.path.islink(script_path) else None


class ScriptWorkspace:
    """单次任务使用的脚本副本及其清理句柄。"""

    def __init__(self, script_path: Optional[str], workspace_dir: Optional[str] = None):
        self.script_path: Optional[str] = script_path
        self.workspace_dir: Optional[str] = workspace_dir

    def cleanup(self) -> None:
        if self.workspace_dir and os.path.isdir(self.workspace_dir):
            shutil.rmtree(self.workspace_dir, ignore_errors=True)
            logging.info("[脚本工作区] 已清理: %s", self.workspace_dir)
        self.script_path = None
        self.workspace_dir = None


def prepare_script_execution(
    version_dir: str,
    overrides: Any,
    execute_script: Any = "",
) -> ScriptWorkspace:
    """
    准备本次任务要执行的脚本，不修改缓存包里的原始脚本。

    有页面编辑内容时，在版本目录下创建临时脚本目录，复制原 bin/ 下脚本后写入编辑内容。
    临时目录与 bin/ 同级，脚本里用 `$(dirname "$0")/../` 访问包内资源仍然有效；
    INSTALL_PATH 仍指向原始版本目录。调用方必须在执行后（成功/失败/异常）调用 cleanup()。
    """
    execute_name = normalize_execute_script(execute_script)
    items = normalize_script_overrides(overrides)
    bin_dir = os.path.join(version_dir, SCRIPT_DIR_NAME)
    if not items:
        script_path = os.path.join(bin_dir, execute_name)
        return ScriptWorkspace(
            script_path if os.path.isfile(script_path) and not os.path.islink(script_path) else None
        )

    if os.path.islink(bin_dir) or (os.path.exists(bin_dir) and not os.path.isdir(bin_dir)):
        raise InstallScriptError("版本目录的 bin 异常，拒绝创建脚本工作区")

    workspace_dir = os.path.join(version_dir, f".agent-scripts-{uuid.uuid4().hex[:12]}")
    os.makedirs(workspace_dir, exist_ok=False)
    try:
        if os.path.isdir(bin_dir):
            for name in os.listdir(bin_dir):
                try:
                    validate_script_name(name)
                except InstallScriptError:
                    continue
                source = os.path.join(bin_dir, name)
                if os.path.isfile(source) and not os.path.islink(source):
                    shutil.copy2(source, os.path.join(workspace_dir, name))

        for item in items:
            path = os.path.join(workspace_dir, item["name"])
            if os.path.islink(path):
                os.unlink(path)
            with open(path, "w", encoding="utf-8") as f:
                f.write(item["content"])
            os.chmod(path, 0o755)

        script_path = os.path.join(workspace_dir, execute_name)
        if not os.path.isfile(script_path) or os.path.islink(script_path):
            return ScriptWorkspace(None, workspace_dir)
        logging.info("[脚本工作区] 本次执行脚本: %s (原包脚本未被修改)", script_path)
        return ScriptWorkspace(script_path, workspace_dir)
    except Exception:
        shutil.rmtree(workspace_dir, ignore_errors=True)
        raise


# =============================================================================
# 进程名读取 / 写回（供启动弹窗展示编辑）
# =============================================================================

def normalize_process_names(raw: Any) -> List[str]:
    """把平台下发的进程名（数组 / 逗号分隔字符串）规范成去重后的非空列表。"""
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple)) else re.split(r"[,，\s]+", str(raw))
    result: List[str] = []
    for item in items:
        name = str(item or "").strip()
        if not name or name in result:
            continue
        if len(name) > MAX_PROCESS_NAME_LEN or _BAD_PROCESS_NAME_CHARS.search(name):
            raise InstallScriptError(f"非法的进程名称: {name}")
        result.append(name)
        if len(result) > MAX_PROCESS_NAME_COUNT:
            raise InstallScriptError(f"进程名称数量超过上限 {MAX_PROCESS_NAME_COUNT}")
    return result


def read_process_names(version_dir: str) -> List[str]:
    """
    读取版本目录 config/app.yaml 的进程名列表。

    与巡检侧口径一致：优先 processes（列表或逗号分隔字符串），
    兼容老的 name 单字段；都没有时返回空列表。
    """
    meta_path = os.path.join(version_dir, _META_DIR_NAME, _META_FILE_NAME)
    if not os.path.isfile(meta_path):
        return []
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = yaml.safe_load(f) or {}
        if not isinstance(meta, dict):
            return []
        # 读取要宽松：巡检侧不校验字符集，这里也不能因特殊字符把已有进程名读丢
        raw = meta.get("processes")
        items = raw if isinstance(raw, (list, tuple)) else re.split(r"[,，\s]+", str(raw or ""))
        names: List[str] = []
        for item in items:
            name = str(item or "").strip()
            if name and name not in names:
                names.append(name)
        if names:
            return names
        name = str(meta.get("name", "") or "").strip()
        return [name] if name else []
    except Exception as e:
        logging.warning("[进程名] 读取 app.yaml 失败: %s -> %s", meta_path, e)
        return []


def write_process_names(version_dir: str, raw: Any) -> List[str]:
    """
    把页面编辑后的进程名写回版本目录 config/app.yaml 的 processes 字段。

    只改 processes，保留 app.yaml 的其它键（version / appType / desc / suffix / appId 等）；
    不写 name —— 用户侧已统一改用 processes，巡检也优先读 processes。
    """
    names = normalize_process_names(raw)
    # 空输入语义：不写空 processes，保持包内原配置不变，避免误清空巡检名。
    if not names:
        return []
    meta_path = os.path.join(version_dir, _META_DIR_NAME, _META_FILE_NAME)
    meta = {}
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                loaded = yaml.safe_load(f) or {}
            if isinstance(loaded, dict):
                meta = loaded
        except Exception as e:
            logging.warning("[进程名] 读取旧 app.yaml 失败，将重建: %s -> %s", meta_path, e)

    meta["processes"] = names
    temp_path = f"{meta_path}.tmp-{uuid.uuid4().hex[:8]}"
    try:
        os.makedirs(os.path.dirname(meta_path), exist_ok=True)
        with open(temp_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(meta, f, allow_unicode=True, sort_keys=False, default_flow_style=False)
        os.replace(temp_path, meta_path)
        logging.info("[进程名] 已写回 app.yaml: %s -> %s", meta_path, names)
    except OSError as e:
        if os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except OSError:
                pass
        raise InstallScriptError(f"写入进程名失败: {e}")
    return names
