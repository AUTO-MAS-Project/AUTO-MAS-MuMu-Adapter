"""MuMu 模拟器适配配置。"""

from auto_mas_core import DualKeyCollection, collection, trigger_field
from auto_mas_core.devices import ManagedEmulatorDevice, ManagedEmulatorEntry


class MuMuDevice(ManagedEmulatorDevice):
    @trigger_field("action.open")
    async def on_open(self) -> None:
        """允许取消等待 MuMu 启动，沿用控制器的进程清理与解锁。"""
        await super().on_open()


class MuMuGame(ManagedEmulatorEntry):
    devices: DualKeyCollection[MuMuDevice] = collection(  # pyright: ignore[reportIncompatibleVariableOverride]
        MuMuDevice, collection_type=DualKeyCollection
    )


@MuMuGame.connect(phase="runtime", group="info")
async def rebuild_on_configuration_change(sender, event):
    """驱动捕获的配置改变时重建，名称与设置策略变化沿用当前控制器。"""
    if (
        event.field
        in {"force_kill_before_launch", "force_kill_on_close", "max_wait_time", "path"}
        and event.value != event.old_value
    ):
        await sender._control.rebuild()
