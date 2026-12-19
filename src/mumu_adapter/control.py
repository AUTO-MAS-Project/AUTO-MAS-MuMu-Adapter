"""MuMu 实例控制、资源占用与配置恢复。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
from contextvars import Context
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from auto_mas_core import Config, LockTicket, config_manager
from auto_mas_core.adapters.game import (
    TRIGGER_TICKET,
    DeviceStatus,
    DeviceSubscribeError,
)
from auto_mas_core.devices import (
    DeviceInfo,
    DeviceRef,
    EmulatorExpect,
    EmulatorRuntimePolicy,
    InstanceSettings,
    ManagedEmulatorControl,
)
from auto_mas_core.services import run_in_worker
from auto_mas_core.utils import file_lock, get_logger
from PIL import Image

from .applaunch import STORE_LAUNCH_TIMEOUT
from .config import GAME_TYPE_KEY, MuMuDevice, MuMuGame
from .driver import MuMuDriver
from .master_mode import MUMU_STORE_PACKAGE, apply_host_mode
from .preview import capture_frame, renderer_sdk
from .settings import RestorePhase

logger = get_logger("MuMu 模拟器适配")


class Control(ManagedEmulatorControl[MuMuGame, MuMuDevice]):
    device_type = MuMuDevice

    def __init__(self, config: MuMuGame | None = None) -> None:
        super().__init__(config=config)
        self._driver: MuMuDriver | None = None
        self._version_probe: asyncio.Task[None] | None = None
        self._operation = asyncio.Lock()
        self._resources: dict[UUID, BinaryIO] = {}

    @property
    def busy(self) -> bool:
        return self._operation.locked()

    @property
    def driver(self) -> MuMuDriver:
        if self._driver is None:
            self._driver = MuMuDriver(
                self.config.info,
                EmulatorRuntimePolicy(
                    silence_enabled=lambda: Config.setting.Function.IfSilence,
                    block_ads_enabled=lambda: Config.setting.Function.IfBlockAd,
                    resource_path=Config.resource_path,
                ),
            )
            # 单独探测版本，不占用调用方的分身进程或任务时限。
            self._version_probe = asyncio.create_task(
                self._driver.cli.probe_version(), context=Context()
            )
        return self._driver

    async def _refresh(self) -> None:
        devices = await self.driver.get_info()
        async with config_manager.transaction():
            collection = self.config.devices
            for existing in list(collection.values()):
                if existing.info.index not in devices:
                    collection.remove(existing.uid)
            await collection.commit()
            for index, info in devices.items():
                device = collection.get(index)
                if device is None:
                    collection.add(
                        self.device_type,
                        payload={
                            "info": {
                                "index": index,
                                "name": info.title,
                                "status": info.status,
                                "adb_address": info.adb_address,
                            }
                        },
                    )
                    await collection.commit()
                    continue
                device.info.name = info.title
                device.info.status = info.status
                device.info.adb_address = info.adb_address
                await device.commit()

            # 已有实例保留原位置，新实例默认追加，刷新后统一按数字编号排列。
            current = list(collection.keys())
            ordered = sorted(current, key=lambda uid: int(collection[uid].info.index))
            if ordered != current:
                collection.set_order(ordered)
                await collection.commit()

    async def refresh(self) -> None:
        async with self.operation_scope(self._operation):
            await self._refresh()

    def _acquire_resource(self, uid: UUID) -> None:
        device = self.config.devices[uid]
        path = self.config.info.path
        if path is None:
            raise ValueError("尚未配置模拟器管理程序")
        identity = f"{GAME_TYPE_KEY}:{os.path.normcase(str(path.resolve()))}:{device.info.index}"
        key = hashlib.sha256(identity.encode()).hexdigest()
        directory = Path(tempfile.gettempdir()) / "AUTO-MAS" / "device-locks"
        directory.mkdir(parents=True, exist_ok=True)
        handle = (directory / key).open("a+b")
        try:
            file_lock.acquire(handle)
        except OSError as error:
            handle.close()
            raise DeviceSubscribeError(
                "设备已被其他托管或 MAS 进程占用", usage="其他设备任务"
            ) from error
        self._resources[uid] = handle

    async def _retry_restore(self, uid: UUID, *, phase: RestorePhase) -> None:
        device = self.config.devices[uid]
        backup = device.session.backup
        if not backup:
            return

        index = device.info.index
        driver = self.driver
        await driver.settings.restore(
            index, backup, phase, driver.shutdown_reports.pop(index, None)
        )
        device.session.backup = {}
        await device.commit()
        await config_manager.flush()
        logger.info(f"MuMu 配置已恢复（{phase}）")

    async def _on_device_subscribed(
        self, device_uid: UUID, expect: object | None
    ) -> None:
        if expect is not None and not isinstance(expect, EmulatorExpect):
            raise TypeError("模拟器期望须为 EmulatorExpect")
        self._acquire_resource(device_uid)
        async with self.operation_scope(self._operation):
            device = self.config.devices[device_uid]
            driver = self.driver
            driver.shutdown_reports.pop(device.info.index, None)
            try:
                await self._retry_restore(device_uid, phase="before-task")
            except Exception as error:  # noqa: BLE001 - 恢复失败保留原始备份，允许继续本轮任务
                logger.warning(f"上次配置仍未恢复，保留备份并继续本轮任务：{error}")
            await self._ensure(device_uid)
            if expect is not None:
                if not device.session.backup:
                    device.session.backup = await driver.settings.backup(
                        device.info.index
                    )
                    await device.commit()
                    await config_manager.flush()
                await driver.settings.apply_expect(device.info.index, expect)

    async def _on_device_unsubscribed(
        self, device_uid: UUID, *, phase: RestorePhase = "after-task"
    ) -> None:
        if device_uid not in self._resources:
            return
        try:
            async with self.operation_scope(self._operation):
                await self._retry_restore(device_uid, phase=phase)
        finally:
            handle = self._resources.pop(device_uid, None)
            if handle is not None:
                try:
                    file_lock.release(handle)
                finally:
                    handle.close()

    async def _ensure(self, uid: UUID) -> None:
        """调用方已持有操作锁，直接写入驱动，避免重复获取锁。"""
        index = self.config.devices[uid].info.index
        settings = self.driver.settings
        if self.config.info.stable_mode:
            await settings.apply_stable_mode(index)
        if self.config.info.config_guard:
            changes = self.config.info.baselines.get(str(uid))
            if changes:
                await settings.write(index, changes)

    async def apply_stable_mode(self, uid: UUID, *, ticket: LockTicket) -> list[str]:
        self.check_subscription(uid, ticket)
        async with self.operation_scope(self._operation):
            return await self.driver.settings.apply_stable_mode(
                self.config.devices[uid].info.index
            )

    async def open(
        self, device_uid: UUID, package: str | None = None, *, ticket: LockTicket
    ) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            # 任务订阅已按守卫基准备份，再写入本轮期望。开机不能覆盖该期望。
            if ticket is TRIGGER_TICKET and self.device_usage(device_uid) is None:
                await self._ensure(device_uid)
            driver = self.driver
            await self.set_block_ad(Config.setting.Function.IfBlockAd)
            await driver.open(
                self.config.devices[device_uid].info.index,
                package,
                allow_silence=ticket is not TRIGGER_TICKET,
            )
            await self._refresh()

    async def close(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            await self.driver.close(self.config.devices[device_uid].info.index)
            if ticket is TRIGGER_TICKET and self.device_usage(device_uid) is None:
                await self._ensure(device_uid)
            await self._refresh()

    async def _visible(self, uid: UUID, ticket: LockTicket, visible: bool) -> None:
        self.check_subscription(uid, ticket)
        async with self.operation_scope(self._operation):
            await self.driver.set_visible(self.config.devices[uid].info.index, visible)
            await self._refresh()

    async def show(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        await self._visible(device_uid, ticket, True)

    async def hide(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        await self._visible(device_uid, ticket, False)

    async def minimize(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            await self.driver.set_window_state(
                self.config.devices[device_uid].info.index, minimized=True
            )

    async def maximize(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            await self.driver.set_window_state(
                self.config.devices[device_uid].info.index, minimized=False
            )

    async def launch_app(
        self, device_uid: UUID, package: str, *, ticket: LockTicket
    ) -> None:
        self.check_subscription(device_uid, ticket)
        result = await self.driver.launch_app(
            self.config.devices[device_uid].info.index, package
        )
        if not result.ok:
            raise RuntimeError(f"应用启动失败：{result.reason} {result.diagnostics}")

    async def open_store(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        result = await self.driver.launch_app(
            self.config.devices[device_uid].info.index,
            MUMU_STORE_PACKAGE,
            launch_timeout=STORE_LAUNCH_TIMEOUT,
        )
        if not result.ok:
            raise RuntimeError(
                f"应用商店启动失败：{result.reason} {result.diagnostics}"
            )

    async def create_instance(self, name: str | None = None) -> UUID:
        async with self.operation_scope(self._operation):
            index = await self.driver.create_instance(name)
            await self._refresh()
            return self.config.devices[index].uid

    async def delete_instance(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            device = self.config.devices[device_uid]
            await self.driver.delete_instance(device.info.index)
            self.config.devices.remove(device_uid)
            await self.config.devices.commit()

    async def install_app(
        self, device_uid: UUID, path: Path, *, ticket: LockTicket
    ) -> None:
        self.check_subscription(device_uid, ticket)
        await self.driver.install_app(self.config.devices[device_uid].info.index, path)

    async def overview_statuses(self) -> dict[str, DeviceStatus]:
        return await self.driver.overview_statuses()

    def supports_preview(self, uid: UUID) -> bool:
        _, dll = renderer_sdk(Path(self.resolve_device(uid).manager_path))
        return dll is not None

    async def preview_frame(self, uid: UUID) -> Image.Image:
        device = self.resolve_device(uid)
        return await asyncio.to_thread(
            capture_frame, Path(device.manager_path), int(device.native_index)
        )

    async def device_info(self, uid: UUID) -> DeviceInfo:
        index = self.config.devices[uid].info.index
        return (await self.driver.get_info(index))[index]

    def resolve_device(self, uid: UUID) -> DeviceRef:
        return DeviceRef(
            GAME_TYPE_KEY,
            str(self.config.info.path),
            self.config.devices[uid].info.index,
        )

    def installation_root(self, uid: UUID) -> Path:
        path = self.config.info.path
        if path is None:
            raise ValueError("尚未配置模拟器安装路径")
        return path.parent

    def get_adb_path(self) -> Path | None:
        return self._driver.cli.get_adb_path() if self._driver is not None else None

    async def read_settings(self, uid: UUID) -> InstanceSettings:
        return await self.driver.settings.read(self.config.devices[uid].info.index)

    async def write_settings(
        self,
        uid: UUID,
        changes: dict[str, int],
        expected: dict[str, int | None] | None,
        *,
        ticket: LockTicket,
    ) -> dict[str, int]:
        self.check_subscription(uid, ticket)
        async with self.operation_scope(self._operation):
            return await self.driver.settings.write(
                self.config.devices[uid].info.index, changes, expected
            )

    async def restore_resources(self) -> None:
        for device in list(self.config.devices.values()):
            if not device.session.backup:
                continue
            try:
                self._acquire_resource(device.uid)
            except DeviceSubscribeError:
                continue
            try:
                await self._on_device_unsubscribed(device.uid, phase="startup")
            except Exception as error:  # noqa: BLE001 - 单个实例恢复异常不能阻断其余实例
                logger.warning(f"启动恢复失败，留待下次尝试：{error}")

    async def close_resources(self) -> None:
        if self._version_probe is not None:
            self._version_probe.cancel()
            await asyncio.gather(self._version_probe, return_exceptions=True)
        if self._driver is not None:
            await self._driver.restore_audio()

    async def set_block_ad(self, enabled: bool) -> None:
        await run_in_worker(lambda: apply_host_mode(enabled))
