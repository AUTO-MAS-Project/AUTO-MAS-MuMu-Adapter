#   AUTO-MAS: A Multi-Script, Multi-Config Management and Automation Software
#   Copyright © 2025-2026 AUTO-MAS Team

#   This file is part of AUTO-MAS.

#   AUTO-MAS is free software: you can redistribute it and/or modify
#   it under the terms of the GNU Affero General Public License as
#   published by the Free Software Foundation, either version 3 of
#   the License, or (at your option) any later version.

#   AUTO-MAS is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty
#   of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See
#   the GNU Affero General Public License for more details.

#   You should have received a copy of the GNU Affero General Public License
#   along with AUTO-MAS. If not, see <https://www.gnu.org/licenses/>.

#   Contact: DLmaster_361@163.com
"""MuMu 实例设置、任务期望与原始设置备份。"""

import json
import math
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from auto_mas_core.devices import (
    EmulatorExpect,
    FieldValue,
    InstanceSettings,
    SettingsConflictError,
)
from auto_mas_core.utils import get_logger

from .cli import MuMuCli
from .stability import BOOLEAN_SETTINGS, STRATEGY_KEY, stable_changes

logger = get_logger("MuMu 实例设置")
RestorePhase = Literal["startup", "before-task", "after-task"]


@dataclass(frozen=True)
class ShutdownReport:
    outcome: str
    observed_at: float


_RANGES: dict[str, tuple[int, int]] = {
    "width": (160, 4096),
    "height": (160, 4096),
    "dpi": (80, 640),
    "cpu": (1, 64),
    "memoryMb": (512, 65536),
    "fps": (1, 240),
}


#: 当前生效值的裸键。CPU / 内存没有裸键。
_EFFECTIVE_KEYS = {
    "width": "resolution_width",
    "height": "resolution_height",
    "dpi": "resolution_dpi",
    "fps": "max_frame_rate",
}

#: 写入用的键。分辨率三项和 CPU / 内存两项分属两个 mode 闸门。
_WRITE_KEYS = {
    "width": "resolution_width.custom",
    "height": "resolution_height.custom",
    "dpi": "resolution_dpi.custom",
    "cpu": "performance_cpu.custom",
    "memoryMb": "performance_mem.custom",
    "fps": "max_frame_rate",
}

#: 哪些字段受哪个 mode 闸门控制。写它们就得把 mode 一起切到 custom。
_MODE_GATES = {
    "resolution_mode": ("width", "height", "dpi"),
    "performance_mode": ("cpu", "memoryMb"),
}

_MB_PER_GB = 1024

#: 读取当前设置所需的键。
_SETTINGS_KEYS: tuple[str, ...] = tuple(_EFFECTIVE_KEYS.values()) + (
    "resolution_mode",
    "performance_mode",
    "performance_cpu.custom",
    "performance_mem.custom",
)

#: MuMu 6 内置的性能档位。设备表一次读完时把它们的 CPU / 内存键顺手带上，
#: 免得为了「当前档位到底是几核」再起一个子进程；不认识的档位仍然会补问一次。
_KNOWN_TIERS = ("low", "middle", "high")
_TIER_KEYS = [
    f"performance_{kind}.{tier}" for tier in _KNOWN_TIERS for kind in ("cpu", "mem")
]


def _tier_keys(performance_mode: str) -> tuple[str, str]:
    return f"performance_cpu.{performance_mode}", f"performance_mem.{performance_mode}"


