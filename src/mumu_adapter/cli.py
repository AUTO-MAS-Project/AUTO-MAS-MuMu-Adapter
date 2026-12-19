#   AUTO-MAS: A Multi-Script, Multi-Config Management and Automation Software
#   Copyright © 2025 MoeSnowyFox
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
"""MuMuManager 命令执行、输出解析和脱敏诊断。"""

import asyncio
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

from auto_mas_core.services import wait_until_settled
from auto_mas_core.utils import IS_WINDOWS, ProcessRunner, get_logger
from auto_mas_core.utils import integrity as platform_integrity

logger = get_logger("MuMu 命令行")
_SETTINGS_WRITE_TIMEOUT = 30.0

try:
    ADAPTER_VERSION = metadata.version("auto-mas-mumu-adapter")
except metadata.PackageNotFoundError:
    ADAPTER_VERSION = "unknown"


def mumu_error_code(output: str) -> int | None:
    """提取混有 CLI 日志的 JSON 输出中的厂商错误码。"""
    match = re.search(r'"errcode"\s*:\s*(-?\d{1,10})(?!\d)', output)
    return int(match[1]) if match else None


def operation_detail(stage: str, version: str, elapsed: float, timeout: float) -> str:
    return (
        f"stage={stage}, mumu={version}, adapter={ADAPTER_VERSION}, "
        f"elapsed={elapsed:.2f}s, timeout={timeout:g}s"
    )


class MuMuCommandError(RuntimeError):
    """CLI 执行失败；异常正文仅使用固定阶段和解析后的值。"""


# MuMu 6.8.8 主进程连不上时 control launch 的返回码
MUMU_MAINNX_ERRCODE = -503
# 见到 -503 且安装目录带低完整性标签时附在异常里的修复办法。标签来自旧版安装器，
# 6.8.8 只在原目录上升级就会继承，光看 -503 无法自证，所以提示要带上判断依据和命令。
MUMU_LOW_INTEGRITY_HINT = (
    "。检测到 MuMu 安装目录带有低完整性标签（{root}），"
    "MuMuNxMain.exe 会以低完整性级别启动并立即退出，因此返回 {errcode}。"
    "请先彻底退出 MuMu，再用管理员权限执行下面这条命令后重试：\n"
    'icacls "{root}" /setintegritylevel "(OI)(CI)M"'
)


def _low_integrity_hint(emulator_path: Path, stdout: str) -> str:
    """-503 且安装目录带 Low 完整性标签时返回修复提示，其余情况返回空串。

    计划任务把后端提到 High 后，control launch 拉起的子进程完整性级别取父令牌与
    映像文件中的较低者；安装目录被老安装器标成 Low 时 min(High, Low) 落到 Low，
    主进程会立即终止，MuMuManager 重试满 25 轮后报 -503。检测失败一律不提示，
    免得把无关错误也归到标签上。
    """

    if not IS_WINDOWS or mumu_error_code(stdout) != MUMU_MAINNX_ERRCODE:
        return ""
    try:
        level = platform_integrity.mandatory_label_rid(emulator_path)
    except Exception:  # noqa: BLE001 - 额外诊断不能覆盖原始错误
        return ""
    if level != platform_integrity.INTEGRITY_LOW:
        return ""
    # MuMuManager.exe 在 nx_main/shell 这类一层子目录里，再上一层就是安装根
    install_root = emulator_path.parent.parent
    target = install_root if install_root.is_dir() else emulator_path.parent
    logger.info(
        MUMU_LOW_INTEGRITY_HINT.format(root=target, errcode=MUMU_MAINNX_ERRCODE)
    )
    return "。MuMu 安装目录带有低完整性标签，请查看本地日志中的修复命令。"


#: ``MuMuManager info`` 里值得带给用户的启动诊断字段，按这个顺序展示。
_LAUNCH_DIAGNOSIS_FIELDS = (
    ("launch_err_code", "启动错误码"),
    ("error_code", "实例错误码"),
    ("player_state", "实例状态"),
)


def format_launch_diagnosis(entry: dict[str, object]) -> str:
    """从一条 ``info`` 记录里挑出 MuMu 自己给的启动诊断，格式化成可直接拼进报错的后缀。

    只挑非空、非 0 的字段；一个都没有就返回空串，报错文案与以前完全一样。
    """
    parts = []
    for key, label in _LAUNCH_DIAGNOSIS_FIELDS:
        value = entry.get(key)
        if key == "player_state":
            if value not in ("start_finished", "starting", "stopping", "stopped"):
                continue
        elif not isinstance(value, int) or not value:
            continue
        parts.append(f"{label}={value}")
    if not parts:
        return ""
    return "；MuMu 诊断: " + ", ".join(parts)


