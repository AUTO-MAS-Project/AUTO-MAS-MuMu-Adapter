"""ADB 掉线可恢复，启动失败保留诊断。"""

import asyncio
from pathlib import Path

from auto_mas_core.utils import ProcessResult

from mumu_adapter import applaunch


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
    runner = applaunch.build_adb_runner(Path("adb.exe"), "127.0.0.1:16384")

    assert asyncio.run(runner("shell", "getprop", "sys.boot_completed")) == (0, "1")


def test_missing_android_command_is_not_retried(monkeypatch):
    calls = []

    async def run_process(_program, *args, **_kwargs):
        calls.append(args)
        return ProcessResult("sh: monkey: not found", "", 127)

    monkeypatch.setattr(applaunch.ProcessRunner, "run_process", run_process)
    runner = applaunch.build_adb_runner(Path("adb.exe"), "127.0.0.1:16384")

    result = asyncio.run(runner("shell", "monkey", "-p", "com.example.game", "1"))

    assert result == (127, "sh: monkey: not found")
    assert len(calls) == 1


def test_boot_timeout_reports_the_missing_adb_executable(monkeypatch):
    async def run_process(*_args, **_kwargs):
        raise FileNotFoundError("adb executable is missing")

    monkeypatch.setattr(applaunch.ProcessRunner, "run_process", run_process)
    runner = applaunch.build_adb_runner(Path("adb.exe"), "")

    result = asyncio.run(
        applaunch.ensure_app_running(
            runner, "com.example.game", boot_timeout=0, launch_timeout=0
        )
    )

    assert not result.ok
    assert result.reason == "boot-timeout"
    assert "adb executable is missing" in result.detail
