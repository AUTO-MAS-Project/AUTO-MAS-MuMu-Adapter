"""MuMu 实例音频、窗口和进程管理。"""

import asyncio
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field

import psutil
from auto_mas_core.utils import IS_WINDOWS, get_logger
from auto_mas_core.utils import window as platform_window

logger = get_logger("模拟器运行")


@dataclass
class AudioMuteRecord:
    """一次启动的模拟器音频静音记录。

    ``states`` 只含已找到音频会话的 pid（记录到它们静音前的状态）；音频会话是
    进程首次发声时才建立的，尚未出现的 pid 由 ``task`` 指向的后台任务继续等待。
    """

    pids: set[int]
    states: dict[int, bool] = field(default_factory=dict)
    task: asyncio.Task[None] | None = None
    timeout: float = 600.0
    poll_interval: float = 5.0

    def pending(self) -> set[int]:
        return self.pids - self.states.keys()

    async def stop(self) -> None:
        """先等当前静音操作结束，避免旧任务在实例重新启动后继续操作音频。"""
        if self.task is None:
            return
        self.task.cancel()
        (result,) = await asyncio.gather(self.task, return_exceptions=True)
        if isinstance(result, Exception):
            logger.warning(f"音频静音跟随任务异常退出: {result}")


async def _watch_and_mute(record: AudioMuteRecord) -> None:
    """轮询等待目标进程的音频会话出现，出现即静音并记录先前状态。

    游戏引擎往往在启动完成后数分钟才首次发声，音频会话届时才建立；按
    ``poll_interval`` 重试到 ``timeout`` 为止，超时放弃（说明那条进程没在出声）。
    被取消时先让进行中的一轮把结果落进记录再退出，保证这一轮刚静音上的会话不漏还原。
    """
    try:
        from auto_mas_core.host.utils import audio
    except ImportError:
        logger.warning("音频静音组件不可用（缺少 pycaw），跳过静音")
        return

    deadline = time.monotonic() + record.timeout
    while time.monotonic() < deadline:
        mute_task = asyncio.create_task(audio.mute_once(record.pending()))
        try:
            states = await asyncio.shield(mute_task)
        except asyncio.CancelledError:
            # 取消落在枚举进行中：线程无法中断，等这一轮跑完并把结果落进记录再传播，
            # 否则它刚静音上的会话会因结果被丢弃而漏还原
            with suppress(Exception):
                record.states.update(await mute_task)
            raise
        if states:
            record.states.update(states)
            logger.info(f"已静音音频会话: {sorted(states)}")
            if not record.pending():
                return
        await asyncio.sleep(record.poll_interval)
    logger.warning(f"等待音频会话超时，未能静音: {sorted(record.pending())}")


async def apply_launch_audio_mute(
    states_store: dict[str, AudioMuteRecord],
    idx: str,
    *,
    silence_enabled: Callable[[], bool],
) -> None:
    """静默模式下静音全新启动实例的声音，把记录存入 ``states_store``。

    只对实例由本次 ``open()`` 全新拉起的情况调用——已在线早退的实例可能是用户手动
    开着的，不能动。PID 查询完成后，音频会话由后台任务跟随（见
    :class:`AudioMuteRecord`），启动流程不等待会话建立。PID 查询只在开启静默时
    执行，查询与静音准备的任何失败只记日志，不影响启动。
    """
    if not IS_WINDOWS:
        return
    try:
        if not silence_enabled():
            return
        pids = await resolve_audio_pids(idx)
        if not pids:
            return
        old = states_store.get(idx)
        if old is not None:
            await old.stop()
        record = AudioMuteRecord(pids=set(pids))
        record.task = asyncio.create_task(_watch_and_mute(record))
        states_store[idx] = record
        logger.debug(f"开始跟随静音模拟器 {idx} 的音频进程: {sorted(record.pids)}")
    except Exception:  # noqa: BLE001 - 音频辅助步骤失败不应阻断模拟器启动
        logger.opt(exception=True).warning(f"模拟器 {idx} 音频静音失败，将继续运行")


async def restore_audio_before_close(
    states_store: dict[str, AudioMuteRecord], idx: str
) -> None:
    """关闭实例前还原 ``apply_launch_audio_mute`` 的静音状态并停掉跟随任务。

    实例已被外部关掉时音频会话随之销毁，等价跳过；极端时序下飞行中的一轮静音可能
    落在还原之后，此时实例已在关闭流程里，会话随进程销毁。失败只记日志，不阻断
    关闭流程。
    """
    if not IS_WINDOWS:
        return
    record = states_store.pop(idx, None)
    if record is None:
        return
    await record.stop()
    if not record.states:
        return
    try:
        from auto_mas_core.host.utils import audio
    except ImportError:
        logger.warning("音频静音组件不可用（缺少 pycaw），跳过还原")
        return
    restored = await audio.restore_processes(record.states)
    if restored:
        logger.info(f"已还原模拟器 {idx} 的音频静音状态: {sorted(restored)}")
    else:
        logger.debug(f"模拟器 {idx} 的音频进程已退出，无需还原静音状态")


