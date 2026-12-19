"""验证会进任务异常的 MuMu 脱敏诊断。"""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import pytest
from app.utils.common.process import runner as process_runner
from auto_mas_core.devices import DeviceStatus, EmulatorRuntimePolicy
from auto_mas_core.utils import ProcessResult, ProcessRunner

from mumu_adapter import applaunch
from mumu_adapter.cli import MuMuCli
from mumu_adapter.config import MuMuGame
from mumu_adapter.driver import MuMuDriver
from mumu_adapter.master_mode import MUMU_MODE_COMPONENTS


def make_driver(
    tmp_path: Path, *, silent: bool = False, block_ads: bool = False
) -> MuMuDriver:
    manager = tmp_path / "MuMuManager.exe"
    manager.touch()
    game = MuMuGame.build(info={"path": manager})
    policy = EmulatorRuntimePolicy(
        silence_enabled=lambda: silent,
        block_ads_enabled=lambda: block_ads,
        resource_path=tmp_path,
    )
    return MuMuDriver(game.info, policy)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "root_shell_state", ["normal", "creating", "running", "late_handle"]
)
async def test_open_proceeds_after_ad_command_timeout_with_scoped_cleanup(
    tmp_path, monkeypatch, root_shell_state
):
    driver = make_driver(tmp_path, block_ads=True)
    run_process = ProcessRunner.run_process
    started_commands = []

    async def stalled_communication():
        await asyncio.Future()

    shell_process = SimpleNamespace(communicate=stalled_communication)
    stop_process = AsyncMock()

    async def run_with_online_device(program, *args, **kwargs):
        if args == ("info", "-v", "1"):
            return ProcessResult(
                '{"index":"1","name":"test","is_android_started":true,'
                '"adb_host_ip":"127.0.0.1","adb_port":5557}',
                "",
                0,
            )
        if args[:1] == ("sh",) and root_shell_state == "normal":
            return ProcessResult(
                "new state: disabled\n" * len(MUMU_MODE_COMPONENTS), "", 0
            )
        # 只缩短已有的截止时间。未设置时仍会复现创建进程一直不返回。
        if kwargs.get("deadline") is not None:
            kwargs["deadline"] = time.monotonic() + 0.05
        return await run_process(program, *args, **kwargs)

    async def stalled_creation(program, *args, **_kwargs):
        if program == "taskkill":
            started_commands.append("taskkill")
        elif args[0] == "adb":
            started_commands.append(args[-1])
        else:
            assert args[0] == "sh"
            started_commands.append("sh")
            if root_shell_state == "running":
                return shell_process
            # 模拟创建晚于截止时间才返回，可能拿到句柄，也可能失败。
            await asyncio.sleep(0.15)
            if root_shell_state == "late_handle":
                return shell_process
            raise OSError("root shell process was not created")
        await asyncio.Future()

    monkeypatch.setattr(ProcessRunner, "run_process", run_with_online_device)
    monkeypatch.setattr(process_runner, "create_subprocess", stalled_creation)
    monkeypatch.setattr(process_runner, "stop_process", stop_process)

    info = await asyncio.wait_for(driver.open("1"), timeout=1)

    assert info.status == DeviceStatus.ONLINE
    last_command = "app.lawnchair" if root_shell_state == "normal" else "sh"
    assert started_commands == ["deny", "com.mumu.store", last_command]
    if root_shell_state in {"running", "late_handle"}:
        stop_process.assert_awaited_once_with(
            shell_process, kill_tree=True, deadline=ANY
        )
    else:
        stop_process.assert_not_awaited()


@pytest.mark.asyncio
async def test_partial_instance_list_aborts_enumeration(tmp_path, monkeypatch):
    driver = make_driver(tmp_path)

    async def run_process(*args, **kwargs):
        return ProcessResult('{"0":{"index":0,"name":"kept"},"1":{"index":1}}', "", 0)

    monkeypatch.setattr(ProcessRunner, "run_process", run_process)
    with pytest.raises(ValueError, match="不完整"):
        await driver.get_info()


def test_settings_failure_reports_codes_without_payload(tmp_path, monkeypatch):
    driver = make_driver(tmp_path)
    private = "private-instance-name"
    commands = []

    async def run_process(program, *args, **kwargs):
        commands.append(args[0])
        if args[0] == "version":
            return ProcessResult('{"version":"6.8.8.0"}', "", 0)
        return ProcessResult(
            '{"errcode":-12,"name":"' + private + '"}', "D:/Private/mumu", 4294967284
        )

    monkeypatch.setattr(ProcessRunner, "run_process", run_process)
    asyncio.run(driver.cli.probe_version())
    for _ in range(2):
        with pytest.raises(RuntimeError) as error:
            asyncio.run(driver.settings.backup("1"))
        detail = str(error.value)
        assert "stage=read-settings" in detail
        assert "mumu=6.8.8.0" in detail
        assert "returncode=4294967284" in detail
        assert "errcode=-12" in detail
        assert private not in detail
        assert "D:/Private" not in detail
    assert commands == ["version", "setting", "setting"]


