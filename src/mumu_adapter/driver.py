#   AUTO-MAS: A Multi-Script, Multi-Config Management and Automation Software
#   Copyright © 2025 MoeSnowyFox
#   Copyright © 2025-2026 AUTO-MAS Team
#   This file is part of AUTO-MAS.
#   AUTO-MAS is free software: you can redistribute it and/or modify
#   it under the terms of the GNU Affero General Public License as
#   published by the Free Software Foundation, either version 3 of
#   the License, or (at your option) any later version.
#   AUTO-MAS is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty
#   of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See
#   the GNU Affero General Public License for more details.
#   You should have received a copy of the GNU Affero General Public License
#   along with AUTO-MAS. If not, see <https://www.gnu.org/licenses/>.
#   Contact: DLmaster_361@163.com
import asyncio
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psutil
from auto_mas_core.devices import (
    DeviceBase,
    DeviceInfo,
    DeviceStatus,
    EmulatorRuntimePolicy,
)
from auto_mas_core.services import run_in_worker, wait_until_settled
from auto_mas_core.utils import IS_WINDOWS, ProcessResult, ProcessRunner, get_logger
from auto_mas_core.utils import integrity as platform_integrity
from auto_mas_core.utils import window as platform_window

from . import process as tools
from .diagnostics import MuMuCommandError, mumu_error_code, operation_detail
from .installation import InstallationConfig as EmulatorConfig

logger = get_logger("MuMu模拟器管理")

MUMU_FORCE_KILL_KEYWORDS = (
    "mumunxdevice",
    "mumunxmain",
    "mumuvmmheadless",
)
# 强力清理后等进程真正退出的上限（秒），kill 是异步的，发完信号不等于已经没了
MUMU_FORCE_KILL_WAIT_SECONDS = 10
# 关闭后离线要连续保持多久才算关完（秒）。实测 MuMu 6.8：shutdown 后 info 先报一次离线
# （info_source=local），紧接着的一次偶尔又回关机前的旧快照报在线（pid 已退出），
# 之后才稳定离线；这时立刻重开会把旧快照当成「已在线」，跳过启动
MUMU_CLOSE_SETTLE_SECONDS = 2
MUMU_STORE_PACKAGE = "com.mumu.store"
MUMU_STORE_OVERLAY_APP_OP = "SYSTEM_ALERT_WINDOW"
# MuMu 6.8.8 主进程连不上时 control launch 的返回码
MUMU_MAINNX_ERRCODE = -503
# 见到 -503 且安装目录带低完整性标签时附在异常里的修复办法。标签来自旧版安装器，
# 6.8.8 只在原目录上升级就会继承，光看 -503 无法自证，所以提示要带上判断依据和命令。
MUMU_LOW_INTEGRITY_HINT = (
    "。检测到 MuMu 安装目录带有低完整性标签（{root}），"
    "MuMuNxMain.exe 会以低完整性级别启动并立即退出，因此返回 {errcode}。"
    "请先彻底退出 MuMu，再用管理员权限执行下面这条命令后重试：\n"
    'icacls "{root}" /setintegritylevel "(OI)(CI)M"'
)

# #1506 的正常前台查询约 0.2–0.35 秒，5 秒留出十倍以上余量，避免复用开机级等待。
MUMU_FOREGROUND_QUERY_TIMEOUT = 5.0
# 原有两轮各 6 次、间隔 1 秒；正常查询两轮约 13 秒。30 秒给补启动和偶发慢查询
# 留余量，同时限制持续挂起的总等待；不包含应用状态查询、首次启动和开机等待。
MUMU_FOREGROUND_BUDGET = 30.0
# 设置写命令独立限时，取消时最多等待本次写入及进程清理。
MUMU_SETTINGS_WRITE_TIMEOUT = 30


@dataclass(frozen=True)
class ShutdownReport:
    outcome: str
    observed_at: float


def _low_integrity_hint(emulator_path: Path, stdout: str) -> str:
    """-503 且安装目录带 Low 完整性标签时返回修复提示，其余情况返回空串。

    计划任务把后端提到 High 后，control launch 拉起的子进程完整性级别取父令牌与
    映像文件中的较低者；安装目录被老安装器标成 Low 时 min(High, Low) 落到 Low，
    主进程会立即终止，MuMuManager 重试满 25 轮后报 -503。检测失败一律不提示，
    免得把无关错误也归到标签上。
    """

    if not IS_WINDOWS or mumu_error_code(stdout) != MUMU_MAINNX_ERRCODE:
        return ""
    try:
        level = platform_integrity.mandatory_label_rid(emulator_path)
    except Exception:  # 诊断自身出错时保持沉默，不能盖住原始错误
        return ""
    if level != platform_integrity.INTEGRITY_LOW:
        return ""
    # MuMuManager.exe 在 nx_main/shell 这类一层子目录里，再上一层就是安装根
    install_root = emulator_path.parent.parent
    target = install_root if install_root.is_dir() else emulator_path.parent
    logger.info(
        MUMU_LOW_INTEGRITY_HINT.format(root=target, errcode=MUMU_MAINNX_ERRCODE)
    )
    return "。MuMu 安装目录带有低完整性标签，请查看本地日志中的修复命令。"


