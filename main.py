import sys
import os

# 在所有其他 import 之前初始化日志，确保任何阶段的错误都能被记录
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from utils.logger import setup_logger
setup_logger()
from utils.logger import logger
logger.info("=== Agent 启动 ===")

import json
import signal
import threading
import time
import traceback
import atexit

from core.heartbeat import heartbeat_loop
from core.host_resource import host_resource_loop
# [临时禁用] K8s / Helm 相关初始化与同步
# from core.helm import init_kubeconfig, sync_helm_list, install_packaged_kubeconfig
from core.register import register_agent
from core.task_utils import task_loop
# [临时禁用] K8s 任务循环
# from core.k8s_agent import k8s_task_loop
# 进程采集与服务告警已启用；Nacos 注册/心跳继续保持禁用
from core.process import collect_and_upload
# from core.nacos.nacos_register import get_nacos_register
# from core.nacos.nacos_heartbeat import get_nacos_heartbeat
# from core.nacos.k8s_nacos_register import k8s_nacos_register_loop
# from core.nacos.k8s_nacos_heartbeat import k8s_nacos_heartbeat_loop
from utils.redis_client import init_redis


def _shutdown_signal(signum, frame):
    logger.info(f"收到退出信号 {signum}，正在退出...")
    raise SystemExit(0)


def start_api_in_thread():
    """
    使用独立线程启动 FastAPI 服务
    """
    def _run_server():
        try:
            import uvicorn
            from utils.config_loader import load_config
            from api.app import app

            config = load_config()
            server_config = config.get('server', {}).get('fastapi', {})

            host = server_config.get('host', '0.0.0.0')
            port = server_config.get('port', 8000)
            workers = server_config.get('workers', 1)

            # host 为特定 IP 时，绑定 0.0.0.0 + 中间件做 IP 白名单
            if host not in ("0.0.0.0", ""):
                app.state.allowed_host = host
                bind_host = "0.0.0.0"
                logger.info(f"API 访问控制: 仅允许 127.0.0.1, {host}")
            else:
                app.state.allowed_host = None
                bind_host = host

            logger.info(f"API 地址: http://{host}:{port}")
            logger.info(f"Swagger:  http://{host}:{port}/docs")
            logger.info(f"Worker 进程数: {workers}")

            # 注意：FastAPI 在独立线程中启动，必须禁用 uvicorn 的 signal handler
            # （signal 只能在主线程注册，否则抛 "signal only works in main thread of the main interpreter"）
            # 且线程内无法 spawn 多进程，只能使用单 worker
            uvicorn_config = uvicorn.Config(
                "api.app:app",
                host=bind_host,
                port=port,
                workers=1,
                log_level="info",
            )
            server = uvicorn.Server(uvicorn_config)
            server.install_signal_handlers = lambda: None  # 禁用信号处理
            server.run()
        except Exception as e:
            logger.error(f"FastAPI 服务线程异常: {e}")
            traceback.print_exc()


    api_thread = threading.Thread(target=_run_server, daemon=True)
    api_thread.start()
    return api_thread


