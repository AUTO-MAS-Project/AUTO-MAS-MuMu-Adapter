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

"""MuMu 模拟器去广告设置。"""

import os
import shutil
from pathlib import Path

from auto_mas_core.utils import ProcessRunner, get_logger

logger = get_logger("MuMu 去广告")

#: MuMu 6 商店包名与模式管理的五个桌面组件。
MUMU_STORE_PACKAGE = "com.mumu.store"
MUMU_MODE_COMPONENTS: tuple[str, ...] = (
    "com.mumu.store.widget.appWidgetProvider.AdBannerWidgetProvider",
    "com.mumu.store.widget.appWidgetProvider.DailyDiscoveryWidgetProvider",
    "com.mumu.store.widget.appWidgetProvider.HotActivityWidgetProvider",
    "com.mumu.store.widget.appWidgetProvider.FlashSaleWidgetProvider",
    "com.mumu.login_handler.LoginServerReceiver",
)

#: MuMu 6 的安卓桌面（魔改 Lawnchair）。组件状态变了之后要重启它才会重画。
MUMU_LAUNCHER_PACKAGE = "app.lawnchair"

#: 一条 ``MuMuManager sh`` 最多等多久。它底层的 ``NemuShell.exe`` 连不上管道会**无限重试**，
#: 见过一次卡死，所以必须带超时；正常一批 pm 命令一两秒就完。
MUMU_SH_TIMEOUT = 20.0

#: ``MuMuManager sh`` 超时后要顺手清掉的孤儿进程名。
MUMU_SH_HELPER_IMAGE = "NemuShell.exe"


def mumu_component_shell(enabled: bool) -> str:
    """一条 ``sh -c`` 里把五个组件一起禁用 / 启用。

    合成一条是为了只起一次 ``NemuShell.exe``：它连不上就无限重试，起五次就有五次机会卡住。
    """
    verb = "pm disable --user 0" if enabled else "pm enable"
    return "; ".join(
        f"{verb} {MUMU_STORE_PACKAGE}/{component}" for component in MUMU_MODE_COMPONENTS
    )


def mumu_component_applied(output: str, enabled: bool) -> bool:
    """从 ``pm disable`` / ``pm enable`` 的合并输出判断五条是否都落了。

    ``pm`` 每条成功都会打 ``new state: disabled``（或 ``enabled``）；少一条就是有组件没处理到。
    """
    wanted = "new state: disabled" if enabled else "new state: enabled"
    return output.count(wanted) >= len(MUMU_MODE_COMPONENTS)


# ---- MuMu：Windows 侧占位 --------------------------------------------------


def mumu_splash_placeholder_paths(appdata: Path | None = None) -> list[Path]:
    """MuMu 6 在 Windows 侧需要占位的缓存目录：小程序弹窗的 ``ProgramAds``。

    实例开屏图的 ``startupImage`` 不在这里：实测实例一启动 MuMu 就把占位文件删掉、重建目录并
    重新下载，占了也白占。
    """
    base = appdata if appdata is not None else Path(os.getenv("APPDATA") or "")
    return [base / "Netease" / "MuMuPlayer" / "data" / "ProgramAds"]


def apply_splash_placeholders(paths: list[Path], enabled: bool) -> bool:
    """占位或撤销占位，返回是否真的动了文件。

    开着：目录整个删掉、原地放一个同名空文件，MuMu 就写不进缓存图；实测常驻服务遇到文件
    不会把它改回目录，只记「no cache ads」。关着：只删我们放的那个空文件，目录让 MuMu 自己重建。
    任何一处失败只记警告，继续处理下一处。
    """
    changed = False
    for path in paths:
        try:
            if enabled:
                if path.is_file():
                    continue
                if path.is_dir():
                    shutil.rmtree(path)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
                changed = True
            elif path.is_file():
                path.unlink()
                changed = True
        except OSError as e:
            logger.warning(f"处理 MuMu 广告缓存占位失败 {path}: {e}")
    return changed


# ---- 安装级入口 ------------------------------------------------------------


def apply_host_mode(enabled: bool) -> bool:
    return apply_splash_placeholders(mumu_splash_placeholder_paths(), enabled)


