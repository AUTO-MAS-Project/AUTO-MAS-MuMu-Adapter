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
"""MuMu 实例生命周期、状态查询和窗口控制。"""

import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path

from auto_mas_core.devices import DeviceInfo, DeviceStatus, EmulatorRuntimePolicy
from auto_mas_core.services import run_in_worker
from auto_mas_core.utils import get_logger

from . import applaunch, master_mode, process
from .cli import (
    MuMuCli,
    MuMuCommandError,
    decode_json,
    format_launch_diagnosis,
    operation_detail,
)
from .config import MuMuGame
from .settings import MuMuSettings, ShutdownReport

logger = get_logger("MuMu 模拟器管理")

# 关闭后离线要连续保持多久才算关完（秒）。实测 MuMu 6.8：shutdown 后 info 先报一次离线
# （info_source=local），紧接着的一次偶尔又回关机前的旧快照报在线（pid 已退出），
# 之后才稳定离线；这时立刻重开会把旧快照当成「已在线」，跳过启动
MUMU_CLOSE_SETTLE_SECONDS = 2
#: 新建 / 删除实例后复核 ``info`` 的次数与间隔。
_INSTANCE_MUTATION_RETRIES = 3
_INSTANCE_MUTATION_DELAY_SECONDS = 2.0


def _status(data: dict[str, object]) -> DeviceStatus:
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


def _adb_address(data: dict[str, object]) -> str | None:
    host = data.get("adb_host_ip") or data.get("adb_host")
    port = data.get("adb_port")
    if host and port:
        return f"{host}:{port}"

    return None