def _acquire_singleton_lock() -> bool:
    """同一台机器只允许一个 Agent 实例（不论 root 还是普通账号启动）。

    ★ 背景：同一 IP 被不同账号各起一个 Agent 时，两个进程抢同一个 FastAPI 端口、
      抢同一份缓存/运行区，平台侧还会看到这台机器在账号间反复横跳（C 舱显示两个节点）。
      抢不到端口的那个进程若不退出，守护脚本会每 10 秒拉起一个，几分钟堆出几十个进程。
    实现：flock 排他锁 —— 锁随进程退出自动释放，不会像 pid 文件那样残留假 PID 导致误判。
    锁文件放 /tmp，是为了让不同账号都能创建/打开它。
    """
    import os
    import sys
    try:
        import fcntl
    except ImportError:
        return False  # Windows 等无 fcntl 的平台跳过

    lock_path = os.environ.get("AGENT_LOCK_FILE", "/tmp/.agent_singleton.lock")
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o666)
        try:
            os.chmod(lock_path, 0o666)
        except Exception:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            holder = ""
            try:
                with open(lock_path, "r") as f:
                    holder = f.read().strip()
            except Exception:
                pass
            logger.error("=" * 60)
            logger.error("本机已有 Agent 在运行，本次启动退出（同一台机器只允许一个 Agent）")
            if holder:
                logger.error(f"  占用者: {holder}")
            logger.error("  如确需换账号运行，请先停掉旧的：")
            logger.error("    普通账号: ./stop_agent.sh")
            logger.error("    旧进程属于 root 时: sudo pkill -x main.bin")
            logger.error("=" * 60)
            sys.exit(2)
        try:
            os.ftruncate(fd, 0)
            os.write(fd, ("pid=%s user=%s\n" % (
                os.getpid(), os.environ.get("USER") or os.environ.get("LOGNAME") or os.getuid()
            )).encode())
        except Exception:
            pass
        return True
    except Exception as e:
        logger.warning(f"单实例锁初始化失败（忽略，继续启动）: {e}")
        return False