def _as_int(raw: Any) -> int | None:
    """拒绝布尔值和包含小数的值。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    return None


def validate_changes(changes: dict[str, Any]) -> dict[str, int]:
    """校验并归一化一批改动。非法输入直接抛，带上人能读的原因。"""
    if not changes:
        raise ValueError("没有要修改的设置项")

    cleaned: dict[str, int] = {}
    for name, raw in changes.items():
        if name not in _RANGES:
            raise ValueError(f"未知的设置项: {name}")
        value = _as_int(raw)
        if value is None:
            raise ValueError(f"设置项 {name} 需要一个整数")
        low, high = _RANGES[name]
        if not low <= value <= high:
            raise ValueError(f"设置项 {name} 超出可接受范围 {low}~{high}: {value}")
        cleaned[name] = value

    # 成对修改宽高，保证得到用户指定的分辨率。
    if ("width" in cleaned) != ("height" in cleaned):
        raise ValueError("分辨率的宽和高必须同时提供")

    return cleaned


def detect_conflicts(
    current: InstanceSettings, expected: dict[str, Any], changing: list[str]
) -> list[str]:
    """比对「表单打开时看到的值」和「现在文件里的值」，只看要改的字段。

    ``expected`` 里没有的字段不参与比对——批量设置就是这么绕过冲突检查的：
    用户明确要求把所有实例设成同一组值，本来就是覆盖。
    """
    now = current.values()
    changed: list[str] = []
    for name in changing:
        if name not in expected:
            continue
        if now.get(name) != _as_int(expected[name]):
            changed.append(name)
    return changed


def _to_float(raw: object) -> float | None:
    """MuMu 把数值全当字符串返回，而且常带小数（``"1280.000000"``）。"""
    if raw is None:
        return None
    try:
        value = float(str(raw))
    except (TypeError, ValueError):
        return None
    # NaN / inf 后面 round() 会抛，这里就挡掉
    if not math.isfinite(value):
        return None
    return value


def _to_int(raw: object) -> int | None:
    value = _to_float(raw)
    return None if value is None else round(value)


def _gb_to_mb(raw: object) -> int | None:
    """GB 浮点 → MB。

    **必须先乘再取整。** 先把 GB 取整会让所有非整数档位全错：
    1.5 GB 会被读成 2 GB = 2048 MB，而正确答案是 1536 MB——
    显示出来的值既不是实际值，也对不上拒绝提示里列的档位表。
    """
    value = _to_float(raw)
    return None if value is None else round(value * _MB_PER_GB)


def parse_mem_list(raw: str | None) -> list[int]:
    """把 ``performance_mem.list`` 解析成允许的 MB 档位。

    原文形如 ``[0.750000,1.000000,...](best=6.000000)``，单位是 GB。
    """
    if not raw:
        return []
    head, _, _ = str(raw).partition("]")
    body = head.lstrip("[")
    values: list[int] = []
    for chunk in body.split(","):
        value = _gb_to_mb(chunk.strip())
        if value is not None:
            values.append(value)
    return values


@dataclass
class MuMuSettings:
    cli: MuMuCli

    async def _setting_get(self, idx: str, keys: list[str]) -> dict[str, str]:
        """读一批设置键。读不出或解析失败返回空字典。"""
        args: list[str] = ["setting", "-v", str(idx)]
        for key in keys:
            args += ["-k", key]
        try:
            output = await self.cli.run("read-settings", *args)
            data = json.loads(output[output.index("{") : output.rindex("}") + 1])
        except Exception as e:  # noqa: BLE001 - 读不出就当未知, 不该让调用方炸
            logger.warning(f"读取 MuMu 实例 {idx} 设置失败: {e}")
            return {}
        return {k: str(v) for k, v in data.items()} if isinstance(data, dict) else {}

    async def _setting_set(self, idx: str, pairs: dict[str, str]) -> None:
        """写一批设置键。

        ``MuMuManager setting`` 收多组 ``-k``/``-val``，顺序一一对应，
        所以这里一次调用写完整批，避免写到一半失败留下半套配置。
        """
        args: list[str] = ["setting", "-v", str(idx)]
        for key, value in pairs.items():
            args += ["-k", key, "-val", value]
        await self.cli.run("write-settings", *args)

    async def read(self, idx: str) -> InstanceSettings:
        """读取各字段实际生效值及来源。

        分辨率 / DPI 读裸键拿生效值，再看 ``resolution_mode`` 决定这值是用户自定义的
        （``saved``）还是模拟器预设的（``default``）；CPU / 内存没有裸键，
        按当前 ``performance_mode`` 去读对应档位的键。
        """
        data = await self._setting_get(idx, [*_SETTINGS_KEYS, *_TIER_KEYS])
        if not data:
            return InstanceSettings(
                {field: FieldValue(None, "unreadable") for field in _WRITE_KEYS}
            )
        resolution_mode = data.get("resolution_mode", "")
        performance_mode = data.get("performance_mode", "")

        if performance_mode.startswith("custom"):
            cpu_key, mem_key = "performance_cpu.custom", "performance_mem.custom"
        else:
            cpu_key, mem_key = _tier_keys(performance_mode)
            if cpu_key not in data or mem_key not in data:
                data.update(await self._setting_get(idx, [cpu_key, mem_key]))

        def state_for(mode: str) -> Literal["saved", "default"]:
            return "saved" if mode.startswith("custom") else "default"

        fields: dict[str, FieldValue] = {
            "width": FieldValue(
                _to_int(data.get("resolution_width")), state_for(resolution_mode)
            ),
            "height": FieldValue(
                _to_int(data.get("resolution_height")), state_for(resolution_mode)
            ),
            "dpi": FieldValue(
                _to_int(data.get("resolution_dpi")), state_for(resolution_mode)
            ),
            "cpu": FieldValue(_to_int(data.get(cpu_key)), state_for(performance_mode)),
            "memoryMb": FieldValue(
                _gb_to_mb(data.get(mem_key)), state_for(performance_mode)
            ),
            # 帧率没有 mode 闸门，读到就是生效值
            "fps": FieldValue(_to_int(data.get("max_frame_rate")), "saved"),
        }
        for name, item in fields.items():
            if item.value is None:
                fields[name] = FieldValue(None, "unset")
        return InstanceSettings(fields=fields)

    async def write(
        self,
        idx: str,
        changes: dict[str, int],
        expected: dict[str, int | None] | None = None,
    ) -> dict[str, int]:
        """切换到自定义档位前检查冲突，并在同一条命令里补齐组内其他设置。"""
        cleaned = validate_changes(changes)

        if "memoryMb" in cleaned:
            data = await self._setting_get(idx, ["performance_mem.list"])
            allowed = parse_mem_list(data.get("performance_mem.list"))
            if allowed and cleaned["memoryMb"] not in allowed:
                raise ValueError(
                    "MuMu 只接受固定的内存档位，可选值（MB）: "
                    + ", ".join(str(item) for item in allowed)
                )

        touched = {
            mode_key: owned
            for mode_key, owned in _MODE_GATES.items()
            if any(name in cleaned for name in owned)
        }
        required = [
            name for group in touched.values() for name in group if name not in cleaned
        ]
        filled: dict[str, int] = {}
        if expected or required:
            current = await self.read(idx)
            if expected:
                conflicts = detect_conflicts(current, expected, list(cleaned))
                if conflicts:
                    raise SettingsConflictError(conflicts)
            # 切换模式后，旧的 .custom 值可能已经过时。读不到当前值时不能写入。
            values = current.values()
            filled = {
                name: value
                for name in required
                if (value := values.get(name)) is not None
            }
            missing = [name for name in required if name not in filled]
            if missing:
                raise RuntimeError(
                    f"MuMu 实例 {idx} 读不到当前的 {', '.join(missing)}，"
                    "补不齐同组设置，拒绝写入"
                )

        pairs: dict[str, str] = {}
        for name, value in {**filled, **cleaned}.items():
            if name == "memoryMb":
                pairs[_WRITE_KEYS[name]] = f"{value / _MB_PER_GB:.6f}"
            else:
                pairs[_WRITE_KEYS[name]] = str(value)

        # 关键一步：不切 mode 的话，上面写进去的自定义值一个都不会生效
        for mode_key in touched:
            pairs[mode_key] = "custom"

        await self._setting_set(idx, pairs)
        logger.info(
            f"已写入 MuMu 实例 {idx} 的设置: {cleaned}"
            + (f"（同组按当前值补齐: {filled}）" if filled else "")
        )
        return cleaned

    async def apply_stable_mode(self, idx: str) -> list[str]:
        names = {**BOOLEAN_SETTINGS, STRATEGY_KEY: "vramStrategy"}
        data = await self._setting_get(idx, list(names))
        if not data:
            raise RuntimeError(f"MuMu 实例 {idx} 的设置读不出，拒绝写入")
        changes = stable_changes(data)
        if not changes:
            return []
        await self._setting_set(idx, changes)
        changed = [names[key] for key in changes]
        logger.info(f"MuMu 实例 {idx} 已进入稳定模式，改动: {changed}")
        return changed

    async def apply_expect(self, idx: str, expect: EmulatorExpect) -> None:
        """分辨率必填，未指定的开关不写入。只有显存策略需要比较当前值。"""
        values = {
            _WRITE_KEYS["width"]: str(expect.width),
            _WRITE_KEYS["height"]: str(expect.height),
        }
        if expect.dpi is not None:
            values[_WRITE_KEYS["dpi"]] = str(expect.dpi)
        for key, value in (
            ("app_keptlive", expect.keep_alive),
            ("dynamic_adjust_frame_rate", expect.high_frame_rate),
            ("vertical_sync", expect.vertical_sync),
            ("show_frame_rate", expect.display_fps),
            ("window_auto_rotate", expect.auto_rotate),
        ):
            if value is not None:
                values[key] = str(value).lower()
        if expect.vram_strategy:
            current = await self._setting_get(idx, [STRATEGY_KEY])
            if current.get(STRATEGY_KEY) not in expect.vram_strategy:
                values[STRATEGY_KEY] = expect.vram_strategy[0]
        values["resolution_mode"] = "custom"
        await self._setting_set(idx, values)

    async def backup(self, idx: str) -> dict:
        output = await self.cli.run("read-settings", "setting", "-v", idx, "-aw")
        data = json.loads(output[output.index("{") : output.rindex("}") + 1])
        if not isinstance(data, dict) or not data:
            raise RuntimeError("无法读取 MuMu 原始设置")
        return data

    async def restore(
        self,
        index: str,
        backup: dict,
        phase: RestorePhase,
        shutdown: ShutdownReport | None,
    ) -> None:
        context = (
            f", phase={phase}, fields={len(backup)}, "
            f"empty={sum(value == '' or value is None for value in backup.values())}, "
            f"non_string={sum(not isinstance(value, str) for value in backup.values())}"
        )
        if phase == "after-task" and shutdown is not None:
            context += (
                f", shutdown={shutdown.outcome}, "
                f"since_offline={time.monotonic() - shutdown.observed_at:.2f}s"
            )
        with tempfile.TemporaryDirectory(prefix="auto-mas-mumu-") as directory:
            path = Path(directory) / "restore.json"
            path.write_text(json.dumps(backup, ensure_ascii=False), encoding="utf-8")
            await self.cli.run(
                "restore-settings",
                "setting",
                "-v",
                index,
                "-p",
                str(path),
                context=context,
            )
