import asyncio

import pytest
from app.config.core.manager import ConfigManager
from app.core.background_tasks import BackgroundTaskRegistry
from app.core.game_manager import _GameManager
from auto_mas_core import ConfigCollection
from auto_mas_core.utils import ProcessResult, ProcessRunner

from mumu_adapter import process
from mumu_adapter.config import MuMuDevice, MuMuGame
from mumu_adapter.control import Control


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_command", ["info", "setting"])
async def test_cancel_start_waits_only_for_settings_write(
    tmp_path, monkeypatch, blocked_command
):
    manager = tmp_path / "MuMuManager.exe"
    manager.touch()
    command_started = asyncio.Event()
    command_released = asyncio.Event()
    command_finished = asyncio.Event()

    async def run_process(program, *args, **kwargs):
        if args == ("version",):
            return ProcessResult('{"version":"6.8.8.0"}', "", 0)
        if blocked_command == "setting" and args == ("info", "-v", "2"):
            return ProcessResult(
                '{"index":2,"name":"MuMu","is_process_started":false}', "", 0
            )
        if blocked_command == "setting":
            assert kwargs["timeout"] <= 30
            assert kwargs["deadline"] is not None
            assert args == ("setting", "-v", "2", "-k", "app_keptlive", "-val", "false")
        else:
            assert args == ("info", "-v", "2")
        command_started.set()
        try:
            await command_released.wait()
        finally:
            command_finished.set()
        return ProcessResult("", "", 0)

    async def find_manager_window():
        return None

    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(ProcessRunner, "run_process", run_process)
    monkeypatch.setattr(process, "find_manager_window", find_manager_window)
    games = ConfigCollection[MuMuGame].build([MuMuGame])
    await games.activate()
    game_uid = games.add(MuMuGame, payload={"info": {"path": str(manager)}})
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
        await asyncio.wait_for(command_started.wait(), timeout=2)
        assert game.actions_busy
        assert (
            dispatcher.submit_trigger(device, group="action", field="open", value=False)
            == uid
        )

        group = background.get_group("config-triggers")
        if blocked_command == "setting":
            assert not await group.drain(0.05)
            assert not command_finished.is_set()
            assert game.actions_busy
            assert background.public_result(uid).state == "cancelling"
            command_released.set()

        assert await group.drain(0.5)
        assert command_finished.is_set()
        assert background.public_result(uid).state == "cancelled"
        assert device.action.open is None
        assert not game.actions_busy
    finally:
        command_released.set()
        await asyncio.wait_for(dispatcher.shutdown_triggers(), timeout=2)
        await background.shutdown(timeout=2)
        await control.close_resources()