async def block_store_overlay(manager: Path, idx: str) -> None:
    """两次命令相互独立，一项失败仍尝试另一项。"""
    for action, args in (
        (
            "屏蔽 MuMu 应用商店悬浮广告",
            ("appops", "set", MUMU_STORE_PACKAGE, "SYSTEM_ALERT_WINDOW", "deny"),
        ),
        ("停止 MuMu 应用商店广告进程", ("am", "force-stop", MUMU_STORE_PACKAGE)),
    ):
        try:
            result = await ProcessRunner.run_process(
                manager,
                "adb",
                "-v",
                idx,
                "shell",
                *args,
                timeout=10,
                if_merge_std=True,
                breakaway=True,
            )
        except Exception as error:  # noqa: BLE001 - 可选去广告步骤独立失败
            logger.warning(f"{action}失败: {error}")
            continue
        if result.returncode:
            logger.warning(f"{action}失败: {result.stdout.strip()}")
        else:
            logger.success(f"已{action}")


async def apply_desktop_mode(manager: Path, idx: str, enabled: bool) -> None:
    """桌面组件的状态跨重启保留，关闭屏蔽时需要重新启用。"""
    output = await _root_shell(manager, idx, mumu_component_shell(enabled))
    if output is None:
        return
    if not mumu_component_applied(output, enabled):
        logger.warning(
            f"MuMu 实例 {idx} 的桌面组件没有全部{'禁用' if enabled else '恢复'}: "
            f"{output.strip()}"
        )
        return
    logger.info(f"MuMu 实例 {idx} 的桌面组件已{'禁用' if enabled else '恢复'}")
    if enabled:
        await _restart_launcher(manager, idx)


async def _root_shell(manager: Path, idx: str, command: str) -> str | None:
    """``MuMuManager sh -v N -c``：uid=0 的 root 通道，不需要打开 ``root_permission``。

    它底层的 ``NemuShell.exe`` 连不上实例的命名管道会**无限重试**，所以带短超时；超时后
    ``ProcessRunner`` 只杀得掉 ``MuMuManager.exe`` 本身，孤儿 ``NemuShell.exe`` 得另外清，
    不然它会一直占着 CPU 重试。失败返回 ``None``。
    """
    try:
        result = await ProcessRunner.run_process(
            manager,
            "sh",
            "-v",
            idx,
            "-c",
            command,
            timeout=MUMU_SH_TIMEOUT,
            if_merge_std=True,
            breakaway=True,
        )
    except TimeoutError:
        logger.warning(
            f"MuMu 实例 {idx} 的 root shell 超过 {MUMU_SH_TIMEOUT:.0f} 秒没有返回，"
            f"清理残留的 {MUMU_SH_HELPER_IMAGE}"
        )
        await _kill_sh_helpers()
        return None
    except Exception as e:  # noqa: BLE001 - 见 docstring
        logger.warning(f"MuMu 实例 {idx} 的 root shell 执行失败: {e}")
        return None
    if result.returncode != 0:
        logger.warning(
            f"MuMu 实例 {idx} 的 root shell 返回 {result.returncode}: {result.stdout.strip()}"
        )
        return None
    return str(result.stdout or "")


async def _kill_sh_helpers() -> None:
    """清掉超时后留下的 ``NemuShell.exe``。"""
    try:
        await ProcessRunner.run_process(
            "taskkill",
            "/F",
            "/IM",
            MUMU_SH_HELPER_IMAGE,
            timeout=10,
            if_merge_std=True,
        )
    except Exception as e:  # noqa: BLE001 - 清不掉只记一笔
        logger.warning(f"清理 {MUMU_SH_HELPER_IMAGE} 失败: {e}")


async def _restart_launcher(manager: Path, idx: str) -> None:
    """重启安卓桌面，让已禁用的 widget 从桌面上消失。前台应用不受影响。"""
    try:
        result = await ProcessRunner.run_process(
            manager,
            "adb",
            "-v",
            idx,
            "shell",
            "am",
            "force-stop",
            MUMU_LAUNCHER_PACKAGE,
            timeout=10,
            if_merge_std=True,
            breakaway=True,
        )
    except Exception as e:  # noqa: BLE001 - 桌面没刷新不影响任务
        logger.warning(f"重启 MuMu 实例 {idx} 的桌面失败: {e}")
        return
    if result.returncode != 0:
        logger.warning(f"重启 MuMu 实例 {idx} 的桌面失败: {result.stdout.strip()}")
