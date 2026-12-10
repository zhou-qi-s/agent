"""安装脚本读取/覆盖与安装任务的单元测试（仅依赖标准库）。"""

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.task_utils import download as download_task_module
from core.task_utils import install as install_task_module
from core.task_utils import plugin_install as plugin_install_task_module
from core.task_utils import start as start_task_module
from core.task_utils import stop as stop_task_module
from core.task_utils import uninstall as uninstall_task_module
from core.task_utils import xkt_Install as xkt_install_task_module
from core.task_utils.install_script import (
    DEFAULT_SCRIPT_NAME,
    InstallScriptError,
    apply_script_overrides,
    list_version_scripts,
    normalize_script_overrides,
    prepare_script_execution,
    read_process_names,
    validate_script_name,
    write_process_names,
)


class FakeResult:
    def __init__(self, success=True, code=0, stdout="ok", stderr="", still_running=False):
        self.success = success
        self.code = code
        self.stdout = stdout
        self.stderr = stderr
        self.still_running = still_running


class InstallScriptTests(unittest.TestCase):
    def tmpdir(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return temp.name

    def test_validate_script_name_rejects_path_traversal(self):
        self.assertEqual(validate_script_name("install.sh"), "install.sh")
        for name in ("../install.sh", "bin/install.sh", "install..sh", ".install.sh", "install.txt", ""):
            with self.assertRaises(InstallScriptError):
                validate_script_name(name)

    def test_normalize_script_overrides_accepts_list_and_mapping(self):
        overrides = normalize_script_overrides([
            {"name": "install.sh", "content": "echo one"},
            {"name": "custom.sh", "content": "echo two"},
        ])
        self.assertEqual([item["name"] for item in overrides], ["install.sh", "custom.sh"])
        self.assertEqual(
            normalize_script_overrides({"install.sh": "echo one"}),
            [{"name": "install.sh", "content": "echo one"}],
        )

    def test_normalize_script_overrides_rejects_oversized_content(self):
        with self.assertRaises(InstallScriptError):
            normalize_script_overrides([{"name": "install.sh", "content": "x" * (513 * 1024)}])

    def test_list_version_scripts_adds_default_placeholder(self):
        root = self.tmpdir()
        self.assertEqual(
            list_version_scripts(root),
            [{"name": DEFAULT_SCRIPT_NAME, "content": "", "exists": False}],
        )

        bin_dir = Path(root) / "bin"
        bin_dir.mkdir()
        (bin_dir / "install.sh").write_text("#!/bin/bash\necho ok", encoding="utf-8")
        scripts = list_version_scripts(root)
        self.assertTrue(scripts[0]["exists"])
        self.assertIn("echo ok", scripts[0]["content"])

    def test_apply_script_overrides_writes_executable_files(self):
        root = self.tmpdir()
        path = apply_script_overrides(
            root,
            [{"name": "install.sh", "content": "#!/bin/bash\necho new"}],
            "install.sh",
        )
        self.assertEqual(path, os.path.join(root, "bin", "install.sh"))
        self.assertIn("echo new", Path(path).read_text(encoding="utf-8"))
        self.assertTrue(os.stat(path).st_mode & stat.S_IXUSR)

    def test_apply_script_overrides_without_override_uses_existing(self):
        root = self.tmpdir()
        bin_dir = Path(root) / "bin"
        bin_dir.mkdir()
        (bin_dir / "install.sh").write_text("echo old", encoding="utf-8")
        self.assertEqual(apply_script_overrides(root, None, ""), str(bin_dir / "install.sh"))
        self.assertIsNone(apply_script_overrides(root, None, "missing.sh"))

    def test_install_task_runs_overridden_script_and_marks_installed(self):
        root = self.tmpdir()
        version_dir = Path(root) / "demo" / "1.0.0"
        (version_dir / "bin").mkdir(parents=True)
        original = "#!/bin/bash\necho original"
        (version_dir / "bin" / "install.sh").write_text(original, encoding="utf-8")
        marked = {}
        captured = {}

        def fake_run_script(**kwargs):
            captured.update(kwargs)
            captured["script_content"] = Path(kwargs["script_path"]).read_text(encoding="utf-8")
            return FakeResult()

        with patch.object(install_task_module, "_DOWNLOAD_BASE", root), \
                patch.object(install_task_module, "find_cache_version_dir", return_value=str(version_dir)), \
                patch.object(install_task_module.app_state_store, "mark_installed",
                             side_effect=lambda **kwargs: marked.update(kwargs)), \
                patch.object(install_task_module.Shell, "run_script", side_effect=fake_run_script):
            result = install_task_module.install_task({
                "task_id": "test-1",
                "file_name": "demo",
                "version": "1.0.0",
                "install_scripts": [{"name": "install.sh", "content": "#!/bin/bash\necho custom"}],
                "execute_script": "install.sh",
                "app_type": 1,
            })

        self.assertTrue(result["success"])
        self.assertIn("custom", captured["script_content"])
        self.assertEqual(captured["env"]["INSTALL_PATH"], str(version_dir))
        self.assertEqual((version_dir / "bin" / "install.sh").read_text(encoding="utf-8"), original)
        self.assertEqual(list((version_dir).glob(".agent-scripts-*")), [])
        self.assertEqual(marked["version"], "1.0.0")
        self.assertEqual(marked["app_type"], 1)

    def test_install_task_rejects_invalid_script_name(self):
        root = self.tmpdir()
        version_dir = Path(root) / "demo" / "1.0.0"
        version_dir.mkdir(parents=True)
        with patch.object(install_task_module, "_DOWNLOAD_BASE", root), \
                patch.object(install_task_module, "find_cache_version_dir", return_value=str(version_dir)):
            result = install_task_module.install_task({
                "task_id": "test-2",
                "file_name": "demo",
                "version": "1.0.0",
                "install_scripts": [{"name": "../evil.sh", "content": "echo bad"}],
            })

        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["error_type"], "InvalidInstallScript")


    def test_start_task_runs_overridden_script(self):
        root = self.tmpdir()
        version_dir = Path(root) / "demo" / "1.0.0"
        (version_dir / "bin").mkdir(parents=True)
        original = "#!/bin/bash\necho original-start"
        (version_dir / "bin" / "start.sh").write_text(original, encoding="utf-8")
        captured = {}

        def fake_exec(script_path, bin_dir, timeout, env=None):
            captured.update({
                "script_path": script_path,
                "bin_dir": bin_dir,
                "env": env or {},
                "script_content": Path(script_path).read_text(encoding="utf-8"),
            })
            return {"success": True, "exit_code": 0, "stdout": "ok", "stderr": ""}

        with patch.object(start_task_module, "_DOWNLOAD_BASE", root), \
                patch.object(start_task_module, "find_cache_version_dir", return_value=str(version_dir)), \
                patch.object(start_task_module.app_state_store, "get_current_installed",
                             return_value={"service_name": "demo", "version": "1.0.0",
                                           "software_id": "100", "install_path": "", "pid_file": ""}), \
                patch.object(start_task_module.app_state_store, "mark_running"), \
                patch.object(start_task_module, "_execute_script", side_effect=fake_exec):
            result = start_task_module.start_task({
                "task_id": "test-start",
                "service_name": "demo",
                "version": "1.0.0",
                "execute_script": "start.sh",
                "install_scripts": [{"name": "start.sh", "content": "#!/bin/bash\necho edited-start"}],
            })

        self.assertTrue(result["success"])
        self.assertIn("edited-start", captured["script_content"])
        self.assertEqual((version_dir / "bin" / "start.sh").read_text(encoding="utf-8"), original)
        self.assertEqual(list(version_dir.glob(".agent-scripts-*")), [])
        self.assertEqual(captured["env"]["INSTALL_PATH"], str(version_dir))

    def test_start_task_skips_when_already_running(self):
        root = self.tmpdir()
        version_dir = Path(root) / "demo" / "1.0.0"
        (version_dir / "bin").mkdir(parents=True)
        (version_dir / "config").mkdir()
        (version_dir / "config" / "pid").write_text("12345", encoding="utf-8")

        with patch.object(start_task_module, "_DOWNLOAD_BASE", root), \
                patch.object(start_task_module, "find_cache_version_dir", return_value=str(version_dir)), \
                patch.object(start_task_module.app_state_store, "get_current_installed",
                             return_value={"service_name": "demo", "version": "1.0.0",
                                           "software_id": "100", "install_path": "", "pid_file": ""}), \
                patch.object(start_task_module, "is_process_alive", return_value=True), \
                patch.object(start_task_module.app_state_store, "mark_running"), \
                patch.object(start_task_module, "_execute_script") as execute_script:
            result = start_task_module.start_task({
                "task_id": "test-start-already",
                "service_name": "demo",
                "version": "1.0.0",
            })

        self.assertTrue(result["success"])
        self.assertTrue(result["data"]["already_running"])
        execute_script.assert_not_called()

    def test_start_task_fails_when_pid_process_exits(self):
        root = self.tmpdir()
        version_dir = Path(root) / "demo" / "1.0.0"
        (version_dir / "bin").mkdir(parents=True)
        (version_dir / "bin" / "start.sh").write_text("#!/bin/bash\necho 999999 > ../config/pid", encoding="utf-8")
        (version_dir / "config").mkdir()
        (version_dir / "config" / "pid").write_text("999999", encoding="utf-8")

        def fake_exec(script_path, bin_dir, timeout, env=None):
            return {"success": True, "exit_code": 0, "stdout": "ok", "stderr": ""}

        with patch.object(start_task_module, "_DOWNLOAD_BASE", root), \
                patch.object(start_task_module, "find_cache_version_dir", return_value=str(version_dir)), \
                patch.object(start_task_module.app_state_store, "get_current_installed",
                             return_value={"service_name": "demo", "version": "1.0.0",
                                           "software_id": "100", "install_path": "", "pid_file": ""}), \
                patch.object(start_task_module, "wait_process_alive", return_value=False), \
                patch.object(start_task_module.app_state_store, "mark_running") as mark_running, \
                patch.object(start_task_module, "_execute_script", side_effect=fake_exec):
            result = start_task_module.start_task({
                "task_id": "test-start-dead",
                "service_name": "demo",
                "version": "1.0.0",
            })

        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["error_type"], "ProcessNotAlive")
        mark_running.assert_not_called()

    def test_stop_task_runs_overridden_script(self):
        root = self.tmpdir()
        version_dir = Path(root) / "demo" / "1.0.0"
        (version_dir / "bin").mkdir(parents=True)
        original = "#!/bin/bash\necho original-stop"
        (version_dir / "bin" / "stop.sh").write_text(original, encoding="utf-8")
        captured = {}

        def fake_exec(script_path, bin_dir, timeout, env=None):
            captured.update({
                "script_path": script_path,
                "env": env or {},
                "script_content": Path(script_path).read_text(encoding="utf-8"),
            })
            return {"success": True, "exit_code": 0, "stdout": "ok", "stderr": ""}

        with patch("utils.app_path.find_cache_version_dir", return_value=str(version_dir)), \
                patch.object(stop_task_module.app_state_store, "get_current_installed",
                             return_value={"file_name": "100", "version": "1.0.0",
                                           "install_path": "", "pid_file": "", "stop_script": ""}), \
                patch.object(stop_task_module.app_state_store, "mark_stopped"), \
                patch.object(stop_task_module, "_execute_script", side_effect=fake_exec):
            result = stop_task_module.stop_task({
                "task_id": "test-stop",
                "service_name": "demo",
                "execute_script": "stop.sh",
                "install_scripts": [{"name": "stop.sh", "content": "#!/bin/bash\necho edited-stop"}],
            })

        self.assertTrue(result["success"])
        self.assertIn("edited-stop", captured["script_content"])
        self.assertEqual((version_dir / "bin" / "stop.sh").read_text(encoding="utf-8"), original)
        self.assertEqual(list(version_dir.glob(".agent-scripts-*")), [])

    def test_uninstall_task_uses_recorded_version_and_overridden_script(self):
        root = self.tmpdir()
        version_dir = Path(root) / "demo" / "1.0.0"
        (version_dir / "bin").mkdir(parents=True)
        original = "#!/bin/bash\necho original-uninstall"
        (version_dir / "bin" / "uninstall.sh").write_text(original, encoding="utf-8")
        captured = {}
        status_calls = []

        def fake_exec(script_path, bin_dir, timeout, env=None):
            captured.update({
                "script_path": script_path,
                "bin_dir": bin_dir,
                "env": env or {},
                "script_content": Path(script_path).read_text(encoding="utf-8"),
            })
            return {"success": True, "exit_code": 0, "stdout": "ok", "stderr": ""}

        with patch.object(uninstall_task_module, "find_cache_version_dir", return_value=str(version_dir)), \
                patch.object(uninstall_task_module.app_state_store, "get_current_installed",
                             return_value={"file_name": "100", "version": "1.0.0",
                                           "install_path": "", "pid_file": "",
                                           "uninstall_script": "", "current_installed": 1}), \
                patch.object(uninstall_task_module.app_state_store, "mark_uninstalled",
                             side_effect=lambda service_name, version: status_calls.append(
                                 {"field": "install_status", "software_id": "100",
                                  "service_name": service_name, "version": version})), \
                patch.object(uninstall_task_module, "_execute_script", side_effect=fake_exec):
            result = uninstall_task_module.uninstall_task({
                "task_id": "test-uninstall",
                "service_name": "demo",
                "version": "1.0.0",
                "app_id": "100",
                "application_id": "100",
                "softwareId": "100",
                "execute_script": "uninstall.sh",
                "install_scripts": [{"name": "uninstall.sh", "content": "#!/bin/bash\necho edited-uninstall"}],
            })

        self.assertTrue(result["success"])
        self.assertIn("edited-uninstall", captured["script_content"])
        self.assertEqual((version_dir / "bin" / "uninstall.sh").read_text(encoding="utf-8"), original)
        self.assertEqual(list(version_dir.glob(".agent-scripts-*")), [])
        self.assertEqual(captured["env"]["INSTALL_PATH"], str(version_dir))
        self.assertTrue(any(call.get("field") == "install_status" and call.get("software_id") == "100"
                            for call in status_calls))


    def test_xkt_install_delegates_to_common_install_with_display_console(self):
        captured = {}

        def fake_install(params, retry=0, timeout=300):
            captured.update(params)
            return {"success": True, "status": 8, "task_type": "install", "message": "安装成功",
                    "data": {}, "error": {}}

        with patch.object(xkt_install_task_module, "install_task", side_effect=fake_install):
            result = xkt_install_task_module.xkt_install_task({
                "task_id": "test-xkt",
                "service_name": "9001",
                "file_name": "201",
                "softwareId": "201",
                "version": "1.0.0",
                "app_id": "9001",
                "application_id": "9001",
            })

        self.assertTrue(result["success"])
        self.assertEqual(result["task_type"], "xkt_install")
        self.assertEqual(captured["sub_dir"], "displayConsole")
        self.assertEqual(captured["service_name"], "9001")

    def test_plugin_install_marks_current_version_in_agent_db(self):
        root = self.tmpdir()
        version_dir = Path(root) / "demo-plugin" / "1.0.0"
        (version_dir / "bin").mkdir(parents=True)
        (version_dir / "bin" / "install.sh").write_text("#!/bin/bash\necho ok", encoding="utf-8")
        marked = {}

        with patch.object(plugin_install_task_module, "_DOWNLOAD_BASE", root), \
                patch.object(plugin_install_task_module, "_APPS_BASE", str(Path(root) / "apps")), \
                patch.object(plugin_install_task_module, "find_cache_version_dir", return_value=str(version_dir)), \
                patch.object(plugin_install_task_module, "find_apps_component_dir", return_value=None), \
                patch.object(plugin_install_task_module, "link_to_current",
                             return_value={"ok": True, "app_dir": str(version_dir), "links": {}}), \
                patch.object(plugin_install_task_module, "verify_links", return_value=[]), \
                patch.object(plugin_install_task_module, "write_state", return_value=True), \
                patch.object(plugin_install_task_module.Shell, "run_script", return_value=FakeResult()), \
                patch.object(plugin_install_task_module.app_state_store, "mark_installed",
                             side_effect=lambda **kwargs: marked.update(kwargs)):
            result = plugin_install_task_module.plugin_install_task({
                "task_id": "test-plugin",
                "service_name": "9002",
                "file_name": "301",
                "softwareId": "301",
                "version": "1.0.0",
                "app_id": "9002",
                "application_id": "9002",
            })

        self.assertTrue(result["success"])
        self.assertEqual(marked["version"], "1.0.0")
        self.assertEqual(marked["software_id"], "301")
        self.assertEqual(marked["app_type"], 4)


    def test_download_generates_app_meta_yaml(self):
        root = self.tmpdir()
        version_dir = Path(root) / "demo" / "1.0.0"
        (version_dir / "config").mkdir(parents=True)
        (version_dir / "config" / "app.yaml").write_text(
            "name: old\ndesc: old-desc\ncustom_key: keep-me\n", encoding="utf-8"
        )

        state_calls = []
        with patch.object(download_task_module.app_state_store, "update_status",
                          side_effect=lambda **kwargs: state_calls.append(kwargs)):
            ok = download_task_module.write_app_id(
                str(version_dir), "1401",
                app_type=1,
                app_name="demo.YYJCRJ.XNJ.1.0.0",
                app_version="1.0.0",
                app_desc="new-desc",
                process_names=["java", "main.bin"],
                suffix="zip",
            )

        self.assertTrue(ok)
        meta = yaml.safe_load((version_dir / "config" / "app.yaml").read_text(encoding="utf-8"))
        self.assertEqual(meta["name"], "demo.YYJCRJ.XNJ")
        self.assertEqual(meta["processes"], ["java", "main.bin"])
        self.assertEqual(meta["version"], "1.0.0")
        self.assertEqual(meta["appType"], "VIRTUAL_MACHINE")
        self.assertEqual(meta["desc"], "new-desc")
        self.assertEqual(meta["suffix"], "zip")
        self.assertEqual(meta["appId"], "1401")
        self.assertEqual(meta["custom_key"], "keep-me")
        self.assertEqual(state_calls[0]["service_name"], "1401")
        self.assertEqual(state_calls[0]["app_name"], "1401")
        self.assertEqual(state_calls[0]["file_name"], "1401")
        self.assertEqual(state_calls[0]["software_id"], "1401")

    def test_download_meta_separates_catalog_id_and_software_id(self):
        root = self.tmpdir()
        version_dir = Path(root) / "9001" / "1401"
        (version_dir / "config").mkdir(parents=True)
        (version_dir / "config" / "app.yaml").write_text("name: old\n", encoding="utf-8")

        state_calls = []
        with patch.object(download_task_module.app_state_store, "update_status",
                          side_effect=lambda **kwargs: state_calls.append(kwargs)):
            ok = download_task_module.write_app_id(
                str(version_dir), "9001",
                application_id="9001",
                app_type=1,
                app_name="demo.YYJCRJ.XNJ.3.9.2",
                app_version="3.9.2",
                process_names=["java"],
                suffix="zip",
                service_name="9001",
                software_id="1401",
            )

        self.assertTrue(ok)
        meta = yaml.safe_load((version_dir / "config" / "app.yaml").read_text(encoding="utf-8"))
        self.assertEqual(meta["appId"], "9001")
        self.assertEqual(meta["applicationId"], "9001")
        self.assertEqual(meta["softwareId"], "1401")
        self.assertEqual(meta["version"], "3.9.2")
        self.assertEqual(state_calls[0]["service_name"], "9001")
        self.assertEqual(state_calls[0]["software_id"], "1401")
        self.assertEqual(state_calls[0]["file_name"], "1401")
    def test_prepare_script_execution_uses_temp_copy_and_cleans_up(self):
        root = self.tmpdir()
        bin_dir = Path(root) / "bin"
        bin_dir.mkdir()
        (bin_dir / "install.sh").write_text("#!/bin/bash\necho original", encoding="utf-8")
        (bin_dir / "helper.sh").write_text("#!/bin/bash\necho helper", encoding="utf-8")

        workspace = prepare_script_execution(
            root,
            [{"name": "install.sh", "content": "#!/bin/bash\necho edited"}],
            "install.sh",
        )
        workspace_dir = workspace.workspace_dir
        try:
            self.assertIsNotNone(workspace.script_path)
            self.assertNotEqual(os.path.dirname(workspace.script_path), str(bin_dir))
            self.assertIn("edited", Path(workspace.script_path).read_text(encoding="utf-8"))
            self.assertIn("helper", (Path(workspace.workspace_dir) / "helper.sh").read_text(encoding="utf-8"))
            self.assertEqual(
                (bin_dir / "install.sh").read_text(encoding="utf-8"),
                "#!/bin/bash\necho original",
            )
        finally:
            workspace.cleanup()
        self.assertFalse(os.path.exists(workspace_dir))

    def test_write_process_names_empty_keeps_existing_config(self):
        root = self.tmpdir()
        config_dir = Path(root) / "config"
        config_dir.mkdir()
        meta_path = config_dir / "app.yaml"
        meta_path.write_text("processes:\n  - java\nversion: 1.0.0\n", encoding="utf-8")

        self.assertEqual(write_process_names(root, "  "), [])
        self.assertEqual(meta_path.read_text(encoding="utf-8"),
                         "processes:\n  - java\nversion: 1.0.0\n")

    def test_write_process_names_updates_processes_and_keeps_other_keys(self):
        root = self.tmpdir()
        config_dir = Path(root) / "config"
        config_dir.mkdir()
        (config_dir / "app.yaml").write_text(
            "name: old\nversion: 1.0.0\ncustom_key: keep-me\n", encoding="utf-8"
        )

        names = write_process_names(root, "java, main.bin")
        self.assertEqual(names, ["java", "main.bin"])
        meta = yaml.safe_load((config_dir / "app.yaml").read_text(encoding="utf-8"))
        self.assertEqual(meta["processes"], ["java", "main.bin"])
        self.assertEqual(meta["version"], "1.0.0")
        self.assertEqual(meta["custom_key"], "keep-me")
        self.assertEqual(read_process_names(root), ["java", "main.bin"])

    def test_write_process_names_rejects_invalid_name(self):
        root = self.tmpdir()
        with self.assertRaises(InstallScriptError):
            write_process_names(root, ["bad/name"])

    def test_app_name_without_version_keeps_type_tag(self):
        self.assertEqual(
            download_task_module._app_name_without_version("ruoyi.YYJCRJ.XNJ.3.9.3"),
            "ruoyi.YYJCRJ.XNJ",
        )
        self.assertEqual(
            download_task_module._app_name_without_version("ruoyi_YYJCRJ_XNJ_v3.9.3"),
            "ruoyi_YYJCRJ_XNJ",
        )
        self.assertEqual(
            download_task_module._app_name_without_version("app.2024"),
            "app.2024",
        )

    def test_find_app_dirs_flat_uses_inner_version_dir(self):
        from api.routes import version as version_module

        root = self.tmpdir()
        outer = Path(root) / "demo.YYJCRJ.XNJ.1.0.0"
        inner = outer / "1.0.0"
        (inner / "config").mkdir(parents=True)
        (inner / "config" / "app.yaml").write_text("softwareId: '9001'\n", encoding="utf-8")

        result = version_module._find_app_dirs(root, "", "demo.YYJCRJ.XNJ")
        self.assertEqual(result.get("1.0.0"), str(inner))
        self.assertEqual(version_module._read_app_id(result["1.0.0"]), "9001")

if __name__ == "__main__":
    unittest.main()