def decode_json(text: str, prefer: Callable[[object], bool] | None = None) -> object:
    """MuMu 会将埋点 JSON、C++ 日志和实际结果混写。优先取符合查询的对象。"""
    decoder = json.JSONDecoder()
    first = None
    i = 0
    while i < len(text):
        if text[i] not in "{[":
            i += 1
            continue
        try:
            value, i = decoder.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        if prefer is None or prefer(value):
            return value
        if first is None:
            first = value
    if first is not None:
        return first
    raise json.JSONDecodeError("输出中未找到 JSON", text, 0)


def _is_device(value: object) -> bool:
    return isinstance(value, dict) and "index" in value and "name" in value


def device_entries(data: object) -> list[dict[str, object]]:
    if not isinstance(data, dict):
        return []
    if _is_device(data):
        return [data]
    return [item for item in data.values() if _is_device(item)]


@dataclass
class MuMuCli:
    path: Path
    timeout: int
    version: str = "unknown"

    def get_adb_path(self) -> Path | None:
        adb = self.path.parent / "adb.exe"
        return adb if adb.exists() else None

    async def probe_version(self) -> None:
        """为后续诊断缓存版本，探测从设备操作的等待链独立运行。"""
        try:
            result = await ProcessRunner.run_process(
                self.path,
                "version",
                timeout=1,
                deadline=time.monotonic() + 1,
                if_merge_std=True,
            )
        except Exception:  # noqa: BLE001 - 可选探测失败时保留 unknown
            return

        if result.returncode == 0:
            match = re.search(
                r'"version"\s*:\s*"([0-9]{1,6}(?:\.[0-9]{1,6}){1,4})"',
                result.stdout,
            )
            if match:
                self.version = match[1]

    async def run(
        self, stage: str, *args: str, breakaway: bool = False, context: str = ""
    ) -> str:
        writes_settings = stage in {
            "disable-keepalive",
            "write-settings",
            "restore-settings",
        }
        timeout = (
            min(self.timeout, _SETTINGS_WRITE_TIMEOUT)
            if writes_settings
            else self.timeout
        )
        started_at = time.monotonic()

        def detail() -> str:
            return operation_detail(
                stage, self.version, time.monotonic() - started_at, timeout
            )

        try:
            command = ProcessRunner.run_process(
                self.path,
                *args,
                timeout=timeout,
                deadline=started_at + timeout if writes_settings else None,
                if_merge_std=True,
                breakaway=breakaway,
            )
            if writes_settings:
                # 等待本次写入收尾后再传播取消，调用方在此期间仍持有操作锁。
                result = await wait_until_settled(asyncio.create_task(command))
            else:
                result = await command
        except asyncio.CancelledError as error:
            # 宿主 wait_for 超时会把这次取消作为 TimeoutError 的原因。
            if not error.args:
                error.args = (f"MuMu 命令中断（{detail()}{context}）",)
            raise
        except TimeoutError:
            raise TimeoutError(f"MuMu 命令超时（{detail()}{context}）") from None
        except OSError as error:
            logger.debug(f"MuMu CLI 进程启动失败: {error}")
            raise MuMuCommandError(
                f"MuMu 命令无法执行（{detail()}, errno={getattr(error, 'winerror', None) or error.errno}{context}）"
            ) from None
        if result.returncode == 0:
            return result.stdout
        code = mumu_error_code(result.stdout)
        failure = (
            f"returncode={result.returncode}, errcode={code}, "
            f"output={'present' if result.stdout.strip() else 'empty'}{context}"
        )
        hint = (
            _low_integrity_hint(self.path, result.stdout) if stage == "launch" else ""
        )
        logger.debug(f"MuMu CLI {stage}: {result.failure_detail()}")
        raise MuMuCommandError(f"MuMu 命令执行失败（{detail()}, {failure}）{hint}")

    async def window_handle(self, idx: str) -> object:
        output = await self.run("read-info", "info", "-v", idx, breakaway=True)
        data = decode_json(
            output,
            lambda obj: (
                isinstance(obj, dict)
                and ("main_wnd" in obj or bool(device_entries(obj)))
            ),
        )
        for row in device_entries(data):
            if str(row["index"]) == idx:
                return row.get("main_wnd")
        # 部分输出仅包含本次查询的窗口信息，没有完整的实例名称。
        return data.get("main_wnd") if isinstance(data, dict) else None

    async def info(self, idx: str, *, strict: bool = False) -> list[dict[str, object]]:
        output = await self.run("read-info", "info", "-v", idx, breakaway=True)
        data = decode_json(output, lambda value: bool(device_entries(value)))
        entries = device_entries(data)
        # 同步设备时，残缺的列表会让现有实例被当作已删除。
        if strict and (
            not isinstance(data, dict)
            or (not _is_device(data) and len(entries) != len(data))
        ):
            raise ValueError("MuMu 实例列表不完整，不能用于设备同步")
        return entries
