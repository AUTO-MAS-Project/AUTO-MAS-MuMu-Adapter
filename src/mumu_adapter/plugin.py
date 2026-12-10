"""游戏适配登记；具体控制器资源由配置信号与插件生命周期配对释放。"""

import sys

from auto_mas_core import Config, GameAdapterPlugin, GameTypeDecl, config_manager
from auto_mas_core.adapters.game import game_control_created
from auto_mas_core.utils import get_logger

from .config import GAME_TYPE_KEY, MuMuDevice, MuMuGame
from .control import Control, search
from .discovery import resolve_installation


class Plugin(GameAdapterPlugin):
    game_type_key = GAME_TYPE_KEY
    decl = GameTypeDecl(
        game_class=MuMuGame,
        device_class=MuMuDevice,
        control_class=Control,
        search=search,
        resolve_installation=resolve_installation,
    )

    async def pre_enable(self):
        if sys.platform != "win32":
            raise RuntimeError("此游戏适配仅支持 Windows")

    async def on_enable(self):
        self._controls = {}

        async def remove_control(sender, event):
            await self.remove_control(sender, event)

        self._remove_receiver = remove_control
        game_control_created.connect(self.prepare_created_control, weak=False)
        Config.GameConfig.connect(self._remove_receiver, phase="runtime", kind="remove")
        for entry in self.instances():
            if entry._game_control is not None:
                await self.prepare_created_control(entry, control=entry._control)

    async def prepare_created_control(self, sender, *, control):
        if not isinstance(sender, MuMuGame):
            return
        previous = self._controls.get(sender.uid)
        if previous is control:
            return

        async def rollback():
            if previous is None:
                self._controls.pop(sender.uid, None)
            else:
                self._controls[sender.uid] = previous
            await control.close_resources()

        async def complete():
            if previous is not None:
                await previous.close_resources()
            if self._controls.get(sender.uid) is not control:
                return
            try:
                await control.refresh()
                await control.restore_resources()
            except Exception as error:
                get_logger("游戏适配").warning(
                    f"游戏暂不可用，保留配置和恢复材料：{error}"
                )

        async with config_manager.transaction():
            self._controls[sender.uid] = control
            config_manager.on_rollback(rollback)
            config_manager.on_commit(complete)

    async def remove_control(self, _sender, event):
        if not isinstance(event.entry, MuMuGame):
            return
        control = self._controls.get(event.uid)
        if control is None:
            return

        async def complete():
            if self._controls.get(event.uid) is control:
                self._controls.pop(event.uid)
            await control.close_resources()

        config_manager.on_commit(complete)

    async def on_disable(self):
        await self.on_teardown()

    async def on_fail_cleanup(self, during, lifecycle_context, exc):
        await self.on_teardown()

    async def on_teardown(self):
        game_control_created.disconnect(self.prepare_created_control)
        if hasattr(self, "_remove_receiver"):
            Config.GameConfig.disconnect(
                self._remove_receiver, phase="runtime", kind="remove"
            )
        controls = tuple(getattr(self, "_controls", {}).values())
        if hasattr(self, "_controls"):
            self._controls.clear()
        for control in controls:
            try:
                await control.close_resources()
            except Exception as error:
                get_logger("游戏适配").warning(f"游戏观察资源清理失败：{error}")
