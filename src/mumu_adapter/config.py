"""MuMu 模拟器适配配置。"""

from pathlib import Path

from auto_mas_core import DualKeyCollection, collection
from auto_mas_core.devices import ManagedEmulatorDevice, ManagedEmulatorEntry
from pydantic import Field, field_validator


class MuMuDevice(ManagedEmulatorDevice):
    pass


class MuMuGame(ManagedEmulatorEntry):
    class Info(ManagedEmulatorEntry.Info):
        @field_validator("path", mode="before")
        @classmethod
        def _manager_path(cls, value: object) -> object:
            from .discovery import resolve_installation

            if isinstance(value, (str, Path)):
                return resolve_installation(str(value)) or value
            return value

    info: Info = Field(default_factory=Info)  # pyright: ignore[reportIncompatibleVariableOverride]
    devices: DualKeyCollection[MuMuDevice] = collection(  # type: ignore[assignment]  # pyright: ignore[reportIncompatibleVariableOverride]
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
        from auto_mas_core.host.core import GameManager

        await GameManager.rebuild_control(sender)


GAME_TYPE_KEY = "mumu"