MUMU_FORCE_KILL_KEYWORDS = (
    "mumunxdevice",
    "mumunxmain",
    "mumuvmmheadless",
)
# 强力清理后等进程真正退出的上限（秒），kill 是异步的，发完信号不等于已经没了
MUMU_FORCE_KILL_WAIT_SECONDS = 10


async def resolve_audio_pids(idx: str) -> list[int]:
    """定位渲染该实例声音的进程（MuMuNxDevice.exe），供音频静音使用。

    声音不在窗口进程（MuMuNxMain.exe）里，而在每实例一个的 nx_device 进程里，
    其命令行带 VM 名 ``MuMuPlayer-12.0-<idx>``，按它精确匹配，多开也不会误伤
    其他实例。进程扫描放线程里执行，不占事件循环。
    """
    token = f"MuMuPlayer-12.0-{idx}"

    def scan() -> list[int]:
        pids: list[int] = []
        for proc in psutil.process_iter():
            try:
                name = (proc.name() or "").lower()
                if name != "mumunxdevice.exe":
                    continue
                # VM 名可能是独立参数（--vm X）或等号连写（--vm=X）
                if any(part.split("=")[-1] == token for part in proc.cmdline()):
                    pids.append(proc.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError) as e:
                logger.debug(f"跳过无法读取的 MuMu 音频候选进程: {proc.pid} - {e}")
                continue
        return pids

    return await asyncio.to_thread(scan)


def force_kill_mumu_processes() -> list[psutil.Process]:
    """按 MuMu 固定进程白名单清理残留进程。

    Returns:
        list[psutil.Process]: 命中白名单、已发过结束信号的进程；调用方要确认
        它们真的退出时用 :meth:`wait_processes_exit` 再等一次。
    """

    targets = [
        proc
        for proc in psutil.process_iter(["pid", "name", "exe"])
        if _is_force_kill_target(
            proc.info.get("name") or "", proc.info.get("exe") or ""
        )
    ]
    if not targets:
        logger.info("未发现需要强力清理的 MuMu 残留进程")
        return []

    logger.info(
        "强力清理 MuMu 残留进程: "
        + "、".join(describe_process(proc) for proc in targets)
    )
    killed_count = 0
    for proc in targets:
        try:
            killed_count += _kill_process_tree(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError) as e:
            logger.warning(f"强力清理 MuMu 残留进程失败: {e}")

    logger.info(f"MuMu 残留进程清理完成，共结束 {killed_count} 个进程")
    return targets


async def wait_processes_exit(
    procs: list[psutil.Process],
) -> list[psutil.Process]:
    """等待进程退出，返回超时仍存活的进程。

    ``is_running`` 同时比对 pid 与创建时间，多开器被 MuMu 服务保活拉起的
    新进程不会被当成没杀掉的旧进程。
    """

    deadline = time.monotonic() + MUMU_FORCE_KILL_WAIT_SECONDS
    alive = list(procs)
    while alive and time.monotonic() < deadline:
        await asyncio.sleep(0.2)
        alive = [proc for proc in alive if proc.is_running()]
    return alive


def describe_process(proc: psutil.Process) -> str:
    return f"{proc.info.get('name') or '?'}({proc.pid})"


def _kill_process_tree(proc: psutil.Process) -> int:
    killed_count = 0
    for child in proc.children(recursive=True):
        killed_count += _kill_process(child)
    killed_count += _kill_process(proc)
    return killed_count


def _kill_process(proc: psutil.Process) -> int:
    try:
        proc.kill()
        return 1
    except psutil.NoSuchProcess:
        return 0
    except (psutil.AccessDenied, OSError) as e:
        logger.warning(f"强力清理 MuMu 残留进程失败: {e}")
        return 0


def _is_force_kill_target(proc_name: str, proc_exe: str) -> bool:
    target_text = f"{proc_name} {proc_exe}".lower()
    return any(keyword in target_text for keyword in MUMU_FORCE_KILL_KEYWORDS)


async def find_manager_window() -> int | None:
    if not IS_WINDOWS:
        return None
    return await asyncio.to_thread(
        platform_window.find_window_by_process, "MuMu模拟器", "mumunxmain.exe"
    )


async def close_manager_window() -> bool:
    hwnd = await find_manager_window()
    if hwnd is None:
        return False
    platform_window.close_window(hwnd)
    logger.success("已关闭 MuMuNX 窗口")
    return True


def set_window_state(value: object, *, minimized: bool) -> None:
    import win32con
    import win32gui

    if isinstance(value, str):
        hwnd = int(value, 0)
    else:
        hwnd = int(value) if isinstance(value, int) else 0
    if not hwnd or not win32gui.IsWindow(hwnd):
        raise RuntimeError("MuMu 未提供有效主窗口")
    win32gui.ShowWindow(
        hwnd, win32con.SW_MINIMIZE if minimized else win32con.SW_MAXIMIZE
    )
    expected = win32con.SW_SHOWMINIMIZED if minimized else win32con.SW_SHOWMAXIMIZED
    if win32gui.GetWindowPlacement(hwnd)[1] != expected:
        raise RuntimeError("模拟器窗口操作失败")
