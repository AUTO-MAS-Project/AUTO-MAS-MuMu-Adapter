"""以 MuMuManager 命令边界验证 dev3 受控设置和恢复流程。"""

import asyncio
import json
from pathlib import Path

import pytest
import pytest_asyncio
from auto_mas_core.adapters.game import TRIGGER_TICKET, DeviceSubscribeError
from auto_mas_core.devices import EmulatorExpect, SettingsConflictError
from auto_mas_core.utils import ProcessResult, ProcessRunner

from mumu_adapter.config import MuMuGame
from mumu_adapter.control import Control


@pytest_asyncio.fixture
async def instance(tmp_path, monkeypatch):
    manager = tmp_path / "MuMuManager.exe"
    manager.touch()
    game = MuMuGame.build(info={"path": manager})
    await game.activate()
    control = Control(game)
    uid = game.devices.add(control.device_type, payload={"info": {"index": "0"}})
    await game.devices.commit()
    state = {
        "resolution_mode": "tablet.3",
        "resolution_width": "1280",
        "resolution_height": "720",
        "resolution_dpi": "240",
        "performance_mode": "middle",
        "performance_cpu.middle": "4",
        "performance_mem.middle": "1.5",
        "max_frame_rate": "60",
        "renderer_strategy": "perf",
    }
    writes = []

    async def run(program, *args, **kwargs):
        assert program == manager
        if args == ("version",):
            return ProcessResult("{}", "", 0)
        assert args[:3] == ("setting", "-v", "0")
        if "-p" in args:
            restored = json.loads(Path(args[-1]).read_text(encoding="utf-8"))
            writes.append(restored)
            if len(writes) == 2:
                return ProcessResult('{"errcode":-12}', "", 1)
            state.clear()
            state.update(restored)
        elif "-val" in args:
            changes = dict(zip(args[4::4], args[6::4], strict=True))
            writes.append(changes)
            state.update(changes)
        return ProcessResult(json.dumps(state), "", 0)

    monkeypatch.setattr(ProcessRunner, "run_process", run)
    try:
        yield control, uid, writes
    finally:
        await control.close_resources()


@pytest.mark.asyncio
async def test_saved_baseline_excludes_presets_and_conflicts_do_not_write(instance):
    control, uid, writes = instance
    ticket = TRIGGER_TICKET
    baseline = await control.capture_baseline(uid, ticket=ticket)
    assert baseline == {"fps": 60}
    with pytest.raises(SettingsConflictError):
        await control.save_settings(uid, {"cpu": 6}, {"cpu": 2}, ticket=ticket)
    assert not writes
    assert control.config.info.baselines[str(uid)] == baseline

    saved = await control.save_settings(uid, {"cpu": 6}, {"cpu": 4}, ticket=ticket)
    assert writes == [
        {
            "performance_cpu.custom": "6",
            "performance_mem.custom": "1.500000",
            "performance_mode": "custom",
        }
    ]
    assert saved.values()["memoryMb"] == 1536
    assert saved.values()["cpu"] == 6
    assert control.config.info.baselines[str(uid)] == {"fps": 60, "cpu": 6}


@pytest.mark.asyncio
async def test_restore_failure_releases_lock_and_retries_original_backup(instance):
    control, uid, writes = instance
    expect = EmulatorExpect(width=1920, height=1080, vram_strategy=("auto", "perf"))
    await control._on_device_subscribed(uid, expect)
    try:
        assert writes == [
            {
                "resolution_mode": "custom",
                "resolution_width.custom": "1920",
                "resolution_height.custom": "1080",
            }
        ]
        device = control.config.devices[uid]
        original = dict(device.session.backup)
        assert original["resolution_mode"] == "tablet.3"
        with pytest.raises(DeviceSubscribeError):
            await Control(control.config)._on_device_subscribed(uid, None)
    finally:
        with pytest.raises(RuntimeError, match="stage=restore-settings"):
            await control._on_device_unsubscribed(uid)
    assert device.session.backup == original
    await asyncio.wait_for(control.restore_resources(), 3)
    assert writes[1:] == [original, original]
    assert device.session.backup == {}
    assert not control.busy


@pytest.mark.asyncio
async def test_stable_settings_preserve_allowed_renderer_and_skip_repeated_writes(
    instance,
):
    control, uid, writes = instance
    changed = await control.apply_stable_mode(uid, ticket=TRIGGER_TICKET)
    assert changed == [
        "keepAlive",
        "highFrameRate",
        "verticalSync",
        "displayFps",
        "autoRotate",
    ]
    assert "renderer_strategy" not in writes[0]
    assert await control.apply_stable_mode(uid, ticket=TRIGGER_TICKET) == []
    assert len(writes) == 1
