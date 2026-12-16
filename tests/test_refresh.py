"""刷新 MuMu 实例时使用数字编号排序，保留已有实例的身份。"""

from unittest.mock import AsyncMock

import pytest
from auto_mas_core.devices import DeviceInfo, DeviceStatus

from mumu_adapter.config import MuMuGame
from mumu_adapter.control import Control


@pytest.mark.asyncio
async def test_refresh_orders_existing_and_new_devices_by_numeric_index(monkeypatch):
    game = MuMuGame.build()
    await game.activate()
    control = Control(game)
    driver = AsyncMock()
    monkeypatch.setattr(control, "_driver", driver)

    for index in ("10", "2", "3"):
        game.devices.add(control.device_type, payload={"info": {"index": index}})
    await game.devices.commit()
    existing = {device.info.index: device.uid for device in game.devices.values()}

    driver.get_info.return_value = {
        index: DeviceInfo(f"MuMu-{index}", DeviceStatus.OFFLINE, "")
        for index in ("10", "0", "2")
    }
    await control.refresh()

    assert [device.info.index for device in game.devices.values()] == ["0", "2", "10"]
    assert game.devices["2"].uid == existing["2"]
    assert game.devices["10"].uid == existing["10"]