@pytest.mark.parametrize("operation", ("close", "show"))
def test_failed_status_probe_is_not_reported_as_success(
    tmp_path, monkeypatch, operation
):
    driver = make_driver(tmp_path)
    commands = []

    async def run_process(program, *args, **kwargs):
        commands.append(args[0])
        if args[0] == "version":
            return ProcessResult('{"version":"6.8.8.0"}', "", 0)
        return ProcessResult("invalid JSON", "", 0)

    monkeypatch.setattr(ProcessRunner, "run_process", run_process)
    call = driver.close("1") if operation == "close" else driver.set_visible("1", True)
    with pytest.raises(RuntimeError, match=r"status=UNKNOWN, probe=invalid-json"):
        asyncio.run(call)
    assert commands == ["info"]


def test_close_already_offline_stays_noop(tmp_path, monkeypatch):
    driver = make_driver(tmp_path)

    async def run_process(program, *args, **kwargs):
        assert args == ("info", "-v", "1")
        return ProcessResult(
            '{"index":"1","name":"test","is_process_started":false}', "", 0
        )

    monkeypatch.setattr(ProcessRunner, "run_process", run_process)
    assert asyncio.run(driver.close("1")) == DeviceStatus.OFFLINE


def test_app_failure_summary_keeps_adb_address_local():
    adb_address = "127.0.0.1:16416"

    async def offline(*args, **kwargs):
        return 1, f"adb.exe: device '{adb_address}' not found"

    result = asyncio.run(
        applaunch.ensure_app_running(
            offline,
            "com.example.game",
            cli=MuMuCli(Path("MuMuManager.exe"), 1),
            idx="1",
            boot_timeout=0,
            launch_timeout=0,
        )
    )
    assert result.reason == "boot-timeout"
    assert adb_address in result.detail
    assert "adb=connection-lost" in result.diagnostics
    assert adb_address not in result.diagnostics


def test_optional_window_hide_during_boot_preserves_probe_fallback(
    tmp_path, monkeypatch
):
    driver = make_driver(tmp_path)

    async def run_process(program, *args, **kwargs):
        assert args == ("info", "-v", "1")
        return ProcessResult("invalid JSON", "", 0)

    monkeypatch.setattr(ProcessRunner, "run_process", run_process)
    assert (
        asyncio.run(driver.set_visible("1", False, require_known_status=False))
        == DeviceStatus.UNKNOWN
    )


def test_startup_waits_for_online_after_window_hide_fails(tmp_path, monkeypatch):
    driver = make_driver(tmp_path, silent=True)
    launch_requested = False
    hide_attempts = 0
    android_status_after_hide = iter((False,))

    async def run_process(program, *args, **kwargs):
        nonlocal launch_requested, hide_attempts
        if args[0] == "info":
            android_started = hide_attempts > 0 and next(
                android_status_after_hide, True
            )
            return ProcessResult(
                json.dumps(
                    {
                        "index": "1",
                        "name": "test",
                        "is_process_started": launch_requested,
                        "is_android_started": android_started,
                        "adb_host_ip": "127.0.0.1",
                        "adb_port": 5557,
                    }
                ),
                "",
                0,
            )
        if args[0] in ("setting", "sh"):
            return ProcessResult("", "", 0)
        if args == ("control", "-v", "1", "launch"):
            launch_requested = True
            return ProcessResult("", "", 0)
        if args == ("control", "-v", "1", "hide_window"):
            hide_attempts += 1
            return ProcessResult("", "", 3221225477)
        pytest.fail(f"意外的 MuMu 命令: {args}")

    async def existing_manager_window():
        return 1

    async def no_audio_processes(idx):
        return []

    monkeypatch.setattr(ProcessRunner, "run_process", run_process)
    monkeypatch.setattr(
        "mumu_adapter.process.find_manager_window", existing_manager_window
    )
    monkeypatch.setattr("mumu_adapter.process.resolve_audio_pids", no_audio_processes)

    info = asyncio.run(asyncio.wait_for(driver.open("1"), timeout=10))
    assert info.status == DeviceStatus.ONLINE
    assert hide_attempts == 1


def test_outer_timeout_preserves_interrupt_stage(tmp_path, monkeypatch):
    driver = make_driver(tmp_path)

    async def run_process(program, *args, **kwargs):
        assert args == ("info", "-v", "1")
        await asyncio.Event().wait()

    monkeypatch.setattr(ProcessRunner, "run_process", run_process)

    async def close():
        await asyncio.wait_for(driver.close("1"), timeout=0.03)

    with pytest.raises(TimeoutError) as error:
        asyncio.run(close())
    assert isinstance(error.value.__cause__, asyncio.CancelledError)
    assert "stage=read-info" in str(error.value.__cause__)


