"""MuMu 启动策略、ADB 重连与启动诊断。"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from auto_mas_core.adapters.game import TRIGGER_TICKET
from auto_mas_core.devices import DeviceInfo, DeviceStatus
from auto_mas_core.host import utils as host_utils
from auto_mas_core.utils import ProcessResult

from mumu_adapter import applaunch, process
from mumu_adapter.cli import MuMuCli
from mumu_adapter.config import MuMuGame
from mumu_adapter.control import Control


@pytest.mark.asyncio
@pytest.mark.parametrize("silent", [True, False])
async def test_only_task_launch_follows_silent_mode(tmp_path, monkeypatch, silent):
    manager = tmp_path / "MuMuManager.exe"
    manager.touch()
    game = MuMuGame.build(info={"path": manager, "force_kill_before_launch": False})
    await game.activate()
    control = Control(game)
    uid = game.devices.add(control.device_type, payload={"info": {"index": "1"}})
    await game.devices.commit()
    config = MagicMock()
    config.setting.Function.IfSilence = silent
    config.setting.Function.IfBlockAd = False
    config.resource_path = tmp_path
    monkeypatch.setattr("mumu_adapter.control.Config", config)
    monkeypatch.setattr(control, "set_block_ad", AsyncMock())
    monkeypatch.setattr(process, "find_manager_window", AsyncMock(return_value=1))
    monkeypatch.setattr("mumu_adapter.master_mode.apply_desktop_mode", AsyncMock())
    monkeypatch.setattr(MuMuCli, "probe_version", AsyncMock())
    driver = control.driver
    monkeypatch.setattr(driver.cli, "run", AsyncMock())
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    statuses = [DeviceStatus.OFFLINE, DeviceStatus.STARTING, DeviceStatus.ONLINE]
    monkeypatch.setattr(driver, "get_status", AsyncMock(side_effect=statuses * 2))
    info = DeviceInfo("MuMu-1", DeviceStatus.ONLINE, "")
    monkeypatch.setattr(driver, "get_info", AsyncMock(return_value={"1": info}))
    hide = AsyncMock()
    audio_pids = AsyncMock(return_value=[])
    monkeypatch.setattr(driver, "set_visible", hide)
    monkeypatch.setattr(process, "IS_WINDOWS", True)
    monkeypatch.setattr(process, "resolve_audio_pids", audio_pids)

    await control.open(uid, ticket=TRIGGER_TICKET)
    hide.assert_not_awaited()
    audio_pids.assert_not_awaited()

    ticket = await game.lock_s(cascade=False)
    try:
        control._subs[uid] = SimpleNamespace(ticket=ticket, usage="task")
        await control.open(uid, ticket=ticket)
    finally:
        control._subs.pop(uid, None)
        await game.unlock(ticket)
        await control.close_resources()
    if silent:
        hide.assert_awaited_once_with("1", False, require_known_status=False)
        audio_pids.assert_awaited_once_with("1")
    else:
        hide.assert_not_awaited()
        audio_pids.assert_not_awaited()


def test_offline_device_recovers_with_default_cooldown(monkeypatch):
    failed = False
    recovered = False

    async def run_process(_program, *args, **_kwargs):
        nonlocal failed, recovered
        if args[0] == "disconnect":
            recovered = failed
            return ProcessResult("disconnected", "", 0)
        if args[0] == "connect":
            return ProcessResult("connected", "", 0)
        if recovered:
            return ProcessResult("1", "", 0)
        failed = True
        return ProcessResult("error: device offline", "", 1)

    monkeypatch.setattr(applaunch.ProcessRunner, "run_process", run_process)
    runner = applaunch.AdbClient(Path("adb.exe"), "127.0.0.1:16384")

    assert asyncio.run(runner.run("shell", "getprop", "sys.boot_completed")) == (0, "1")


def test_missing_android_command_is_not_retried(monkeypatch):
    calls = []

    async def run_process(_program, *args, **_kwargs):
        calls.append(args)
        return ProcessResult("sh: monkey: not found", "", 127)

    monkeypatch.setattr(applaunch.ProcessRunner, "run_process", run_process)
    runner = applaunch.AdbClient(Path("adb.exe"), "127.0.0.1:16384")

    result = asyncio.run(runner.run("shell", "monkey", "-p", "com.example.game", "1"))

    assert result == (127, "sh: monkey: not found")
    assert len(calls) == 1


def test_boot_timeout_reports_the_missing_adb_executable(monkeypatch):
    async def run_process(*_args, **_kwargs):
        raise FileNotFoundError("adb executable is missing")

    monkeypatch.setattr(applaunch.ProcessRunner, "run_process", run_process)
    runner = applaunch.AdbClient(Path("adb.exe"), "")

    result = asyncio.run(
        applaunch.ensure_app_running(
            runner.run,
            "com.example.game",
            cli=MuMuCli(Path("MuMuManager.exe"), 1),
            idx="1",
            boot_timeout=0,
            launch_timeout=0,
        )
    )

    assert not result.ok
    assert result.reason == "boot-timeout"
    assert "adb executable is missing" in result.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("running, expected", [(False, "launched"), (True, "resumed")])
async def test_open_online_instance_launches_app_without_restarting(
    tmp_path, monkeypatch, running, expected
):
    manager = tmp_path / "MuMuManager.exe"
    manager.touch()
    game = MuMuGame.build(info={"path": manager})
    await game.activate()
    control = Control(game)
    package = "com.example.game"
    commands = []

    async def run(program, *args, **kwargs):
        commands.append(args)
        if program == manager:
            if args[0] == "info":
                return ProcessResult(
                    'log:{"code":0}\n{"index":2,"name":"test","is_android_started":true,'
                    '"adb_host_ip":"127.0.0.1","adb_port":5559}',
                    "",
                    0,
                )
            assert args[0] in ("version", "sh") or args == (
                "control",
                "-v",
                "2",
                "app",
                "launch",
                "-pkg",
                package,
            )
            return ProcessResult("", "", 0)
        assert args[:3] == ("-s", "127.0.0.1:5559", "shell")
        outputs = {
            "getprop": "1",
            "pm": "package:/base.apk",
            "pidof": "123" if running else "",
            "cmd": f"{package}/.Main",
            "dumpsys": f"mResumedActivity: {package}/.Main"
            if any(cmd[0] == "control" for cmd in commands)
            else "",
        }
        return ProcessResult(outputs.get(args[3], ""), "", 0)

    config = MagicMock()
    config.setting.Function.IfBlockAd = False
    monkeypatch.setattr("mumu_adapter.control.Config", config)
    monkeypatch.setattr(applaunch.ProcessRunner, "run_process", run)
    try:
        info = await asyncio.wait_for(control.driver.open("2", package), 2)
    finally:
        await control.close_resources()
    assert info.app_launch == expected
    assert [args for args in commands if args[0] == "control"] == [
        ("control", "-v", "2", "app", "launch", "-pkg", package)
    ]
    assert {args[3] for args in commands if args[0] == "-s"} >= {"monkey", "am"}


@pytest.mark.asyncio
async def test_cleanup_waits_for_inflight_mute_and_restores_audio(
    tmp_path, monkeypatch
):
    manager = tmp_path / "MuMuManager.exe"
    manager.touch()
    game = MuMuGame.build(info={"path": manager})
    await game.activate()
    control = Control(game)
    probing, muting, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def probe(cli):
        probing.set()
        await asyncio.Event().wait()

    async def mute(pids):
        assert pids == {42}
        muting.set()
        await finish.wait()
        return {42: False}

    restore = AsyncMock(return_value=[42])
    monkeypatch.setitem(
        vars(host_utils),
        "audio",
        SimpleNamespace(mute_once=mute, restore_processes=restore),
    )
    monkeypatch.setattr(process, "IS_WINDOWS", True)
    monkeypatch.setattr(process, "resolve_audio_pids", AsyncMock(return_value=[42]))
    monkeypatch.setattr(MuMuCli, "probe_version", probe)
    states = control.driver._audio_mute_states
    await process.apply_launch_audio_mute(states, "0", silence_enabled=lambda: True)
    await asyncio.wait_for(asyncio.gather(probing.wait(), muting.wait()), 2)
    task = states["0"].task
    cleanup = asyncio.create_task(control.close_resources())
    try:
        async with asyncio.timeout(2):
            while not task.cancelling():
                await asyncio.sleep(0)
        assert not cleanup.done()
    finally:
        finish.set()
        await asyncio.wait_for(cleanup, 2)
    assert control._version_probe.cancelled()
    assert task.done() and not states
    restore.assert_awaited_once_with({42: False})