class MumuManager(DeviceBase):
    """
    基于MuMuManager.exe的模拟器管理
    """

    def __init__(
        self, config: EmulatorConfig, *, runtime_policy: EmulatorRuntimePolicy
    ) -> None:
        emulator_path = config.Info.Path
        if emulator_path is None:
            raise FileNotFoundError("尚未配置 MuMu 管理程序")
        if not emulator_path.is_file():
            logger.debug(f"MuMu 管理程序不存在: {emulator_path}")
            raise FileNotFoundError("已配置的 MuMu 管理程序不存在或不是文件")

        if config.Info.Type != "mumu":
            raise ValueError("配置的模拟器类型不是mumu")

        self.config = config
        self.runtime_policy = runtime_policy

        self.emulator_path = emulator_path

        # {实例索引: 静音记录}，启动时跟随静音、关闭前还原
        self._audio_mute_states: dict[str, tools.AudioMuteRecord] = {}
        self._cli_version = "unknown"
        self.shutdown_reports: dict[str, ShutdownReport] = {}
        self._probe_failures: dict[str, str] = {}

    async def probe_cli_version(self) -> None:
        """为后续诊断缓存版本，探测从设备操作的等待链独立运行。"""
        try:
            result = await ProcessRunner.run_process(
                self.emulator_path,
                "version",
                timeout=1,
                deadline=time.monotonic() + 1,
                if_merge_std=True,
            )
        except Exception:
            return

        if result.returncode == 0:
            match = re.search(
                r'"version"\s*:\s*"([0-9]{1,6}(?:\.[0-9]{1,6}){1,4})"',
                result.stdout,
            )
            if match:
                self._cli_version = match[1]

    async def _run_cli(
        self, stage: str, *args: str, breakaway: bool = False, context: str = ""
    ) -> ProcessResult:
        writes_settings = args[:1] == ("setting",) and ("-val" in args or "-p" in args)
        timeout = self.config.Info.MaxWaitTime
        if writes_settings:
            timeout = min(timeout, MUMU_SETTINGS_WRITE_TIMEOUT)
        started_at = time.monotonic()
        try:
            command = ProcessRunner.run_process(
                self.emulator_path,
                *args,
                timeout=timeout,
                deadline=started_at + timeout if writes_settings else None,
                if_merge_std=True,
                breakaway=breakaway,
            )
            if writes_settings:
                # 保活、稳定模式、配置守卫和恢复共用此入口，写入结束前保留调用方的锁。
                result = await wait_until_settled(asyncio.create_task(command))
            else:
                result = await command
        except asyncio.CancelledError as error:
            # 宿主 wait_for 超时会把这次取消作为 TimeoutError 的原因。
            if not error.args:
                detail = operation_detail(
                    stage,
                    self._cli_version,
                    time.monotonic() - started_at,
                    timeout,
                )
                error.args = (f"MuMu 命令中断（{detail}{context}）",)
            raise
        except TimeoutError:
            detail = operation_detail(
                stage,
                self._cli_version,
                time.monotonic() - started_at,
                timeout,
            )
            raise TimeoutError(f"MuMu 命令超时（{detail}{context}）") from None
        except OSError as error:
            detail = operation_detail(
                stage,
                self._cli_version,
                time.monotonic() - started_at,
                timeout,
            )
            logger.debug(f"MuMu CLI 进程启动失败: {error}")
            raise MuMuCommandError(
                f"MuMu 命令无法执行（{detail}, errno={getattr(error, 'winerror', None) or error.errno}{context}）"
            ) from None
        if result.returncode == 0:
            return result
        elapsed = time.monotonic() - started_at
        code = mumu_error_code(result.stdout)
        failure = (
            f"returncode={result.returncode}, errcode={code}, "
            f"output={'present' if result.stdout.strip() else 'empty'}{context}"
        )
        detail = operation_detail(stage, self._cli_version, elapsed, timeout)
        hint = (
            _low_integrity_hint(self.emulator_path, result.stdout)
            if stage == "launch"
            else ""
        )
        logger.debug(f"MuMu CLI {stage}: {result.failure_detail()}")
        raise MuMuCommandError(f"MuMu 命令执行失败（{detail}, {failure}）{hint}")

    def _state_failure(
        self,
        idx: str,
        stage: str,
        status: DeviceStatus,
        started_at: float,
        diagnosis: str = "",
    ) -> MuMuCommandError:
        elapsed = time.monotonic() - started_at
        probe = self._probe_failures.get(idx, "ok")
        failure = f"status={status.name}, probe={probe}"
        detail = operation_detail(
            stage, self._cli_version, elapsed, self.config.Info.MaxWaitTime
        )
        return MuMuCommandError(f"MuMu 状态检查失败（{detail}, {failure}）{diagnosis}")

    def get_adb_path(self) -> Path | None:
        adb_path = self.emulator_path.parent / "adb.exe"
        return adb_path if adb_path.exists() else None

    async def _get_app_state(self, idx: str, package_name: str) -> str | None:
        started_at = time.monotonic()
        try:
            result = await ProcessRunner.run_process(
                self.emulator_path,
                "control",
                "-v",
                idx,
                "app",
                "info",
                "-pkg",
                package_name,
                timeout=self.config.Info.MaxWaitTime,
                if_merge_std=True,
                breakaway=True,
            )
        except Exception as e:
            logger.warning(
                f"获取 MuMu 应用状态失败: {e} - 用时: "
                f"{time.monotonic() - started_at:.3f}秒"
            )
            return None

        if result.returncode != 0:
            logger.warning(f"获取 MuMu 应用状态失败: {result.stdout.strip()}")
            return None

        try:
            data = self._decode_polluted_json(
                result.stdout,
                lambda v: isinstance(v, dict) and isinstance(v.get("state"), str),
            )
        except json.JSONDecodeError as e:
            logger.warning(
                f"解析 MuMu 应用状态失败: {e} - 用时: "
                f"{time.monotonic() - started_at:.3f}秒"
            )
            return None

        if not isinstance(data, dict) or not isinstance(data.get("state"), str):
            logger.warning(f"MuMu 应用状态返回异常: {result.stdout.strip()}")
            return None

        state = data["state"].strip().lower()
        logger.info(
            f"MuMu 应用状态: {idx} - {package_name} - {state} - 用时: "
            f"{time.monotonic() - started_at:.3f}秒"
        )
        return state

    @staticmethod
    def _is_app_foreground(data: str, package_name: str) -> bool:
        package_component = f"{package_name}/"
        foreground_markers = (
            "topResumedActivity=",
            "ResumedActivity:",
            "mResumedActivity:",
            "mCurrentFocus=",
        )
        return any(
            package_component in line
            and any(marker in line for marker in foreground_markers)
            for line in data.splitlines()
        )

    async def _wait_app_foreground(
        self, idx: str, package_name: str, *, deadline: float, phase: str
    ) -> bool:
        started_at = time.monotonic()
        attempts = 0
        logger.info(
            f"开始检查 MuMu 应用前台状态: {idx} - {package_name} - 阶段: {phase} - "
            f"单次上限: {MUMU_FOREGROUND_QUERY_TIMEOUT:.3f}秒 - "
            f"剩余预算: {max(0, deadline - started_at):.3f}秒"
        )
        for attempt in range(6):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            attempts = attempt + 1
            timeout = min(MUMU_FOREGROUND_QUERY_TIMEOUT, remaining)
            logger.info(
                f"MuMu 前台查询: {idx} - 阶段: {phase} - 第 {attempts}/6 次 - "
                f"单次预算: {timeout:.3f}秒 - 剩余预算: {remaining:.3f}秒"
            )
            try:
                result = await ProcessRunner.run_process(
                    self.emulator_path,
                    "adb",
                    "-v",
                    idx,
                    "shell",
                    "dumpsys",
                    "activity",
                    "activities",
                    timeout=timeout,
                    deadline=min(deadline, time.monotonic() + timeout),
                    if_merge_std=True,
                    breakaway=True,
                    kill_tree_on_cancel=True,
                )
            except asyncio.CancelledError:
                logger.info(
                    f"MuMu 前台查询已取消: {idx} - 阶段: {phase} - 第 {attempts}/6 次"
                )
                raise
            except TimeoutError:
                logger.warning(
                    f"MuMu 前台查询超时: {idx} - 阶段: {phase} - 第 {attempts}/6 次 - "
                    f"单次预算: {timeout:.3f}秒 - "
                    f"剩余预算: {max(0, deadline - time.monotonic()):.3f}秒"
                )
            except Exception as e:
                logger.warning(
                    f"MuMu 前台查询失败: {idx} - 阶段: {phase} - "
                    f"第 {attempts}/6 次 - {type(e).__name__}"
                )
            else:
                if result.returncode == 0 and self._is_app_foreground(
                    result.stdout, package_name
                ):
                    logger.info(
                        f"MuMu 应用已进入前台: {idx} - {package_name} - "
                        f"第 {attempt + 1}/6 次，用时: "
                        f"{time.monotonic() - started_at:.3f}秒"
                    )
                    return True
                logger.info(
                    f"MuMu 应用未进入前台({attempt + 1}/6): "
                    f"{idx} - {package_name} - returncode={result.returncode}"
                )

            if attempt < 5:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    await asyncio.sleep(min(1, remaining))
                except asyncio.CancelledError:
                    logger.info(f"MuMu 前台重试等待已取消: {idx} - 阶段: {phase}")
                    raise

        logger.warning(
            f"MuMu 应用前台检查未确认: {idx} - {package_name} - 阶段: {phase} - "
            f"已查询 {attempts}/6 次 - 剩余预算: "
            f"{max(0, deadline - time.monotonic()):.3f}秒 - 用时: "
            f"{time.monotonic() - started_at:.3f}秒"
        )
        return False

    async def _ensure_app_foreground(self, idx: str, package_name: str) -> bool:
        started_at = time.monotonic()
        logger.info(f"开始检查 MuMu 应用运行状态: {idx} - {package_name}")
        state = await self._get_app_state(idx, package_name)
        if state != "running":
            logger.info(
                f"MuMu 应用未运行，执行补启动: {idx} - {package_name} - {state}"
            )
            try:
                launch_started_at = time.monotonic()
                result = await ProcessRunner.run_process(
                    self.emulator_path,
                    "control",
                    "-v",
                    idx,
                    "app",
                    "launch",
                    "-pkg",
                    package_name,
                    timeout=self.config.Info.MaxWaitTime,
                    if_merge_std=True,
                    breakaway=True,
                )
                if result.returncode != 0:
                    logger.warning(f"MuMu 应用补启动失败: {result.stdout.strip()}")
                else:
                    logger.info(
                        f"MuMu 应用补启动命令已完成: {idx} - {package_name} - "
                        f"用时: {time.monotonic() - launch_started_at:.3f}秒"
                    )
            except Exception as e:
                logger.warning(f"MuMu 应用补启动失败: {e}")

        foreground_started_at = time.monotonic()
        deadline = foreground_started_at + MUMU_FOREGROUND_BUDGET
        logger.info(f"MuMu 前台辅助检测总预算: {MUMU_FOREGROUND_BUDGET:.3f}秒")
        if await self._wait_app_foreground(
            idx, package_name, deadline=deadline, phase="首次检查"
        ):
            logger.info(
                f"MuMu 应用前台补启动结束: {idx} - {package_name} - 结果: 成功 - "
                f"总用时: {time.monotonic() - started_at:.3f}秒"
            )
            return True
        logger.info(
            f"首次前台检查未通过: {idx} - {package_name} - 用时: "
            f"{time.monotonic() - foreground_started_at:.3f}秒"
        )

        remaining = deadline - time.monotonic()
        if remaining > 0:
            logger.warning(
                f"MuMu 应用未进入前台，尝试使用 monkey 补启动: {package_name} - "
                f"剩余预算: {remaining:.3f}秒"
            )
            try:
                monkey_started_at = time.monotonic()
                result = await ProcessRunner.run_process(
                    self.emulator_path,
                    "adb",
                    "-v",
                    idx,
                    "shell",
                    "monkey",
                    "-p",
                    package_name,
                    "1",
                    timeout=remaining,
                    deadline=deadline,
                    if_merge_std=True,
                    breakaway=True,
                    kill_tree_on_cancel=True,
                )
                if result.returncode != 0:
                    logger.warning(
                        f"MuMu monkey 补启动失败: {idx} - returncode={result.returncode}"
                    )
                else:
                    logger.info(
                        f"MuMu monkey 补启动命令已完成: {idx} - {package_name} - "
                        f"用时: {time.monotonic() - monkey_started_at:.3f}秒"
                    )
            except asyncio.CancelledError:
                logger.info(f"MuMu monkey 补启动已取消: {idx}")
                raise
            except TimeoutError:
                logger.warning(f"MuMu monkey 补启动超时，前台辅助检测预算已耗尽: {idx}")
            except Exception as e:
                logger.warning(f"MuMu monkey 补启动失败: {idx} - {type(e).__name__}")
        else:
            logger.warning(f"MuMu 前台辅助检测预算已耗尽，跳过 monkey 补启动: {idx}")

        if await self._wait_app_foreground(
            idx, package_name, deadline=deadline, phase="补启动后检查"
        ):
            logger.info(
                f"MuMu 应用前台补启动结束: {idx} - {package_name} - 结果: 成功 - "
                f"总用时: {time.monotonic() - started_at:.3f}秒"
            )
            return True

        logger.warning(
            f"MuMu 应用补启动后仍未进入前台，将继续运行: {idx} - {package_name}"
        )
        logger.info(
            f"MuMu 应用前台补启动结束: {idx} - {package_name} - 结果: 失败 - "
            f"总用时: {time.monotonic() - started_at:.3f}秒"
        )
        return False

    async def _block_store_overlay_ads(self, idx: str) -> None:
        try:
            result = await ProcessRunner.run_process(
                self.emulator_path,
                "adb",
                "-v",
                idx,
                "shell",
                "appops",
                "set",
                MUMU_STORE_PACKAGE,
                MUMU_STORE_OVERLAY_APP_OP,
                "deny",
                timeout=10,
                if_merge_std=True,
                breakaway=True,
            )
        except Exception as e:
            logger.warning(f"屏蔽 MuMu 应用商店悬浮广告失败: {e}")
        else:
            if result.returncode == 0:
                logger.success("已屏蔽 MuMu 应用商店悬浮广告")
            else:
                logger.warning(
                    f"屏蔽 MuMu 应用商店悬浮广告失败: {result.stdout.strip()}"
                )

        try:
            result = await ProcessRunner.run_process(
                self.emulator_path,
                "adb",
                "-v",
                idx,
                "shell",
                "am",
                "force-stop",
                MUMU_STORE_PACKAGE,
                timeout=10,
                if_merge_std=True,
                breakaway=True,
            )
        except Exception as e:
            logger.warning(f"停止 MuMu 应用商店广告进程失败: {e}")
            return

        if result.returncode == 0:
            logger.success("已停止 MuMu 应用商店广告进程")
        else:
            logger.warning(f"停止 MuMu 应用商店广告进程失败: {result.stdout.strip()}")

    async def open(self, idx: str, package_name: str = "") -> DeviceInfo:
        started_at = time.monotonic()
        self.shutdown_reports.pop(idx, None)
        logger.info(f"开始启动模拟器 {idx}  - {package_name}")

        status = DeviceStatus.UNKNOWN  # 初始化status变量
        deadline = time.monotonic() + self.config.Info.MaxWaitTime
        while time.monotonic() < deadline:
            status = await self.getStatus(idx)
            if status == DeviceStatus.ONLINE:
                # 状态和地址以同一份 info 为准：刚关闭时 info 偶尔回一份旧快照报在线，
                # 下一次已是离线，照样返回只会拿到推算的 ADB 地址
                info = (await self.getInfo(idx))[idx]
                if info.status != DeviceStatus.ONLINE:
                    logger.warning(
                        f"模拟器 {idx} 报在线后又报 {info.status.name}，继续等待状态稳定"
                    )
                    await asyncio.sleep(0.1)
                    continue
                logger.info(
                    f"模拟器已在线，跳过应用启动检查: {idx} - {package_name} - "
                    f"用时: {time.monotonic() - started_at:.3f}秒"
                )
                if self.runtime_policy.block_ads_enabled():
                    await self._block_store_overlay_ads(idx)
                return info
            elif status == DeviceStatus.OFFLINE:
                logger.info(f"模拟器离线，开始执行启动流程: {idx} - {package_name}")
                break
            await asyncio.sleep(0.1)

        else:
            logger.warning(
                f"模拟器初始状态检查超时: {idx} - {package_name} - "
                f"当前状态: {status} - 用时: "
                f"{time.monotonic() - started_at:.3f}秒"
            )
            raise self._state_failure(idx, "pre-launch", status, started_at)

        # 启动前强力清理要放在检查多开器窗口之前：清理会把多开器一起关掉，
        # 之后按「启动前没开多开器」的口径处理启动过程中弹出的窗口
        if self.config.Info.ForceKillBeforeLaunch:
            await self._force_clear_before_launch()

        if_close_mumu_nx = await self.find_mumu_nx_window() is None

        # 启动实例前关闭 MuMu 应用保活
        logger.info(f"关闭 MuMu 应用保活: {idx}")
        keepalive_started_at = time.monotonic()
        await self._run_cli(
            "disable-keepalive",
            "setting",
            "-v",
            idx,
            "-k",
            "app_keptlive",
            "-val",
            "false",
            breakaway=True,
        )

        logger.info(
            f"MuMu 应用保活设置完成: {idx} - 用时: "
            f"{time.monotonic() - keepalive_started_at:.3f}秒"
        )

        logger.info(f"执行 MuMu 启动命令: {idx} - {package_name}")
        launch_started_at = time.monotonic()
        await self._run_cli(
            "launch",
            "control",
            "-v",
            idx,
            "launch",
            *(["-pkg", package_name] if package_name else []),
            breakaway=True,
        )

        # 只说明命令返回 0，不代表实例会起来：真正的结论在下面的等待循环，
        # 措辞不要写成「已完成」，否则日志会把静默空等读成成功。
        logger.info(
            f"MuMu 启动命令已返回，等待实例在线: {idx} - 用时: "
            f"{time.monotonic() - launch_started_at:.3f}秒"
        )
        online_started_at = time.monotonic()
        deadline = time.monotonic() + self.config.Info.MaxWaitTime
        startup_hide_failed = False
        while time.monotonic() < deadline:
            status = await self.getStatus(idx)
            if if_close_mumu_nx:
                if_close_mumu_nx = not await self.close_mumu_nx_window()
            if (
                status == DeviceStatus.STARTING
                and not startup_hide_failed
                and self.runtime_policy.silence_enabled()
            ):
                try:
                    await self.setVisible(idx, False, require_known_status=False)
                except MuMuCommandError as error:
                    startup_hide_failed = True
                    logger.warning(
                        f"MuMu {idx} 启动时隐藏窗口失败，继续等待上线: {error}"
                    )
            elif status == DeviceStatus.ONLINE:
                logger.info(
                    f"模拟器已在线: {idx} - {package_name} - 用时: "
                    f"{time.monotonic() - online_started_at:.3f}秒"
                )
                if self.runtime_policy.block_ads_enabled():
                    await self._block_store_overlay_ads(idx)
                if package_name:
                    try:
                        await self._ensure_app_foreground(idx, package_name)
                    except Exception as e:
                        logger.warning(
                            f"MuMu 应用检查或补启动异常，将继续运行: "
                            f"{idx} - {package_name} - {e}"
                        )
                    await asyncio.sleep(30 if self.config.Info.MaxWaitTime > 60 else 3)
                else:
                    await asyncio.sleep(3)
                await tools.apply_launch_audio_mute(
                    states_store=self._audio_mute_states,
                    idx=idx,
                    resolve_pids=lambda: self._resolve_audio_pids(idx),
                    silence_enabled=self.runtime_policy.silence_enabled,
                )
                return (await self.getInfo(idx))[idx]
            await asyncio.sleep(0.1)
        else:
            diagnosis = await self._describe_launch_failure(idx)
            logger.warning(
                f"模拟器启动等待超时: {idx} - {package_name} - "
                f"当前状态: {status} - 用时: "
                f"{time.monotonic() - started_at:.3f}秒（含启动命令本身） - "
                f"启动命令返回 0 后已等待 "
                f"{time.monotonic() - online_started_at:.3f}秒仍未上线"
            )
            raise self._state_failure(idx, "wait-online", status, started_at, diagnosis)

    async def _describe_launch_failure(self, idx: str) -> str:
        """启动失败 / 超时报错的附加说明。旧配置不加，Emulator 2.0 的后端覆盖它。"""
        return ""

    async def _resolve_audio_pids(self, idx: str) -> list[int]:
        """定位渲染该实例声音的进程（MuMuNxDevice.exe），供音频静音使用。

        声音不在窗口进程（MuMuNxMain.exe）里，而在每实例一个的 nx_device 进程里，
        其命令行带 VM 名 ``MuMuPlayer-12.0-<idx>``，按它精确匹配，多开也不会误伤
        其他实例。进程扫描放线程里执行，不占事件循环。
        """
        token = f"MuMuPlayer-12.0-{idx}"

        def scan() -> list[int]:
            pids: list[int] = []
            for proc in psutil.process_iter():
                try:
                    name = (proc.name() or "").lower()
                    if name != "mumunxdevice.exe":
                        continue
                    # VM 名可能是独立参数（--vm X）或等号连写（--vm=X）
                    if any(part.split("=")[-1] == token for part in proc.cmdline()):
                        pids.append(proc.pid)
                except (psutil.NoSuchProcess, psutil.AccessDenied, OSError) as e:
                    logger.debug(f"跳过无法读取的 MuMu 音频候选进程: {proc.pid} - {e}")
                    continue
            return pids

        return await asyncio.to_thread(scan)

    async def close(self, idx: str) -> DeviceStatus:
        await tools.restore_audio_before_close(self._audio_mute_states, idx)
        started_at = time.monotonic()
        self.shutdown_reports.pop(idx, None)
        try:
            status = await self.getStatus(idx)
            if status in (DeviceStatus.ERROR, DeviceStatus.UNKNOWN):
                raise self._state_failure(idx, "pre-shutdown", status, started_at)
            if status not in (DeviceStatus.ONLINE, DeviceStatus.STARTING):
                self.shutdown_reports[idx] = ShutdownReport(
                    status.name.lower(), time.monotonic()
                )
                return status

            await self._run_cli(
                "shutdown", "control", "-v", idx, "shutdown", breakaway=True
            )

            logger.info(
                f"MuMu 关闭命令已完成: {idx} - 用时: "
                f"{time.monotonic() - started_at:.3f}秒"
            )
            deadline = time.monotonic() + self.config.Info.MaxWaitTime
            offline_since: float | None = None
            while time.monotonic() < deadline:
                status = await self.getStatus(idx)
                if status != DeviceStatus.OFFLINE:
                    if offline_since is not None:
                        logger.warning(
                            f"模拟器 {idx} 报离线后又报 {status.name}，继续等待状态稳定"
                        )
                    offline_since = None
                elif offline_since is None:
                    offline_since = time.monotonic()
                elif time.monotonic() - offline_since >= MUMU_CLOSE_SETTLE_SECONDS:
                    self.shutdown_reports[idx] = ShutdownReport(
                        "settled", time.monotonic()
                    )
                    return DeviceStatus.OFFLINE
                await asyncio.sleep(0.1)

            if status == DeviceStatus.OFFLINE:
                self.shutdown_reports[idx] = ShutdownReport(
                    "offline-at-deadline", time.monotonic()
                )
                return DeviceStatus.OFFLINE
            raise self._state_failure(idx, "wait-offline", status, started_at)
        finally:
            if self.config.Info.ForceKillOnClose:
                await run_in_worker(self._force_kill_mumu_processes)

    async def _list_running_instances(self) -> dict[str, str]:
        """列出在线或启动中的实例，返回 ``{索引: 名称}``。"""

        data_json = self._decode_polluted_json(
            await self.get_device_info("all"), self._has_device_entries
        )
        return {
            str(value["index"]): str(value["name"])
            for value in self._extract_device_entries(data_json)
            if self._get_status_from_data(value) != DeviceStatus.OFFLINE
        }

    async def _force_clear_before_launch(self) -> None:
        """启动前关闭已在运行的 MuMu 实例并强力清理残留进程。

        已有非管理员权限的实例在跑时，MuMu 会拒绝新实例以管理员身份启动，
        所以先对在线 / 启动中的实例逐个 ``control shutdown`` 并等它们下线，
        再按固定进程白名单强力清理。清理范围是整台机器上的 MuMu 进程，
        与「强力关闭」相同，会关掉全部实例。

        Raises:
            RuntimeError: 残留进程无法结束。
        """

        running = await self._list_running_instances()
        if running:
            logger.warning(
                "启动前强力清理：将关闭 MuMu 实例 "
                + "、".join(f"{index}({name})" for index, name in running.items())
            )
            for index in running:
                try:
                    result = await ProcessRunner.run_process(
                        self.emulator_path,
                        "control",
                        "-v",
                        index,
                        "shutdown",
                        timeout=self.config.Info.MaxWaitTime,
                        if_merge_std=True,
                        breakaway=True,
                    )
                except Exception as e:
                    logger.warning(f"关闭 MuMu 实例 {index} 失败: {e}")
                else:
                    if result.returncode != 0:
                        logger.warning(
                            f"关闭 MuMu 实例 {index} 失败: {result.stdout.strip()}"
                        )

            deadline = time.monotonic() + self.config.Info.MaxWaitTime
            while time.monotonic() < deadline:
                # 实例退出过程中 info 偶尔会失败，和 getStatus 一样只记日志继续等
                try:
                    running = await self._list_running_instances()
                except Exception as e:
                    logger.warning(f"等待 MuMu 实例关闭时读取实例状态失败: {e}")
                else:
                    if not running:
                        logger.info("已在运行的 MuMu 实例均已关闭")
                        break
                await asyncio.sleep(1)
            else:
                logger.warning(
                    "等待 MuMu 实例关闭超时，仍在运行: "
                    + "、".join(running)
                    + "，转为强力清理"
                )
        else:
            logger.info("启动前强力清理：没有在运行的 MuMu 实例")

        targets = await run_in_worker(self._force_kill_mumu_processes)
        alive = await self._wait_processes_exit(targets)
        if alive:
            raise RuntimeError(
                "启动前强力清理失败，以下 MuMu 进程无法结束: "
                + "、".join(self._describe_process(proc) for proc in alive)
            )

    def _force_kill_mumu_processes(self) -> list[psutil.Process]:
        """按 MuMu 固定进程白名单清理残留进程。

        Returns:
            list[psutil.Process]: 命中白名单、已发过结束信号的进程；调用方要确认
            它们真的退出时用 :meth:`_wait_processes_exit` 再等一次。
        """

        targets = [
            proc
            for proc in psutil.process_iter(["pid", "name", "exe"])
            if self._is_mumu_force_kill_target(
                proc.info.get("name") or "", proc.info.get("exe") or ""
            )
        ]
        if not targets:
            logger.info("未发现需要强力清理的 MuMu 残留进程")
            return []

        logger.info(
            "强力清理 MuMu 残留进程: "
            + "、".join(self._describe_process(proc) for proc in targets)
        )
        killed_count = 0
        for proc in targets:
            try:
                killed_count += self._kill_process_tree(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError) as e:
                logger.warning(f"强力清理 MuMu 残留进程失败: {e}")

        logger.info(f"MuMu 残留进程清理完成，共结束 {killed_count} 个进程")
        return targets

    @staticmethod
    async def _wait_processes_exit(
        procs: list[psutil.Process],
    ) -> list[psutil.Process]:
        """等待进程退出，返回超时仍存活的进程。

        ``is_running`` 同时比对 pid 与创建时间，多开器被 MuMu 服务保活拉起的
        新进程不会被当成没杀掉的旧进程。
        """

        deadline = time.monotonic() + MUMU_FORCE_KILL_WAIT_SECONDS
        alive = list(procs)
        while alive and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
            alive = [proc for proc in alive if proc.is_running()]
        return alive

    @staticmethod
    def _describe_process(proc: psutil.Process) -> str:
        return f"{proc.info.get('name') or '?'}({proc.pid})"

    def _kill_process_tree(self, proc: psutil.Process) -> int:
        killed_count = 0
        for child in proc.children(recursive=True):
            killed_count += self._kill_process(child)
        killed_count += self._kill_process(proc)
        return killed_count

    @staticmethod
    def _kill_process(proc: psutil.Process) -> int:
        try:
            proc.kill()
            return 1
        except psutil.NoSuchProcess:
            return 0
        except (psutil.AccessDenied, OSError) as e:
            logger.warning(f"强力清理 MuMu 残留进程失败: {e}")
            return 0

    @staticmethod
    def _is_mumu_force_kill_target(proc_name: str, proc_exe: str) -> bool:
        target_text = f"{proc_name} {proc_exe}".lower()
        return any(keyword in target_text for keyword in MUMU_FORCE_KILL_KEYWORDS)

    @staticmethod
    def _decode_polluted_json(
        text: str, prefer: Callable[[object], bool] | None = None
    ) -> object:
        """从可能被污染的命令输出里取出 JSON。

        MuMu 会把埋点 (``add record:{...}``) 和 C++ 日志
        (``[*** LOG ERROR #0001 ***] ... {bad_weak_ptr}``) 写进同一份 stdout,
        对整段裸调 ``json.loads`` 会抛 ``Extra data`` 或 ``Expecting value``,
        而其中那份设备 JSON 本身是完整可用的。

        这里逐个候选位置尝试解码, 收集输出里所有顶层 JSON 值:
        ``prefer`` 命中的优先返回 (避免把埋点对象当成设备信息),
        都不命中时退回第一个, 一个都解不出来才抛 ``JSONDecodeError``。

        Args:
            text: 命令输出原文。
            prefer: 判断某个候选值是否为期望的那一份, 为 ``None`` 时取第一个。

        Returns:
            object: 解析出的 JSON 值。

        Raises:
            json.JSONDecodeError: 输出里没有任何可解析的 JSON。
        """

        decoder = json.JSONDecoder()
        candidates: list[object] = []
        i = 0
        while i < len(text):
            if text[i] not in "{[":
                i += 1
                continue
            try:
                value, end = decoder.raw_decode(text, i)
            except ValueError:
                i += 1
                continue
            candidates.append(value)
            i = end

        if prefer is not None:
            for value in candidates:
                if prefer(value):
                    return value
        if candidates:
            return candidates[0]
        raise json.JSONDecodeError("输出中未找到 JSON", text, 0)

    @classmethod
    def _has_device_entries(cls, value: object) -> bool:
        return bool(cls._extract_device_entries(value))

    async def getStatus(self, idx: str, data: str | None = None) -> DeviceStatus:
        if data is None:
            try:
                data = await self.get_device_info(idx)
            except (MuMuCommandError, TimeoutError) as error:
                self._probe_failures[idx] = str(error)
                return DeviceStatus.ERROR
            except Exception as error:
                # 分身执行器或宿主进程读取失败时，启动仍能继续轮询。
                self._probe_failures[idx] = type(error).__name__
                logger.debug(f"MuMu 状态查询失败: {error}")
                return DeviceStatus.ERROR
        try:
            data_json = self._decode_polluted_json(data, self._has_device_entries)
        except json.JSONDecodeError:
            self._probe_failures[idx] = "invalid-json"
            return DeviceStatus.UNKNOWN

        entries = self._extract_device_entries(data_json)
        if not entries:
            self._probe_failures[idx] = "no-device-data"
            return DeviceStatus.UNKNOWN

        entry = next(
            (e for e in entries if str(e.get("index")) == str(idx)), entries[0]
        )
        status = self._get_status_from_data(entry)
        if status == DeviceStatus.UNKNOWN:
            self._probe_failures[idx] = "no-state-fields"
        else:
            self._probe_failures.pop(idx, None)
        return status

    @staticmethod
    def _get_status_from_data(data: dict[str, object]) -> DeviceStatus:
        if data.get("is_android_started"):
            return DeviceStatus.ONLINE
        if data.get("is_process_started"):
            # 非管理员运行时 MuMu 打不开自己的内部管道，is_android_started 会一直是 false，
            # 此时用实例状态兜底，避免明明起来了还一直等下去；
            # 但启动本身报错时（如 -32218 VERR_VIRTUALBOX_ACCESSDENIED）player_state 同样会是
            # start_finished，这时不能当在线，否则会把没起来的实例报成已就绪
            if data.get("player_state") == "start_finished" and not data.get(
                "launch_err_code"
            ):
                return DeviceStatus.ONLINE
            return DeviceStatus.STARTING
        if "is_android_started" in data or "is_process_started" in data:
            return DeviceStatus.OFFLINE

        # 状态键缺失: 既不能当离线(会让 _list_running_instances 漏掉实例), 也不能抛异常
        return DeviceStatus.UNKNOWN

    @staticmethod
    def _resolve_adb_address(data: dict[str, object]) -> str | None:
        host = data.get("adb_host_ip") or data.get("adb_host")
        port = data.get("adb_port")
        if host and port:
            return f"{host}:{port}"

        return None

    @staticmethod
    def _get_default_adb_address(index: str | int) -> str:
        try:
            return f"127.0.0.1:{5555 + int(index) * 2}"
        except (TypeError, ValueError):
            return "Unknown"

    @staticmethod
    def _extract_device_entries(data: object) -> list[dict[str, object]]:
        if not isinstance(data, dict):
            return []

        if "index" in data and "name" in data:
            return [data]

        return [
            value
            for value in data.values()
            if isinstance(value, dict) and "index" in value and "name" in value
        ]

    async def _get_adb_address(self, data: dict[str, object], index: str | int) -> str:
        adb_address = self._resolve_adb_address(data)
        if adb_address is not None:
            return adb_address

        # 没起来的实例问 ``adb -v N`` 只会得到 "vm not running"，结果照样是下面的兜底值，
        # 白起一个子进程；状态轮询每轮都会经过这里，关着的实例多时这笔开销很可观
        if not data.get("is_process_started"):
            return self._get_default_adb_address(index)

        try:
            adb_data = await self.get_adb_info(index)
            adb_json = self._decode_polluted_json(
                adb_data,
                lambda v: (
                    isinstance(v, dict) and self._resolve_adb_address(v) is not None
                ),
            )
        except Exception as e:
            logger.debug(
                f"获取 MuMu 模拟器 {index} ADB 信息失败，使用默认端口兜底: {e}"
            )
        else:
            if isinstance(adb_json, dict):
                adb_address = self._resolve_adb_address(adb_json)
                if adb_address is not None:
                    return adb_address
            logger.debug(
                f"MuMu 模拟器 {index} ADB 信息缺少 host/port，使用默认端口兜底"
            )

        return self._get_default_adb_address(index)

    async def overview_statuses(self) -> dict[str, DeviceStatus]:
        """一次读取所有实例状态，预览不需要查询 ADB 地址。"""
        data = self._decode_polluted_json(
            await self.get_device_info("all"), self._has_device_entries
        )
        return {
            str(item["index"]): self._get_status_from_data(item)
            for item in self._extract_device_entries(data)
        }

    async def getInfo(self, idx: str | None) -> dict[str, DeviceInfo]:
        data = await self.get_device_info(idx or "all")

        data_json = self._decode_polluted_json(data, self._has_device_entries)

        if not isinstance(data_json, dict) or (
            data_json
            and not ("index" in data_json and "name" in data_json)
            and any(
                not isinstance(value, dict)
                or "index" not in value
                or "name" not in value
                for value in data_json.values()
            )
        ):
            raise ValueError("MuMu 实例列表不完整，不能用于设备同步")

        result: dict[str, DeviceInfo] = {}

        for value in self._extract_device_entries(data_json):
            index = str(value["index"])
            if not index.isdecimal() or index in result:
                raise ValueError("MuMu 实例列表包含无效或重复编号")
            name = str(value["name"])
            status = self._get_status_from_data(value)
            adb_address = await self._get_adb_address(value, index)
            result[index] = DeviceInfo(
                title=name, status=status, adb_address=adb_address
            )

        return result

    async def list_devices(self) -> dict[str, str]:
        data_json = self._decode_polluted_json(
            await self.get_device_info("all"), self._has_device_entries
        )

        return {
            str(value["index"]): str(value["name"])
            for value in self._extract_device_entries(data_json)
        }

    async def setVisible(
        self, idx: str, is_visible: bool, *, require_known_status: bool = True
    ) -> DeviceStatus:
        started_at = time.monotonic()
        stage = "show-window" if is_visible else "hide-window"
        status = await self.getStatus(idx)
        if (
            status in (DeviceStatus.ERROR, DeviceStatus.UNKNOWN)
            and require_known_status
        ):
            raise self._state_failure(idx, stage, status, started_at)
        if status not in (DeviceStatus.STARTING, DeviceStatus.ONLINE):
            logger.info(f"MuMu 窗口操作跳过（stage={stage}, status={status.name}）")
            return status

        await self._run_cli(
            stage,
            "control",
            "-v",
            idx,
            "show_window" if is_visible else "hide_window",
            breakaway=True,
        )

        status = await self.getStatus(idx)
        if (
            status in (DeviceStatus.ERROR, DeviceStatus.UNKNOWN)
            and require_known_status
        ):
            raise self._state_failure(idx, f"{stage}-verify", status, started_at)
        return status

    async def get_device_info(self, idx: str) -> str:
        result = await self._run_cli("read-info", "info", "-v", idx, breakaway=True)

        return result.stdout.strip()

    async def get_adb_info(self, idx: str | int) -> str:
        result = await self._run_cli("read-adb", "adb", "-v", str(idx), breakaway=True)

        return result.stdout.strip()

    async def find_mumu_nx_window(self) -> int | None:
        """
        查找 MuMu 多开器窗口

        Returns:
            int | None: 窗口句柄，未找到返回 None
        """

        if not IS_WINDOWS:
            return None

        return await asyncio.to_thread(
            platform_window.find_window_by_process, "MuMu模拟器", "mumunxmain.exe"
        )

    async def close_mumu_nx_window(self) -> bool:
        """
        关闭 MuMu 多开器窗口
        """

        hwnd = await self.find_mumu_nx_window()
        if hwnd is not None:
            platform_window.close_window(hwnd)
            logger.success("已关闭 MuMuNX 窗口")
            return True
        return False