def main():
    try:
        signal.signal(signal.SIGTERM, _shutdown_signal)
        signal.signal(signal.SIGINT, _shutdown_signal)
        # ★ 单实例：抢不到锁直接退出，避免同一台机器被不同账号拉出多个 Agent
        _acquire_singleton_lock()

        logger.info("=" * 50)
        logger.info("Agent 系统启动中...")
        logger.info("=" * 50)

        # ========== [临时禁用] 安装随包发布的 kubeconfig（K8s/Helm） ==========
        # Harbor 节点通常是独立一台机、没装 K8s，默认没有 /etc/kubernetes/admin.conf，
        # 会导致容器部署直接失败（报 k8s.download 目录不存在）。
        # 打包时已把平台那份 kubeconfig 带进包内（kubeconfig.yaml），这里按配置放到位。
        # try:
        #     if install_packaged_kubeconfig():
        #         logger.info("kubeconfig 已就位")
        #     else:
        #         logger.warning("kubeconfig 未就位（容器部署可能失败）")
        # except Exception as e:
        #     logger.error(f"安装 kubeconfig 异常（不影响其它功能）: {e}")

        # ========== 启动 FastAPI API 服务 ==========
        logger.info("启动 FastAPI 管理接口...")
        api_thread = start_api_in_thread()

        time.sleep(3)
        logger.info("FastAPI 服务状态: 线程运行中")

        # ========== 连接 Redis（带重试） ==========
        logger.info("连接 Redis...")
        from utils.config_loader import load_config
        _cfg = load_config()
        _retry_cfg = _cfg.get('agent', {}).get('retry', {})
        _max_retry = _retry_cfg.get('count', 5)
        _retry_interval = _retry_cfg.get('interval', 3)

        for attempt in range(1, _max_retry + 1):
            try:
                init_redis()
                break
            except Exception as e:
                logger.warning(f"Redis 连接失败（第 {attempt}/{_max_retry} 次）: {e}")
                if attempt < _max_retry:
                    logger.info(f"{_retry_interval} 秒后重试...")
                    time.sleep(_retry_interval)
                else:
                    logger.error(f"Redis 连接失败，已达最大重试次数 {_max_retry}，Agent 退出")
                    return

        # ========== 注册阶段 ==========
        logger.info("开始注册节点信息...")
        data = register_agent()

        if not data:
            logger.error("注册失败，Agent 退出运行")
            return

        try:
            response = json.loads(data)
        except json.JSONDecodeError as e:
            logger.error(f"注册响应 JSON 解析失败: {e}, 原始数据: {data[:500]}")
            return

        # 兼容两种返回格式: {"code": 200, "data": "xxx"} 或 {"data": "xxx"}
        agent_id = response.get("data")
        if not agent_id:
            logger.error(f"注册响应中缺少 'data' 字段, 完整响应: {response}")
            return

        logger.info(f"注册/上线成功, ID: {agent_id}")

        # ========== 心跳线程 ==========
        logger.info("启动心跳线程...")
        hb_thread = threading.Thread(target=heartbeat_loop, kwargs={"agent_id": agent_id}, daemon=True)
        hb_thread.start()

        # ========== 宿主资源采集线程（独立采集，写 Redis agent:metrics:{agent_id}） ==========
        # 与"进程采集"同一套路：采集器独立跑、独立键、独立 TTL；
        # 不再把资源数据塞进心跳（心跳只在 timer==0 时采、首次注册还不带，会让抽屉前 15 秒下半截空白）
        logger.info("启动宿主资源采集线程...")
        host_resource_thread = threading.Thread(
            target=host_resource_loop, kwargs={"agent_id": agent_id}, name="HostResource", daemon=True
        )
        host_resource_thread.start()

        # ========== TCP 连接快照线程（服务上下游调用关系的数据源） ==========
        # Nacos 只有注册表、没有调用关系，这里把本机 ESTABLISHED 连接上报给平台，
        # 平台再按 ip:port 对回服务名。采集失败不影响主流程。
        try:
            _tcp_cfg = ((_cfg.get("agent") or {}).get("tcp_collect") or {})
            if _tcp_cfg.get("enabled", True):
                from core.net.tcp_snapshot import tcp_snapshot_loop
                _tcp_iv = int(_tcp_cfg.get("interval", 15) or 15)
                tcp_thread = threading.Thread(
                    target=tcp_snapshot_loop, kwargs={"interval": _tcp_iv},
                    name="TcpSnapshot", daemon=True
                )
                tcp_thread.start()
                logger.info(f"启动 TCP 连接快照线程，间隔 {_tcp_iv} 秒")
        except Exception as e:
            logger.warning(f"TCP 连接快照线程启动失败: {e}")

        # ========== 读取任务开关类型（仅支持复合类型） ==========
        _types_raw = (_cfg.get("server", {}) or {}).get("type", "") or ""
        _ENABLED_TYPES = set(t.strip().upper() for t in _types_raw.split(",") if t.strip())
        logger.info(f"启用的任务类型: {_ENABLED_TYPES}")

        # ========== 任务处理线程（始终启用，从 Redis 拉取任务） ==========
        # 传入启用的类型，用于过滤显控台（DISPLAY_CONSOLE）/插件（PLUGIN）任务
        logger.info("启动任务处理线程...")
        task_thread = threading.Thread(
            target=task_loop, kwargs={"timeout": 10, "enabled_types": _ENABLED_TYPES}, daemon=True
        )
        task_thread.start()

        # ========== 任务线程看护（★2026-11-09 第九轮 D1） ==========
        # 现场出现 Redis 抖动后任务线程静默退出，之后所有任务永远「执行中」。
        # task_loop 内部已兜底，这里再做一层：线程一旦不在，30 秒内自动拉起。
        def _task_thread_watchdog():
            nonlocal task_thread
            while True:
                time.sleep(30)
                try:
                    if not task_thread.is_alive():
                        logger.error("任务处理线程已退出，正在自动重启...")
                        task_thread = threading.Thread(
                            target=task_loop,
                            kwargs={"timeout": 10, "enabled_types": _ENABLED_TYPES},
                            daemon=True,
                        )
                        task_thread.start()
                        logger.info("任务处理线程已重新启动")
                except Exception as e:
                    logger.warning(f"任务线程看护异常: {e}")

        threading.Thread(target=_task_thread_watchdog, daemon=True).start()

        # ========== 节点资源采集线程（始终启用，写入 {server.apps}/node/runtime/resources.txt） ==========
        logger.info("启动节点资源采集线程...")
        def _node_resource_loop():
            """每 10 秒采集节点 CPU/内存/IO 资源"""
            from core.alarm.node_alarm import collect_and_write_node_resources
            while True:
                try:
                    collect_and_write_node_resources()
                except Exception as e:
                    logger.warning(f"节点资源采集异常: {e}")
                time.sleep(10)

        node_resource_thread = threading.Thread(target=_node_resource_loop, name="NodeResource", daemon=True)
        node_resource_thread.start()

        # ========== 节点告警检测线程（始终启用，Redis key: alarm:node:{ip}） ==========
        logger.info("启动节点告警检测线程...")
        def _node_alarm_loop():
            """每 30 秒检测节点资源是否超过阈值"""
            from core.alarm.node_alarm import check_and_report_node_alarms
            while True:
                try:
                    result = check_and_report_node_alarms()
                    if result:
                        logger.warning(f"节点告警检测完成: 触发 {len(result)} 条告警")
                        for r in result:
                            logger.warning(f"  节点告警: type={r['type']}, value={r['value']}, threshold={r['threshold']}")
                    else:
                        logger.info("节点告警检测完成: 无告警")
                except Exception as e:
                    logger.warning(f"节点告警检测异常: {e}")
                time.sleep(30)

        node_alarm_thread = threading.Thread(target=_node_alarm_loop, name="NodeAlarm", daemon=True)
        node_alarm_thread.start()

        # ========== Agent 内置 Loki 日志采集（替代 promtail） ==========
        _log_cfg = _cfg.get("log_collect", {})
        _log_mode = str(_log_cfg.get("mode", "agent") or "agent").lower()
        if _log_cfg.get("enabled", False) and _log_mode == "promtail":
            # 回滚兼容：显式配置 mode=promtail 时才启动旧采集器
            logger.info("启动 promtail 日志采集（兼容模式）...")
            from core.promtail import start_promtail, promtail_loop
            if start_promtail():
                logger.info("promtail 启动成功")
            else:
                logger.warning("promtail 启动失败，守护线程将自动重试")
            promtail_thread = threading.Thread(
                target=promtail_loop, kwargs={"interval": 30}, name="PromtailGuard", daemon=True
            )
            promtail_thread.start()
        elif _log_cfg.get("enabled", False):
            from core.log_collect import start_log_collector, stop_log_collector
            start_log_collector()
            atexit.register(stop_log_collector)

        # ========== K8s 容器告警检测（CONTAINER 使用） ==========
        def _k8s_alarm_loop():
            """每 30 秒遍历 kubernetes 目录，kubectl top 采集 Pod 资源，匹配阈值并上报告警"""
            from core.alarm.k8s_alarm import check_and_report_k8s_alarms
            while True:
                try:
                    result = check_and_report_k8s_alarms()
                    if result:
                        logger.warning(f"K8s 告警检测完成: 触发 {len(result)} 条告警")
                        for r in result:
                            logger.warning(f"  K8s告警: type={r['type']}, pod={r['pod']}, "
                                           f"ns={r['namespace']}, value={r['value']}, threshold={r['threshold']}")
                    else:
                        logger.debug("K8s 告警检测完成: 无告警")
                except Exception as e:
                    logger.warning(f"K8s 告警检测异常: {e}")
                time.sleep(30)

        # ========== 进程监控服务（进程上报 + Nacos 注册/心跳 + 进程资源告警） ==========
        # VIRTUAL_MACHINE 与 DISPLAY_CONSOLE 共用，任一类型启用即启动一份
        def _start_process_monitor_services(include_nacos: bool = False):
            """启动进程上报、进程资源告警线程；Nacos 按需启用（默认关闭）"""
            def _process_report_loop():
                """按配置周期采集进程信息并上传到 Redis"""
                _agent_cfg = _cfg.get('agent', {}) or {}
                _process_cfg = _agent_cfg.get('process', {}) or {}
                _report_interval = max(1, int(_process_cfg.get('upload', _cfg.get('upload_interval', 10)) or 10))
                while True:
                    t0 = time.time()
                    try:
                        collect_and_upload(expire=300)
                        logger.debug("进程信息已上报至 Redis")
                    except Exception as e:
                        logger.warning(f"进程信息上报异常: {e}")
                    elapsed = time.time() - t0
                    if elapsed > _report_interval:
                        logger.warning(
                            "[进程上报] ⚠ 单轮耗时 %.1fs 超过间隔 %ds, 跳过等待直接进入下一轮",
                            elapsed, _report_interval
                        )
                        # 不 sleep，直接下一轮
                    else:
                        time.sleep(max(1, _report_interval - elapsed))

            logger.info("启动进程信息上报线程（每 10 秒）...")
            report_thread = threading.Thread(target=_process_report_loop, daemon=True)
            report_thread.start()

            def _runtime_state_clean_loop():
                """
                每 60 秒执行一次运行状态兜底校验。

                主链路由进程上报线程负责（采集时会顺带清理死 pid）；
                本线程作为兜底：若上报线程异常/卡住，仍能纠正
                state/config.yaml 中「runtime=true 但进程已退出」的错误状态。
                """
                from core.process import clean_dead_runtimes

                _clean_interval = 60
                while True:
                    try:
                        result = clean_dead_runtimes()
                        if result.get("corrected", 0) > 0:
                            logger.info(
                                "运行状态兜底纠正完成: 检查=%d 纠正=%d",
                                result.get("checked", 0), result.get("corrected", 0)
                            )
                        for err in result.get("errors", [])[:3]:
                            logger.warning(f"  兜底纠正异常: {err}")
                    except Exception as e:
                        logger.warning(f"运行状态兜底检查异常: {e}")
                    time.sleep(_clean_interval)

            logger.info("启动运行状态兜底校验线程（每 60 秒）...")
            clean_thread = threading.Thread(target=_runtime_state_clean_loop, daemon=True)
            clean_thread.start()

            def _nacos_register_loop():
                """每 30 秒执行 Nacos 服务发现并注册"""
                register = get_nacos_register()
                while True:
                    try:
                        result = register.register_all()
                        if result.get("failed", 0) > 0:
                            logger.warning(f"Nacos 注册完成: 服务数={result.get('total', 0)}, "
                                           f"成功={result.get('successful', 0)}, "
                                           f"失败={result['failed']}")
                            for err in result.get("errors", []):
                                logger.warning(f"  Nacos 注册异常: {err.get('folder')} -> {err.get('error')}")
                        else:
                            logger.debug(f"Nacos 注册完成: 服务数={result.get('total', 0)}, "
                                         f"成功={result.get('successful', 0)}")
                    except Exception as e:
                        logger.warning(f"Nacos 注册循环异常: {e}")
                    time.sleep(30)

            logger.info("启动 Nacos 服务注册线程（每 30 秒）...")
            nacos_reg_thread = threading.Thread(target=_nacos_register_loop, daemon=True)
            nacos_reg_thread.start()

            def _nacos_heartbeat_loop():
                """每 10 秒执行 Nacos 心跳发送"""
                heartbeat = get_nacos_heartbeat()
                while True:
                    try:
                        result = heartbeat.discover_and_heartbeat()
                        if result is None:
                            logger.warning("Nacos 心跳调用失败，返回 null")
                        elif result.get("heartbeat", {}).get("failed", 0) > 0:
                            logger.warning(f"Nacos 心跳完成: 服务数={result.get('service_count', 0)}, "
                                           f"成功={result['heartbeat'].get('successful', 0)}, "
                                           f"跳过={result['heartbeat'].get('skipped', 0)}, "
                                           f"失败={result['heartbeat']['failed']}")
                            for err in result['heartbeat'].get('errors', []):
                                logger.warning(f"  Nacos 心跳异常: {err.get('folder')} -> {err.get('error')}")
                        else:
                            logger.debug(f"Nacos 心跳完成: 服务数={result.get('service_count', 0)}, "
                                         f"成功={result['heartbeat'].get('successful', 0)}")
                    except Exception as e:
                        logger.warning(f"Nacos 心跳循环异常: {e}")
                    time.sleep(10)

            logger.info("启动 Nacos 心跳线程（每 10 秒）...")
            nacos_hb_thread = threading.Thread(target=_nacos_heartbeat_loop, daemon=True)
            nacos_hb_thread.start()

            def _alarm_loop():
                """每 30 秒遍历服务目录，采集进程资源，匹配阈值并上报告警"""
                from core.alarm.alarm import check_and_report_alarms
                while True:
                    try:
                        result = check_and_report_alarms()
                        if result:
                            logger.warning(f"告警检测完成: 触发 {len(result)} 条告警")
                            for r in result:
                                logger.warning(f"  告警: type={r['type']}, pid={r['pid']}, "
                                               f"value={r['value']}, service={r['service_name']}")
                        else:
                            logger.debug("告警检测完成: 无告警")
                    except Exception as e:
                        logger.warning(f"告警检测异常: {e}")
                    time.sleep(30)

            logger.info("启动告警检测线程（每 30 秒）...")
            alarm_thread = threading.Thread(target=_alarm_loop, daemon=True)
            alarm_thread.start()

        def _start_process_alarm_services():
            """只启动进程上报 + 运行状态清理 + 服务告警，不启动 Nacos。"""
            def _process_report_loop():
                _agent_cfg = _cfg.get('agent', {}) or {}
                _process_cfg = _agent_cfg.get('process', {}) or {}
                _report_interval = max(1, int(_process_cfg.get('upload', _cfg.get('upload_interval', 10)) or 10))
                while True:
                    t0 = time.time()
                    try:
                        collect_and_upload(expire=300)
                        logger.debug("进程信息已上报至 Redis")
                    except Exception as e:
                        logger.warning(f"进程信息上报异常: {e}")
                    elapsed = time.time() - t0
                    time.sleep(max(1, _report_interval - elapsed))

            def _runtime_state_clean_loop():
                from core.process import clean_dead_runtimes
                while True:
                    try:
                        clean_dead_runtimes()
                    except Exception as e:
                        logger.warning(f"运行状态兜底检查异常: {e}")
                    time.sleep(60)

            def _alarm_loop():
                from core.alarm.alarm import check_and_report_alarms
                while True:
                    try:
                        result = check_and_report_alarms()
                        if result:
                            logger.warning(f"告警检测完成: 触发 {len(result)} 条告警")
                        else:
                            logger.debug("告警检测完成: 无告警")
                    except Exception as e:
                        logger.warning(f"告警检测异常: {e}")
                    time.sleep(30)

            logger.info("启动进程信息上报线程（每 10 秒）...")
            threading.Thread(target=_process_report_loop, daemon=True).start()
            logger.info("启动运行状态兜底校验线程（每 60 秒）...")
            threading.Thread(target=_runtime_state_clean_loop, daemon=True).start()
            logger.info("启动告警检测线程（每 30 秒）...")
            threading.Thread(target=_alarm_loop, daemon=True).start()

        # ========== VIRTUAL_MACHINE / DISPLAY_CONSOLE：进程上报 + 服务告警 ==========
        # 两个类型共用一份进程采集服务；Nacos 注册/心跳保持禁用。
        if "VIRTUAL_MACHINE" in _ENABLED_TYPES or "DISPLAY_CONSOLE" in _ENABLED_TYPES:
            _start_process_alarm_services()

        # ========== DISPLAY_CONSOLE：显控台进程巡检（每 10 秒写入 PID 文件） ==========
        # [临时禁用] 显控台进程巡检（xkt 任务本身仍保留）
        # if "DISPLAY_CONSOLE" in _ENABLED_TYPES:
        if False:
            from core.xkt.process_check import xkt_check_loop

            logger.info("启动显控台进程巡检线程（每 10 秒）...")
            xkt_check_thread = threading.Thread(
                target=xkt_check_loop, kwargs={"interval": 10}, daemon=True
            )
            xkt_check_thread.start()

            # 说明：显控台资源巡检（xkt_resource_monitor_loop）已按要求移除，不再启动。

        # ========== HARBOR：检测本机 Harbor 仓库 + Helm 同步 ==========
        # [临时禁用] HARBOR 节点类型已下线
        # if "HARBOR" in _ENABLED_TYPES:
        if False:
            # 检测本机 Harbor 仓库是否运行（检查配置端口是否监听）
            def _check_harbor_running() -> bool:
                import socket as _socket
                try:
                    from api.utils.harbor_util import get_harbor_connection_info
                    harbor_info = get_harbor_connection_info(require_auth=False)
                    port_str = harbor_info.get("port_str", "")
                    if not port_str:
                        logger.error("Harbor 端口未配置，无法检测 Harbor 仓库")
                        return False
                    port = int(port_str)
                    sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
                    sock.settimeout(3)
                    try:
                        result = sock.connect_ex(("127.0.0.1", port))
                        return result == 0
                    finally:
                        sock.close()
                except Exception as e:
                    logger.error(f"检测 Harbor 仓库异常: {e}")
                    return False

            # 说明：以前这里检测不到 Harbor 会直接 return（Agent 整体退出），
            # 结果是「节点没装 Harbor → Agent 退出 → 平台推的安装任务永远没人消费」死锁。
            # 现改为：未安装时只告警并跳过 Helm 同步，Agent 继续运行并等待安装任务；
            # 等平台安装完成、Harbor 起来后，同步线程会自行生效（下方循环内重试）。
            _harbor_ready = _check_harbor_running()
            if not _harbor_ready:
                logger.warning(
                    "没有检测到 harbor 仓库，HARBOR 上报功能暂不可用；"
                    "Agent 继续运行，等待平台下发 Harbor 安装任务"
                )

            def _helm_sync_loop():
                """每 30 秒同步 Helm release 列表到 Redis"""
                init_kubeconfig()
                while True:
                    try:
                        releases = sync_helm_list()
                        if releases:
                            logger.debug(f"Helm 列表同步完成: {len(releases)} 条 release")
                    except Exception as e:
                        logger.warning(f"Helm 列表同步异常: {e}")
                    time.sleep(30)

            logger.info("启动 Helm release 同步线程（每 30 秒）...")
            helm_thread = threading.Thread(target=_helm_sync_loop, daemon=True)
            helm_thread.start()

            # 启动 K8s 任务循环，用于接收 Harbor/Helm 安装与卸载任务。
            # 必要：这些任务走 Redis 队列 agent:k8s:{ip}，只有该循环在跑才能消费。
            #
            # ⚠️ 去重：HARBOR 与 KUBERNETES 共用同一个队列，若两个类型都启用，
            # 下面 KUBERNETES 段还会再启一个循环 → 两个消费者抢同一队列，
            # 任务可能被错误的一方取走。故此处仅在「未启用 KUBERNETES」时启动，
            # 由 KUBERNETES 段那一个循环统一消费（它同样能处理 harbor 任务）。
            if "KUBERNETES" not in _ENABLED_TYPES:
                from core.k8s_agent import k8s_task_loop as _harbor_task_loop
                logger.info("启动 Harbor 任务处理线程（安装/卸载）...")
                threading.Thread(
                    target=_harbor_task_loop, kwargs={"timeout": 10}, daemon=True
                ).start()
            else:
                logger.info("KUBERNETES 已启用，Harbor 任务将由 K8s 任务循环统一处理")

        # ========== KUBERNETES：K8s 任务处理 ==========
        # [临时禁用] KUBERNETES 节点类型已下线
        # if "KUBERNETES" in _ENABLED_TYPES:
        if False:
            logger.info("启动 K8s 任务处理线程...")
            k8s_thread = threading.Thread(target=k8s_task_loop, kwargs={"timeout": 10}, daemon=True)
            k8s_thread.start()

        # ========== CONTAINER：K8s 容器 Nacos 注册 + 心跳 + 告警 ==========
        # [临时禁用] CONTAINER 节点类型已下线
        # if "CONTAINER" in _ENABLED_TYPES:
        if False:
            logger.info("启动 K8s 容器 Nacos 注册线程（每 30 秒）...")
            k8s_nacos_thread = threading.Thread(
                target=k8s_nacos_register_loop, kwargs={"interval": 30}, daemon=True,
            )
            k8s_nacos_thread.start()

            logger.info("启动 K8s 容器 Nacos 心跳线程（每 10 秒）...")
            k8s_nacos_hb_thread = threading.Thread(
                target=k8s_nacos_heartbeat_loop, kwargs={"interval": 10}, daemon=True,
            )
            k8s_nacos_hb_thread.start()

            logger.info("启动 K8s 容器告警检测线程（每 30 秒）...")
            k8s_alarm_thread = threading.Thread(target=_k8s_alarm_loop, daemon=True)
            k8s_alarm_thread.start()

        logger.info("=" * 50)
        logger.info("Agent 系统启动完成")
        logger.info("=" * 50)
        logger.info(f"  启用的类型: {_ENABLED_TYPES}")
        logger.info(f"  FastAPI API 服务（始终启用）")
        logger.info(f"  心跳上报（始终启用）")
        logger.info(f"  任务处理（始终启用）")
        # [临时禁用] Nacos / 进程监控 / K8s-Helm / 插件的启动日志
        # if "VIRTUAL_MACHINE" in _ENABLED_TYPES or "DISPLAY_CONSOLE" in _ENABLED_TYPES:
        #     logger.info(f"  进程信息上报（每 10 秒）")
        #     logger.info(f"  Nacos 服务注册（每 30 秒）")
        #     logger.info(f"  Nacos 心跳发送（每 10 秒）")
        #     logger.info(f"  进程资源告警（每 30 秒）")
        # if "HARBOR" in _ENABLED_TYPES:
        #     logger.info(f"  Helm release 同步（每 30 秒）")
        # if "KUBERNETES" in _ENABLED_TYPES:
        #     logger.info(f"  K8s 任务处理")
        # if "CONTAINER" in _ENABLED_TYPES:
        #     logger.info(f"  K8s 容器 Nacos 注册（每 30 秒）")
        #     logger.info(f"  K8s 容器 Nacos 心跳（每 10 秒）")
        #     logger.info(f"  K8s 容器资源告警（每 30 秒）")
        if "DISPLAY_CONSOLE" in _ENABLED_TYPES:
            logger.info(f"  显控台任务处理（xkt_*，仅本类型节点执行）")
        # [临时禁用] PLUGIN 节点类型已下线
        # if "PLUGIN" in _ENABLED_TYPES:
        #     logger.info(f"  插件任务处理（plugin_*，仅本类型节点执行）")
        logger.info(f"  Agent ID: {agent_id}")
        logger.info("=" * 50)

        # ========== 主线程保持存活 ==========
        while True:
            time.sleep(60)

    except KeyboardInterrupt:
        logger.info("收到退出信号，正在安全关闭所有服务...")

    except Exception as e:
        logger.error(f"Agent 系统启动失败: {e}", exc_info=True)

    finally:
        try:
            from core.log_collect import stop_log_collector
            stop_log_collector()
        except Exception:
            pass



if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--xkt-check":
        # 手动测试显控台进程巡检
        from core.xkt.process_check import check_all_xkt_services
        logger.info("=== 手动运行显控台进程巡检 ===")
        results = check_all_xkt_services()
        if results:
            for r in results:
                status = "运行中" if r["running"] else "已停止"
                logger.info(f"  [{status}] 服务={r['service_name']}, 进程={r['process_name']}, PID={r['pids']}")
        else:
            logger.info("  未发现 xkt 服务")
        logger.info("=== 巡检结束 ===")
    else:
        main()
