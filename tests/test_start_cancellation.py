import asyncio

import pytest
from app.config.core.manager import ConfigManager
from app.core.background_tasks import BackgroundTaskRegistry
from app.core.game_manager import _GameManager
from auto_mas_core import ConfigCollection
from auto_mas_core.utils import ProcessResult, ProcessRunner

from mumu_adapter.backend import MuMu6Manager
from mumu_adapter.config import MuMuDevice, MuMuGame
from mumu_adapter.control import Control
from mumu_adapter.installation import InstallationConfig, InstallationInfo


@pytest.mark.asyncio
async def test_cancel_start_during_device_info_releases_game(tmp_path, monkeypatch):
    manager = tmp_path / "MuMuManager.exe"
    manager.touch()
    query_started = asyncio.Event()
    query_released = asyncio.Event()
    query_finished = asyncio.Event()

    async def run_process(program, *args, **kwargs):
        if args == ("version",):
            return ProcessResult('{"version":"6.8.8.0"}', "", 0)
        assert args == ("info", "-v", "2")
        query_started.set()
        try:
            await query_released.wait()
        finally:
            query_finished.set()
        return ProcessResult(
            '{"index":2,"name":"MuMu","is_android_started":true}', "", 0
        )

    async def build_backend(self, policy):
        config = InstallationConfig(InstallationInfo(Path=manager, Type="mumu"))
        return MuMu6Manager(config, runtime_policy=policy)

    monkeypatch.setattr(ProcessRunner, "run_process", run_process)
    monkeypatch.setattr(Control, "build_backend", build_backend)
    games = ConfigCollection[MuMuGame].build([MuMuGame])
    await games.activate()
    game_uid = games.add(MuMuGame)
    await games.commit()
    game = games[game_uid]
    device_uid = game.devices.add(MuMuDevice, payload={"info": {"index": "2"}})
    await game.devices.commit()
    control = _GameManager.create_control(config=game, control_class=Control)
    device = game.devices[device_uid]
    background = BackgroundTaskRegistry()
    dispatcher = ConfigManager()
    dispatcher.initialize_triggers(background, max_running=1)
    try:
        uid = dispatcher.submit_trigger(
            device, group="action", field="open", value=True
        )
        await asyncio.wait_for(query_started.wait(), timeout=2)
        assert game.actions_busy
        assert (
            dispatcher.submit_trigger(device, group="action", field="open", value=False)
            == uid
        )

        assert await background.get_group("config-triggers").drain(0.5)
        assert query_finished.is_set()
        assert dispatcher.trigger_result(uid).state == "cancelled"
        assert device.action.open is None
        assert not game.actions_busy
    finally:
        query_released.set()
        await dispatcher.shutdown_triggers()
        await background.shutdown(timeout=2)
        await control.teardown()