def test_app_install_error_summary_uses_known_codes():
    assert (
        applaunch.adb_output_kind(
            1,
            "adb: failed to install C:/private.apk: Failure [INSTALL_FAILED_VERSION_DOWNGRADE]",
        )
        == "INSTALL_FAILED_VERSION_DOWNGRADE"
    )
    assert (
        applaunch.adb_output_kind(
            1, "adb: failed to install C:/INSTALL_FAILED_PRIVATE.apk"
        )
        == "adb-error"
    )


def test_android_not_ready_is_distinct_from_adb_failure():
    async def booting(*args, **kwargs):
        return 0, "0"

    result = asyncio.run(
        applaunch.ensure_app_running(
            booting,
            "com.example.game",
            cli=MuMuCli(Path("MuMuManager.exe"), 1),
            idx="1",
            boot_timeout=0,
            launch_timeout=0,
        )
    )
    assert result.reason == "boot-timeout"
    assert "adb=android-not-ready, returncode=0" in result.diagnostics


def test_diagnostics_probe_failure_preserves_command_error(tmp_path, monkeypatch):
    driver = make_driver(tmp_path)

    async def run_process(program, *args, **kwargs):
        if args[0] == "version":
            raise RuntimeError("desktop process unavailable")
        return ProcessResult('{"errcode":-12}', "", 4294967284)

    monkeypatch.setattr(ProcessRunner, "run_process", run_process)
    asyncio.run(driver.cli.probe_version())
    with pytest.raises(RuntimeError, match="errcode=-12"):
        asyncio.run(driver.settings.backup("1"))


def test_known_cli_error_does_not_wait_for_diagnostics(tmp_path, monkeypatch):
    driver = make_driver(tmp_path)

    async def check():
        pending_probe = asyncio.Event()

        async def run_process(program, *args, **kwargs):
            if args[0] == "version":
                pending_probe.set()
                await asyncio.Event().wait()
            return ProcessResult('{"errcode":-12}', "", 4294967284)

        monkeypatch.setattr(ProcessRunner, "run_process", run_process)
        probe = asyncio.create_task(driver.cli.probe_version())
        try:
            await asyncio.wait_for(pending_probe.wait(), timeout=2)
            with pytest.raises(RuntimeError, match=r"mumu=unknown.*errcode=-12"):
                await asyncio.wait_for(driver.settings.backup("1"), timeout=1)
        finally:
            probe.cancel()
            with pytest.raises(asyncio.CancelledError):
                await probe

    asyncio.run(check())


def test_transient_desktop_transport_failure_allows_next_status_probe(
    tmp_path, monkeypatch
):
    driver = make_driver(tmp_path)
    attempts = 0

    async def run_process(program, *args, **kwargs):
        nonlocal attempts
        assert args == ("info", "-v", "1")
        attempts += 1
        if attempts == 1:
            raise RuntimeError("desktop worker did not start process")
        return ProcessResult(
            '{"index":"1","name":"test","is_process_started":false}', "", 0
        )

    monkeypatch.setattr(ProcessRunner, "run_process", run_process)
    assert asyncio.run(driver.get_status("1")) == DeviceStatus.ERROR
    assert asyncio.run(driver.get_status("1")) == DeviceStatus.OFFLINE


#: adb server 自己起不来时的真实输出（1999 那套 MuMu 的 adb.exe 被打上低完整性标签后
#: 写不了临时目录里的 adb.log, server 就一直起不来）。这不是「连接过期」, 重连救不回来。
_DAEMON_FAILED_OUTPUT = (
    "adb F 11-28 13:47:43 31824 5020 main.cpp:52] "
    "cannot open D:\\aWa\\AUTO-MAS\\temp\\adb.log: Permission denied\n"
    "could not read ok from ADB Server\n"
    "* failed to start daemon\n"
    "error: cannot connect to daemon"
)


@pytest.mark.parametrize(
    "output",
    (
        _DAEMON_FAILED_OUTPUT,
        "could not read ok from ADB Server",
        "* failed to start daemon",
        "error: cannot connect to daemon",
    ),
)
def test_daemon_start_failure_is_not_a_stale_connection(output):
    assert applaunch.adb_server_failed(output)
    assert not applaunch.is_stale_connection(output)
    assert applaunch.adb_output_kind(1, output) == "adb-error"


def test_daemon_start_failure_hint_points_at_adb_itself():
    hint = applaunch.describe_adb_failure(_DAEMON_FAILED_OUTPUT)
    assert "adb 自己没能启动" in hint
    assert "顶掉了" not in hint


def test_stale_connection_keeps_the_other_emulator_hint():
    hint = applaunch.describe_adb_failure("error: device offline")
    assert "5037 的 server" in hint
    assert "adb 自己没能启动" not in hint