class MuMuDriver:
    def __init__(self, info: MuMuGame.Info, policy: EmulatorRuntimePolicy):
        if info.path is None:
            raise ValueError("尚未配置 MuMu 管理程序")
        if not info.path.is_file():
            logger.debug(f"MuMu 管理程序不存在: {info.path}")
            raise FileNotFoundError("已配置的 MuMu 管理程序不存在或不是文件")

        self.cli = MuMuCli(info.path, info.max_wait_time)
        self.settings = MuMuSettings(self.cli)
        self.force_kill_before_launch = info.force_kill_before_launch
        self.force_kill_on_close = info.force_kill_on_close
        self.policy = policy
        self.shutdown_reports: dict[str, ShutdownReport] = {}
        self._probe_failures: dict[str, str] = {}
        self._audio_mute_states: dict[str, process.AudioMuteRecord] = {}

    async def restore_audio(self) -> None:
        for idx in tuple(self._audio_mute_states):
            await process.restore_audio_before_close(self._audio_mute_states, idx)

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
        detail = operation_detail(stage, self.cli.version, elapsed, self.cli.timeout)
        return MuMuCommandError(f"MuMu 状态检查失败（{detail}, {failure}）{diagnosis}")

    async def get_status(self, idx: str) -> DeviceStatus:
        try:
            entries = await self.cli.info(idx)
        except json.JSONDecodeError:
            self._probe_failures[idx] = "invalid-json"
            return DeviceStatus.UNKNOWN
        except (MuMuCommandError, TimeoutError) as error:
            self._probe_failures[idx] = str(error)
            return DeviceStatus.ERROR
        except Exception as error:  # noqa: BLE001 - 宿主执行器失败仍允许下一次探测
            # 分身进程的暂时故障不应打断启动轮询。
            self._probe_failures[idx] = type(error).__name__
            logger.debug(f"MuMu 状态查询失败: {error}")
            return DeviceStatus.ERROR
        if not entries:
            self._probe_failures[idx] = "no-device-data"
            return DeviceStatus.UNKNOWN

        entry = next(
            (e for e in entries if str(e.get("index")) == str(idx)), entries[0]
        )
        status = _status(entry)
        if status == DeviceStatus.UNKNOWN:
            self._probe_failures[idx] = "no-state-fields"
        else:
            self._probe_failures.pop(idx, None)
        return status

    async def _get_adb_address(self, data: dict[str, object], index: str) -> str:
        if address := _adb_address(data):
            return address
        # 离线实例查询 adb 只会返回 vm not running。编号已在 get_info 中验证。
        default = f"127.0.0.1:{5555 + int(index) * 2}"
        if not data.get("is_process_started"):
            return default
        try:
            output = await self.cli.run("read-adb", "adb", "-v", index, breakaway=True)
            result = decode_json(
                output, lambda v: isinstance(v, dict) and _adb_address(v) is not None
            )
        except Exception as error:  # noqa: BLE001 - 辅助探测失败保留实例，回退默认端口
            logger.debug(f"获取 MuMu 实例 {index} ADB 信息失败，使用默认端口: {error}")
            return default
        return (_adb_address(result) if isinstance(result, dict) else None) or default

    async def overview_statuses(self) -> dict[str, DeviceStatus]:
        """预览只需读取一次状态，不需要额外查询 ADB。"""
        return {str(row["index"]): _status(row) for row in await self.cli.info("all")}

    async def get_info(self, idx: str = "all") -> dict[str, DeviceInfo]:
        result: dict[str, DeviceInfo] = {}
        for value in await self.cli.info(idx, strict=True):
            index = str(value["index"])
            if not index.isdecimal() or index in result:
                raise ValueError("MuMu 实例列表包含无效或重复编号")
            name = str(value["name"])
            status = _status(value)
            adb_address = await self._get_adb_address(value, index)
            result[index] = DeviceInfo(
                title=name, status=status, adb_address=adb_address
            )

        return result

    async def open(
        self, idx: str, package: str | None = None, *, allow_silence: bool = True
    ) -> DeviceInfo:
        """先确保实例在线，再按需启动应用。已在线的实例同样需要处理包名。"""
        started_at = time.monotonic()
        self.shutdown_reports.pop(idx, None)
        status = DeviceStatus.UNKNOWN
        deadline = started_at + self.cli.timeout
        while time.monotonic() < deadline:
            status = await self.get_status(idx)
            if status == DeviceStatus.OFFLINE:
                info = await self._start_instance(idx, allow_silence, started_at)
                break
            if status == DeviceStatus.ONLINE:
                # 关机后的旧快照可能短暂回报在线，状态和地址要取自同一份 info。
                info = (await self.get_info(idx))[idx]
                if info.status == DeviceStatus.ONLINE:
                    if self.policy.block_ads_enabled():
                        await master_mode.block_store_overlay(self.cli.path, idx)
                    break
                logger.warning(f"模拟器 {idx} 状态回落为 {info.status.name}，继续等待")
            await asyncio.sleep(0.1)
        else:
            raise self._state_failure(idx, "pre-launch", status, started_at)

        try:
            await master_mode.apply_desktop_mode(
                self.cli.path, idx, self.policy.block_ads_enabled()
            )
        except Exception as error:  # noqa: BLE001 - 桌面组件异常不影响应用启动
            logger.warning(f"MuMu 实例 {idx} 桌面设置失败，继续启动: {error}")
        if not package:
            return info

        result = await applaunch.launch_app(self.cli, idx, info.adb_address, package)
        # 仅安卓未就绪需要按开机失败重试。应用本身没能拉起时仍允许脚本接手。
        if result.reason == "boot-timeout":
            raise RuntimeError(
                f"MuMu 实例已在线，但等待安卓系统启动完成超时（{result.diagnostics}）"
                f"{applaunch.describe_adb_failure(result.detail)}"
            )
        return replace(info, app_launch=result.reason)

    async def _start_instance(
        self, idx: str, allow_silence: bool, started_at: float
    ) -> DeviceInfo:
        def silence_enabled() -> bool:
            return allow_silence and self.policy.silence_enabled()

        if self.force_kill_before_launch:
            await self._force_clear_before_launch()
        close_manager = await process.find_manager_window() is None
        await self.cli.run(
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
        await self.cli.run("launch", "control", "-v", idx, "launch", breakaway=True)
        logger.info(f"MuMu 启动命令已返回，等待实例 {idx} 在线")
        status = DeviceStatus.UNKNOWN
        online_started_at = time.monotonic()
        deadline = time.monotonic() + self.cli.timeout
        startup_hide_failed = False
        while time.monotonic() < deadline:
            status = await self.get_status(idx)
            if close_manager:
                close_manager = not await process.close_manager_window()
            if (
                status == DeviceStatus.STARTING
                and not startup_hide_failed
                and silence_enabled()
            ):
                try:
                    await self.set_visible(idx, False, require_known_status=False)
                except MuMuCommandError as error:
                    startup_hide_failed = True
                    logger.warning(
                        f"MuMu {idx} 启动时隐藏窗口失败，继续等待上线: {error}"
                    )
            elif status == DeviceStatus.ONLINE:
                logger.info(
                    f"模拟器 {idx} 已在线，等待用时 {time.monotonic() - online_started_at:.3f} 秒"
                )
                if self.policy.block_ads_enabled():
                    await master_mode.block_store_overlay(self.cli.path, idx)
                await asyncio.sleep(3)
                await process.apply_launch_audio_mute(
                    self._audio_mute_states, idx, silence_enabled=silence_enabled
                )
                return (await self.get_info(idx))[idx]
            await asyncio.sleep(0.1)

        diagnosis = ""
        try:
            entries = await self.cli.info(idx)
            if entries:
                row = next((e for e in entries if str(e["index"]) == idx), entries[0])
                diagnosis = format_launch_diagnosis(row)
        except Exception as error:  # noqa: BLE001 - 不覆盖等待超时的原始诊断
            logger.debug(f"读取 MuMu 实例 {idx} 启动诊断失败: {error}")
        raise self._state_failure(idx, "wait-online", status, started_at, diagnosis)

    async def close(self, idx: str) -> DeviceStatus:
        await process.restore_audio_before_close(self._audio_mute_states, idx)
        started_at = time.monotonic()
        self.shutdown_reports.pop(idx, None)
        try:
            status = await self.get_status(idx)
            if status in (DeviceStatus.ERROR, DeviceStatus.UNKNOWN):
                raise self._state_failure(idx, "pre-shutdown", status, started_at)
            if status not in (DeviceStatus.ONLINE, DeviceStatus.STARTING):
                self.shutdown_reports[idx] = ShutdownReport(
                    status.name.lower(), time.monotonic()
                )
                return status

            await self.cli.run(
                "shutdown", "control", "-v", idx, "shutdown", breakaway=True
            )

            logger.info(
                f"MuMu 关闭命令已完成: {idx} - 用时: "
                f"{time.monotonic() - started_at:.3f}秒"
            )
            deadline = time.monotonic() + self.cli.timeout
            offline_since: float | None = None
            while time.monotonic() < deadline:
                status = await self.get_status(idx)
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
            if self.force_kill_on_close:
                await run_in_worker(process.force_kill_mumu_processes)

    async def _list_running_instances(self) -> dict[str, str]:
        return {
            str(row["index"]): str(row["name"])
            for row in await self.cli.info("all")
            if _status(row) != DeviceStatus.OFFLINE
        }

    async def _force_clear_before_launch(self) -> None:
        """先等待所有实例正常关机，再按进程白名单清理残留。"""
        running = await self._list_running_instances()
        if running:
            logger.warning(
                "启动前强力清理：将关闭 MuMu 实例 "
                + "、".join(f"{index}({name})" for index, name in running.items())
            )
            for index in running:
                try:
                    await self.cli.run(
                        "shutdown", "control", "-v", index, "shutdown", breakaway=True
                    )
                except Exception as error:  # noqa: BLE001 - 单台关闭失败仍尝试其余实例
                    logger.warning(f"关闭 MuMu 实例 {index} 失败: {error}")
            deadline = time.monotonic() + self.cli.timeout
            while time.monotonic() < deadline:
                # 实例退出过程中 info 偶尔会失败，和 get_status 一样只记日志继续等
                try:
                    running = await self._list_running_instances()
                except Exception as e:  # noqa: BLE001 - 关机期间允许管理进程短暂失联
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

        targets = await run_in_worker(process.force_kill_mumu_processes)
        alive = await process.wait_processes_exit(targets)
        if alive:
            raise RuntimeError(
                "启动前强力清理失败，以下 MuMu 进程无法结束: "
                + "、".join(process.describe_process(proc) for proc in alive)
            )

    async def set_visible(
        self, idx: str, is_visible: bool, *, require_known_status: bool = True
    ) -> DeviceStatus:
        started_at = time.monotonic()
        stage = "show-window" if is_visible else "hide-window"
        status = await self.get_status(idx)
        if (
            status in (DeviceStatus.ERROR, DeviceStatus.UNKNOWN)
            and require_known_status
        ):
            raise self._state_failure(idx, stage, status, started_at)
        if status not in (DeviceStatus.STARTING, DeviceStatus.ONLINE):
            logger.info(f"MuMu 窗口操作跳过（stage={stage}, status={status.name}）")
            return status

        await self.cli.run(
            stage,
            "control",
            "-v",
            idx,
            "show_window" if is_visible else "hide_window",
            breakaway=True,
        )

        status = await self.get_status(idx)
        if (
            status in (DeviceStatus.ERROR, DeviceStatus.UNKNOWN)
            and require_known_status
        ):
            raise self._state_failure(idx, f"{stage}-verify", status, started_at)
        return status

    async def set_window_state(self, idx: str, *, minimized: bool) -> None:
        process.set_window_state(await self.cli.window_handle(idx), minimized=minimized)

    async def launch_app(
        self, idx: str, package: str, *, launch_timeout: float | None = None
    ) -> applaunch.AppLaunchResult:
        info = (await self.get_info(idx))[idx]
        return await applaunch.launch_app(
            self.cli, idx, info.adb_address, package, launch_timeout=launch_timeout
        )

    async def install_app(self, idx: str, path: Path) -> None:
        info = (await self.get_info(idx))[idx]
        await applaunch.install_app(self.cli, info.adb_address, path)

    async def create_instance(self, name: str | None = None) -> str:
        """以列表差异确认新实例已可用，返回码只表明 create 命令结束。"""
        before = set(await self.get_info())
        await self.cli.run("create", "create", "-n", "1")
        for _ in range(_INSTANCE_MUTATION_RETRIES):
            await asyncio.sleep(_INSTANCE_MUTATION_DELAY_SECONDS)
            created = set(await self.get_info()) - before
            if not created:
                continue
            native_index = min(created, key=int)
            if name:
                try:
                    await self.cli.run(
                        "rename", "rename", "-v", native_index, "-n", name
                    )
                except Exception as error:  # noqa: BLE001 - 新建已完成，重命名失败不应重复创建
                    logger.warning(f"重命名 MuMu 实例 {native_index} 失败: {error}")
            logger.info(f"已新建 MuMu 实例 {native_index}")
            return native_index
        raise RuntimeError("新建 MuMu 实例失败：实例列表里没有出现新的实例")

    async def delete_instance(self, native_index: str) -> None:
        """删除一个实例。实例必须先关闭。"""

        status = await self.get_status(native_index)
        if status not in (DeviceStatus.OFFLINE, DeviceStatus.NOT_FOUND):
            raise RuntimeError(f"MuMu 实例 {native_index} 未关闭，无法删除")

        for _ in range(_INSTANCE_MUTATION_RETRIES):
            await self.cli.run("delete", "delete", "-v", str(native_index))
            await asyncio.sleep(_INSTANCE_MUTATION_DELAY_SECONDS)
            if str(native_index) not in await self.get_info():
                logger.info(f"已删除 MuMu 实例 {native_index}")
                return

        raise RuntimeError(f"删除 MuMu 实例 {native_index} 失败：它仍然在列表中")
