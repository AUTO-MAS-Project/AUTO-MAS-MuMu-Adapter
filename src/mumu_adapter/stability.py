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
"""稳定模式只修正会干扰自动化的设置。关闭模式不回滚用户当前值。"""

# 保活、动态调帧是 MAA 排查项。后三项会影响截图和固定坐标点击。
BOOLEAN_SETTINGS = {
    "app_keptlive": "keepAlive",
    "dynamic_adjust_frame_rate": "highFrameRate",
    "vertical_sync": "verticalSync",
    "show_frame_rate": "displayFps",
    "window_auto_rotate": "autoRotate",
}
STRATEGY_KEY = "renderer_strategy"


def stable_changes(current: dict[str, str]) -> dict[str, str]:
    changes = {
        key: "false"
        for key in BOOLEAN_SETTINGS
        if current.get(key, "").strip().casefold() != "false"
    }
    # MAA 只要求避开「资源占用更小」(dis)，保留其他已选择的策略。
    strategy = current.get(STRATEGY_KEY)
    if strategy is None or strategy.strip().casefold() == "dis":
        changes[STRATEGY_KEY] = "auto"
    return changes
