"""通过通达信 V7.73 的盘后下载控件获取指定交易日的原始文件。"""
from __future__ import annotations

import argparse
import ctypes
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from ctypes import wintypes
from datetime import date, datetime
from pathlib import Path
from struct import pack, unpack
from threading import Event
from typing import Any

import pywintypes
import win32api
import win32con
import win32event
import win32gui
import win32process

from client.services.tdx_file_parser import is_a_share, market_of

_MAIN_CLASS = "TdxW_MainFrame_Class"
_MAIN_TITLE = "通达信金融终端V7.73"
_SCAN_TITLE = "扫码登录"
_INFO_TITLE = "通达信信息"
_DOWNLOAD_COMMAND = 9279
_DOWNLOAD_TITLE = "盘后数据下载"
_PICKER_TITLE = "选择品种(沪深京品种)"
_LIMIT_NOTICE = "下载部分品种的数据,可能会造成全市场选股和排行的片面性,"
_LVM_GETITEMCOUNT = 0x1004
_LVM_FINDITEMW = 0x1053
_LVM_SETITEMSTATE = 0x102B
_LVM_GETITEMTEXTW = 0x1073
_TCM_GETITEMRECT = 0x130A
_TCM_GETCURSEL = 0x130B
_TCM_GETITEMW = 0x133C
_DTM_GETSYSTEMTIME = 0x1001
_DTM_SETSYSTEMTIME = 0x1002
_DAILY_DOWNLOAD_TIMEOUT = 45 * 60


class TdxDownloadBusy(RuntimeError):
    """通达信正由其他操作占用，本轮稍后再试。"""


def _send(hwnd: int, message: int, wparam: int = 0, lparam: int = 0, *, timeout_ms: int = 2000) -> int:
    sent, value = win32gui.SendMessageTimeout(
        hwnd, message, wparam, lparam, win32con.SMTO_ABORTIFHUNG, timeout_ms,
    )
    if not sent:
        raise TimeoutError("通达信控件未响应")
    return value


def _control(dialog: int, control_id: int, window_class: str, label: str = "", *,
             require_visible: bool = True) -> int:
    hwnd = win32gui.GetDlgItem(dialog, control_id)
    if (win32gui.GetClassName(hwnd) != window_class or require_visible and not win32gui.IsWindowVisible(hwnd)
            or label and win32gui.GetWindowText(hwnd) != label):
        raise RuntimeError(f"通达信控件 {control_id} 与当前下载流程不匹配")
    return hwnd


def _click(hwnd: int) -> None:
    if not win32gui.IsWindowEnabled(hwnd):
        raise TdxDownloadBusy("通达信按钮暂不可用")
    win32gui.PostMessage(hwnd, win32con.BM_CLICK, 0, 0)


def _until(find: Callable[[], int], seconds: float, cancel: Event, message: str) -> int:
    deadline = time.monotonic() + seconds
    while not cancel.is_set():
        value = find()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise TimeoutError(message)
        cancel.wait(0.1)
    raise InterruptedError("已停止通达信盘后下载任务")


def _dialogs(owner: int) -> list[int]:
    windows: list[int] = []

    def add(hwnd: int, _: object) -> None:
        if (win32gui.GetWindow(hwnd, win32con.GW_OWNER) == owner
                and win32gui.GetClassName(hwnd) == "#32770" and win32gui.IsWindowVisible(hwnd)):
            windows.append(hwnd)

    win32gui.EnumWindows(add, None)
    return windows


def _owned_dialog(owner: int, title: str) -> int:
    return next((hwnd for hwnd in _dialogs(owner) if win32gui.GetWindowText(hwnd) == title), 0)


def _app_window(executable: Path, window_class: str, title: str | None = None) -> int:
    """在同一桌面按类、标题和完整程序路径定位窗口。"""
    windows: list[int] = []

    def add(hwnd: int, _: object) -> None:
        if win32gui.GetClassName(hwnd) != window_class:
            return
        if title is not None and (win32gui.GetWindowText(hwnd) != title or not win32gui.IsWindowVisible(hwnd)):
            return
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        with closing(win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)) as process:
            if Path(win32process.GetModuleFileNameEx(process, 0)).resolve() == executable:
                windows.append(hwnd)

    win32gui.EnumWindows(add, None)
    if len(windows) > 1:
        raise TdxDownloadBusy("配置目录中有多个通达信窗口")
    return windows[0] if windows else 0


def _main_window(executable: Path) -> int:
    return _app_window(executable, _MAIN_CLASS)


def _wait_for_market_window(executable: Path, launched: subprocess.Popen | None, cancel: Event,
                            progress: Callable[[str], None] | None) -> int:
    """等待行情主窗口，按已验证的通达信登录流程只重试一次。"""
    clicked = False
    scan_closed = False

    def ready() -> int:
        nonlocal clicked, scan_closed
        main = _main_window(executable)
        if main and win32gui.IsWindowVisible(main):
            return main
        if launched is not None and launched.poll() is not None:
            raise RuntimeError(f"通达信启动后退出，退出码 {launched.returncode}")
        login = _app_window(executable, "#32770", _MAIN_TITLE)
        if not login:
            return 0
        scan = _app_window(executable, "#32770", _SCAN_TITLE)
        if scan and win32process.GetWindowThreadProcessId(scan)[1] == win32process.GetWindowThreadProcessId(login)[1]:
            if scan_closed:
                raise RuntimeError("通达信重试登录后再次要求扫码，盘后下载未开始")
            win32gui.PostMessage(scan, win32con.WM_CLOSE, 0, 0)
            _until(lambda: not win32gui.IsWindowVisible(scan), 5, cancel, "通达信扫码窗口未关闭")
            if progress:
                progress("已关闭通达信扫码窗口，重新点击登录")
            scan_closed = True
            clicked = False
        if not clicked and win32gui.IsWindowEnabled(login):
            button = win32gui.GetDlgItem(login, 1)
            if win32gui.GetClassName(button) != "Button" or win32gui.GetWindowText(button) != "登录":
                raise RuntimeError("通达信登录控件与 V7.73 适配不符")
            win32gui.PostMessage(login, win32con.WM_COMMAND, 1, button)
            clicked = True
            if progress:
                progress("已点击通达信登录")
        return 0

    return _until(ready, 35, cancel, "通达信启动或登录超时，未进入同一 Windows 桌面的行情主窗口")


def _kernel(name: str, result: type, *parameters: type) -> Any:
    function = getattr(_KERNEL, name)
    function.restype = result
    function.argtypes = parameters
    return function


_KERNEL = ctypes.WinDLL("kernel32", use_last_error=True)
_PTR = ctypes.c_void_p
_SIZE = ctypes.c_size_t
_alloc = _kernel("VirtualAllocEx", _PTR, wintypes.HANDLE, _PTR, _SIZE, wintypes.DWORD, wintypes.DWORD)
_free = _kernel("VirtualFreeEx", wintypes.BOOL, wintypes.HANDLE, _PTR, _SIZE, wintypes.DWORD)
_read = _kernel("ReadProcessMemory", wintypes.BOOL, wintypes.HANDLE, _PTR, _PTR, _SIZE, _PTR)
_write = _kernel("WriteProcessMemory", wintypes.BOOL, wintypes.HANDLE, _PTR, _PTR, _SIZE, _PTR)
_wow64 = _kernel("IsWow64Process", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))


class _ControlMemory:
    """用目标进程内的临时缓冲区交换标准列表及日期控件消息。"""

    def __init__(self, pid: int) -> None:
        rights = (win32con.PROCESS_QUERY_LIMITED_INFORMATION | win32con.PROCESS_VM_OPERATION
                  | win32con.PROCESS_VM_READ | win32con.PROCESS_VM_WRITE)
        self.process = win32api.OpenProcess(rights, False, pid)
        self.handle = int(self.process)
        try:
            wow64 = wintypes.BOOL()
            if not _wow64(self.handle, ctypes.byref(wow64)):
                raise ctypes.WinError(ctypes.get_last_error())
            self.wide_pointer = ctypes.sizeof(_PTR) == 8 and not wow64.value
            self.address = _alloc(self.handle, None, 4096, win32con.MEM_COMMIT | win32con.MEM_RESERVE,
                                  win32con.PAGE_READWRITE)
            if not self.address:
                raise ctypes.WinError(ctypes.get_last_error())
        except OSError:
            self.process.Close()
            raise
        self.text_address = self.address + 256

    def close(self) -> None:
        _free(self.handle, self.address, 0, win32con.MEM_RELEASE)
        self.process.Close()

    def read(self, count: int, offset: int = 0) -> bytes:
        buffer = ctypes.create_string_buffer(count)
        if not _read(self.handle, self.address + offset, buffer, count, None):
            raise ctypes.WinError(ctypes.get_last_error())
        return buffer.raw

    def write(self, data: bytes, offset: int = 0) -> None:
        if not _write(self.handle, self.address + offset, data, len(data), None):
            raise ctypes.WinError(ctypes.get_last_error())

    def find_row(self, control: int, label: str) -> int:
        self.write(label.encode("utf-16-le") + b"\0\0", 256)
        layout = "<I4xQQiiI4x" if self.wide_pointer else "<IIIiiI"
        self.write(pack(layout, 2, self.text_address, 0, 0, 0, 0))
        index = _send(control, _LVM_FINDITEMW, -1, self.address)
        if index >= _send(control, _LVM_GETITEMCOUNT) or index < 0:
            raise ValueError(f"通达信品种列表中找不到「{label}」")
        return index

    def select_row(self, control: int, index: int, state: int, mask: int, *, timeout_ms: int = 2000) -> None:
        self.write(pack("<iiiII", 0, index, 0, state, mask))
        if not _send(control, _LVM_SETITEMSTATE, index, self.address, timeout_ms=timeout_ms):
            raise RuntimeError("选中通达信列表项目失败")

    def codes(self, control: int) -> list[str]:
        count = _send(control, _LVM_GETITEMCOUNT)
        if count > 3:
            raise ValueError("通达信下载列表超过三只")
        layout = "<Iiiii4xQI4x" if self.wide_pointer else "<IiiiiII"
        codes: list[str] = []
        for index in range(count):
            self.write(pack(layout, 1, index, 0, 0, 0, self.text_address, 128))
            size = _send(control, _LVM_GETITEMTEXTW, index, self.address)
            codes.append(self.read(size * 2, 256).decode("utf-16-le"))
        return sorted(codes)

    def select_tab(self, tab: int, index: int, label: str, cancel: Event) -> None:
        """核对盘后下载页签名称后切换到指定位置。"""
        layout = "<III4xQiiq" if self.wide_pointer else "<IIIIiii"
        self.write(bytes(256), 256)
        self.write(pack(layout, 1, 0, 0, self.text_address, 128, 0, 0))
        if (not _send(tab, _TCM_GETITEMW, index, self.address)
                or self.read(256, 256).decode("utf-16-le").split("\0", 1)[0].rstrip("*") != label):
            raise RuntimeError(f"找不到{label}页签")
        if _send(tab, _TCM_GETCURSEL) != index:
            if not _send(tab, _TCM_GETITEMRECT, index, self.address):
                raise RuntimeError(f"无法定位{label}页签")
            left, top, right, bottom = unpack("<4i", self.read(16))
            point = win32api.MAKELONG((left + right) // 2, (top + bottom) // 2)
            win32gui.PostMessage(tab, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, point)
            win32gui.PostMessage(tab, win32con.WM_LBUTTONUP, 0, point)
            _until(lambda: _send(tab, _TCM_GETCURSEL) == index, 3, cancel, f"无法切换{label}页签")

    def select_date(self, control: int, target: date) -> None:
        self.write(pack("<8H", target.year, target.month, target.isoweekday() % 7, target.day, 0, 0, 0, 0))
        if not _send(control, _DTM_SETSYSTEMTIME, 0, self.address):
            raise ValueError(f"通达信无法选择 {target}")

    def date_at(self, control: int) -> date:
        if _send(control, _DTM_GETSYSTEMTIME, 0, self.address) != 0:
            raise RuntimeError("通达信日期控件未返回有效日期")
        year, month, _, day, *_ = unpack("<8H", self.read(16))
        return date(year, month, day)


def _confirm_notice(dialog: int, text: str, button_id: int, label: str, cancel: Event) -> None:
    """只确认下载窗口发出的指定提示。"""
    for child in _dialogs(dialog):
        if win32gui.GetWindowText(child) != "TdxW":
            raise TdxDownloadBusy("通达信下载窗口有其他对话框")
        notice = win32gui.GetDlgItem(child, 65535)
        if not win32gui.GetWindowText(notice).startswith(text):
            raise RuntimeError("通达信显示了意外的确认窗口")
        _click(_control(child, button_id, "Button", label))
        _until(lambda: not win32gui.IsWindowVisible(child), 3, cancel, "通达信确认窗口未关闭")


def _download(dialog: int, memory: _ControlMemory, target: date, stocks: dict[str, str],
              periods: tuple[str, ...], cancel: Event, progress: Callable[[str], None] | None) -> None:
    """核对周期、单日及代码后发起通达信下载。"""
    memory.select_tab(_control(dialog, 32954, "SysTabControl32"), 1, "沪深京分钟线", cancel)
    checks = {"1m": _control(dialog, 1425, "Button", "1分钟线数据"),
              "5m": _control(dialog, 1426, "Button", "5分钟线数据")}
    for period, check in checks.items():
        expected = int(period in periods)
        if _send(check, win32con.BM_GETCHECK) != expected:
            _click(check)
        _until(lambda: _send(check, win32con.BM_GETCHECK) == expected, 3, cancel, "分钟周期勾选失败")

    scope = _control(dialog, 1420, "Button", "下载所有沪深京品种的分钟数据")
    if _send(scope, win32con.BM_GETCHECK):
        _click(scope)
    add = win32gui.GetDlgItem(dialog, 25)

    def limited_scope_ready() -> int:
        _confirm_notice(dialog, _LIMIT_NOTICE, 1, "确定", cancel)
        return int(_send(scope, win32con.BM_GETCHECK) == 0 and win32gui.IsWindowVisible(add))

    _until(limited_scope_ready, 5, cancel, "无法限定下载品种")
    selected = _control(dialog, 1732, "SysListView32")
    expected = sorted(code[:6] for code in stocks)
    selected_count = _send(selected, _LVM_GETITEMCOUNT)
    if selected_count != len(expected) or memory.codes(selected) != expected:
        if selected_count:
            _click(_control(dialog, 3, "Button", "清空品种"))

            def download_list_cleared() -> int:
                _confirm_notice(dialog, "您确定清空品种吗?", 6, "是(&Y)", cancel)
                return int(_send(selected, _LVM_GETITEMCOUNT) == 0)

            _until(download_list_cleared, 5, cancel, "无法清空旧下载列表")
        _click(_control(dialog, 25, "Button", "添加品种"))
        picker = _until(lambda: _owned_dialog(dialog, _PICKER_TITLE), 5, cancel, "无法打开品种选择窗口")
        try:
            groups = _control(picker, 1219, "SysListView32")
            securities = _control(picker, 1220, "SysListView32")
            group = memory.find_row(groups, "全部Ａ股")
            # 通达信在处理分类选择时同步填充右栏，首次加载需要更长时间。
            memory.select_row(groups, group, 3, 3, timeout_ms=12000)
            _until(lambda: _send(securities, _LVM_GETITEMCOUNT), 5, cancel, "通达信没有加载 A 股品种清单")
            memory.select_row(securities, -1, 0, 2)
            for name in stocks.values():
                memory.select_row(securities, memory.find_row(securities, name), 2, 2)
            _click(_control(picker, 1, "Button", "确定"))
            _until(lambda: not win32gui.IsWindowVisible(picker), 3, cancel, "品种选择未关闭")
        finally:
            if win32gui.IsWindowVisible(picker):
                _click(_control(picker, 2, "Button", "取消"))
                _until(lambda: not win32gui.IsWindowVisible(picker), 3, Event(), "品种选择未关闭")

    dates = [_control(dialog, control_id, "SysDateTimePick32") for control_id in (1237, 1238)]
    for control in dates:
        memory.select_date(control, target)
    other_periods = [win32gui.GetDlgItem(dialog, control_id) for control_id in (1423, 1424, 1427, 1428, 1429)]
    if (any(memory.date_at(control) != target for control in dates)
            or memory.codes(selected) != expected
            or any(_send(item, win32con.BM_GETCHECK) != int(period in periods) for period, item in checks.items())
            or any(_send(item, win32con.BM_GETCHECK) != 0 for item in other_periods)
            or _send(scope, win32con.BM_GETCHECK) != 0):
        raise RuntimeError("通达信回读的下载日期、周期或指定代码与目标不符")
    if cancel.is_set():
        raise InterruptedError("已停止通达信分钟线任务")
    if progress:
        progress(f"通达信下载日期已核对 {target} 至 {target}，{'、'.join(periods)}，{'、'.join(stocks)}")
    _start_download(dialog, cancel, timeout=120, description=f"{target} 分钟线")


def _start_download(dialog: int, cancel: Event, *, timeout: float, description: str,
                    progress: Callable[[str], None] | None = None) -> None:
    """点击开始后等待通达信明确报告完成，定期转发客户端下载进度。"""
    start = _control(dialog, 1, "Button", "开始下载")
    status = _control(dialog, 1224, "Static")
    previous = win32gui.GetWindowText(status)
    observed_start = False
    _click(start)
    next_log = time.monotonic()

    def completed() -> int:
        nonlocal next_log, observed_start
        message = win32gui.GetWindowText(status)
        if _dialogs(dialog):
            raise RuntimeError(f"通达信下载时出现额外对话框，状态：{message or '暂无'}")
        now = time.monotonic()
        if progress and message and message != previous and now >= next_log:
            progress(message)
            next_log = now + 15
        ready = win32gui.GetWindowText(start) == "开始下载" and win32gui.IsWindowEnabled(start)
        observed_start = observed_start or not ready or message != previous
        return int(observed_start and ready and message.rstrip(".。") == "下载完毕")

    _until(completed, timeout, cancel, f"通达信未报告 {description} 下载完成")


def _download_daily(dialog: int, memory: _ControlMemory, target: date, cancel: Event,
                    progress: Callable[[str], None] | None, *, end_date: date | None = None) -> None:
    """核对日线起止日期及全市场选项，复用客户端同范围的下载。"""
    end = end_date or target
    start = _control(dialog, 1, "Button", require_visible=False)
    status = _control(dialog, 1224, "Static", require_visible=False)
    target_range = f"[{target:%Y%m%d}-{end:%Y%m%d}]"
    matching_download = False
    next_log = time.monotonic()

    def all_markets(require_visible: bool = True) -> int:
        return _control(dialog, 1420, "Button", "下载所有沪深京品种的日线数据",
                        require_visible=require_visible)

    def daily_data(require_visible: bool = True) -> int:
        return _control(dialog, 1424, "Button", "日线和实时行情数据", require_visible=require_visible)

    def idle() -> int:
        nonlocal matching_download, next_log
        message = win32gui.GetWindowText(status)
        if _dialogs(dialog):
            raise TdxDownloadBusy("通达信盘后下载窗口已有确认对话框")
        if win32gui.GetWindowText(start) == "开始下载" and win32gui.IsWindowEnabled(start):
            return 1
        if not matching_download and message.startswith("正在下载沪深京日线数据") and target_range in message:
            # 下载途中客户端可能隐藏窗口，已核验的日期与范围只需读取一次。
            matching_download = all(_send(item, win32con.BM_GETCHECK) == 1
                                    for item in (all_markets(False), daily_data(False)))
        now = time.monotonic()
        if progress and message and now >= next_log:
            progress(message)
            next_log = now + 15
        return 0

    _until(idle, _DAILY_DOWNLOAD_TIMEOUT, cancel, "通达信启动后的盘后下载未结束")
    if matching_download and win32gui.GetWindowText(status).rstrip(".。") == "下载完毕":
        return

    if not win32gui.IsWindowVisible(dialog):
        win32gui.ShowWindow(dialog, win32con.SW_SHOWNA)
    memory.select_tab(_control(dialog, 32954, "SysTabControl32"), 0, "沪深京日线", cancel)
    data = daily_data()
    scope = all_markets()
    for control_id, checkbox in ((1424, data), (1420, scope)):
        label = win32gui.GetWindowText(checkbox)
        if not win32gui.IsWindowEnabled(checkbox):
            raise TdxDownloadBusy(f"通达信「{label}」选项暂不可用")
        if _send(checkbox, win32con.BM_GETCHECK) != 1:
            # 自动复选框先更新勾选状态，再通知父窗口启用日期和全市场等依赖控件。
            _send(checkbox, win32con.BM_SETCHECK, win32con.BST_CHECKED)
            _send(dialog, win32con.WM_COMMAND, win32api.MAKELONG(control_id, win32con.BN_CLICKED), checkbox)
        _until(lambda: _send(checkbox, win32con.BM_GETCHECK) == 1, 3, cancel, f"无法选择通达信「{label}」")
    dates = [_control(dialog, control_id, "SysDateTimePick32") for control_id in (1237, 1238)]
    for control, day in zip(dates, (target, end), strict=True):
        memory.select_date(control, day)
    if ([memory.date_at(control) for control in dates] != [target, end]
            or any(_send(item, win32con.BM_GETCHECK) != 1 for item in (data, scope))):
        raise RuntimeError("通达信回读的日线日期或全市场范围与目标不符")
    if cancel.is_set():
        raise InterruptedError("已停止通达信日线下载")
    span = f"{target} 至 {end}" if end != target else str(target)
    if progress:
        progress(f"通达信下载日期已核对 {span}，范围为沪深京全市场日线")
    _start_download(dialog, cancel, timeout=_DAILY_DOWNLOAD_TIMEOUT, description=f"{span} 沪深京日线",
                    progress=progress)


def _tdx_executable(tdx_path: str, stop: Event) -> Path:
    """核验配置的客户端程序及当前任务取消状态。"""
    executable = (Path(tdx_path) / "TdxW.exe").resolve()
    if not executable.is_file():
        raise FileNotFoundError(f"通达信程序不存在：{executable}")
    if stop.is_set():
        raise InterruptedError("已停止通达信盘后下载任务")
    return executable


@contextmanager
def _download_dialog(executable: Path, stop: Event,
                     progress: Callable[[str], None] | None) -> Iterator[tuple[int, _ControlMemory]]:
    """独占通达信盘后下载窗口，复用已打开的行情客户端或按需启动。"""
    from client.services.tdx_import_service import is_tdx_running

    with closing(win32event.CreateMutex(None, False, r"Local\QTrader.TdxMinuteDownload")) as mutex:
        acquired = win32event.WaitForSingleObject(mutex, 0)
        if acquired == win32event.WAIT_TIMEOUT:
            raise TdxDownloadBusy("另一个通达信盘后下载脚本正在运行")
        try:
            main = _main_window(executable)
            if not main or not win32gui.IsWindowVisible(main):
                launched = None
                if not is_tdx_running(str(executable.parent)):
                    startup = subprocess.STARTUPINFO()
                    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    startup.wShowWindow = win32con.SW_SHOWMINNOACTIVE
                    launched = subprocess.Popen([str(executable)], cwd=executable.parent, startupinfo=startup)
                    if progress:
                        progress(f"脚本已启动通达信进程 PID {launched.pid}")
                main = _wait_for_market_window(executable, launched, stop, progress)
                if launched is not None and not win32gui.IsIconic(main):
                    win32gui.ShowWindow(main, win32con.SW_SHOWMINNOACTIVE)
            if win32gui.GetWindowText(main).split(" - ", 1)[0] != _MAIN_TITLE:
                raise RuntimeError("盘后下载脚本当前只适配通达信金融终端 V7.73")
            if (not win32gui.IsWindowEnabled(main)
                    or any(win32gui.GetWindowText(item) != _INFO_TITLE for item in _dialogs(main))):
                raise TdxDownloadBusy("通达信已有打开的对话框或盘后下载")
            dialog = 0
            try:
                win32gui.PostMessage(main, win32con.WM_COMMAND, _DOWNLOAD_COMMAND, 0)
                dialog = _until(lambda: _owned_dialog(main, _DOWNLOAD_TITLE), 5, stop, "盘后数据下载窗口未打开")
                pid = win32process.GetWindowThreadProcessId(dialog)[1]
                with closing(_ControlMemory(pid)) as memory:
                    yield dialog, memory
            finally:
                if dialog and win32gui.IsWindowVisible(dialog) and not _dialogs(dialog):
                    start = win32gui.GetDlgItem(dialog, 1)
                    if win32gui.GetWindowText(start) == "开始下载" and win32gui.IsWindowEnabled(start):
                        _click(_control(dialog, 2, "Button", "关闭"))
                        _until(lambda: not win32gui.IsWindowVisible(dialog), 3, Event(), "盘后数据下载窗口未关闭")
        finally:
            win32event.ReleaseMutex(mutex)


def download_minute_files(tdx_path: str, target: date, codes: list[str], *,
                          periods: tuple[str, ...] = ("1m", "5m"), cancel: Event | None = None,
                          progress: Callable[[str], None] | None = None) -> None:
    """在当前 Windows 桌面为 1 至 3 只 A 股下载同一天的通达信原始分钟线。"""
    from client.services.qmt_fallback import stock_names_from_mysql

    if (not 1 <= len(codes) <= 3 or len(set(codes)) != len(codes)
            or any(code != f"{code[:6]}.{market_of(code[:6]).upper()}"
                   or not is_a_share(code[:6], market_of(code[:6])) for code in codes)):
        raise ValueError("通达信分钟下载只接受 1 至 3 只不同的 A 股代码")
    if not periods or len(set(periods)) != len(periods) or set(periods) - {"1m", "5m"}:
        raise ValueError("通达信分钟下载周期须为 1m、5m 或两者")
    stop = cancel if cancel is not None else Event()
    executable = _tdx_executable(tdx_path, stop)
    names = stock_names_from_mysql(codes)
    if set(names) != set(codes):
        raise ValueError("缺少通达信品种选择所需的证券名称：" + "、".join(sorted(set(codes) - set(names))))
    with _download_dialog(executable, stop, progress) as (dialog, memory):
        _download(dialog, memory, target, names, periods, stop, progress)


def download_daily_files(tdx_path: str, target: date, *, end_date: date | None = None, cancel: Event | None = None,
                         progress: Callable[[str], None] | None = None) -> None:
    """通过通达信盘后下载获取指定起止日的沪深京全市场日线。"""
    if end_date is not None and end_date < target:
        raise ValueError("日线下载结束日期不能早于起始日期")
    stop = cancel if cancel is not None else Event()
    executable = _tdx_executable(tdx_path, stop)
    with _download_dialog(executable, stop, progress) as (dialog, memory):
        _download_daily(dialog, memory, target, stop, progress, end_date=end_date)


def _run_backfill_day(day: date) -> None:
    """用任务中心执行单个日期，回读结果并输出进度。"""
    from client.services.task_registry import get_task, stop_task, trigger_task

    key = "tdx_minute"
    launched = trigger_task(key, manual=True, params={"start_date": day.isoformat()})
    if not launched["triggered"]:
        raise RuntimeError(f"{day} 分钟补齐无法启动：{launched['reason']}")
    log_count = 0
    try:
        while True:
            state = get_task(key)
            if state is None:
                raise RuntimeError("盘后分钟任务未注册")
            log = state["log"]
            for line in log[log_count:]:
                print(line["msg"], flush=True)
            log_count = len(log)
            if not state["running"]:
                break
            time.sleep(0.25)
    except KeyboardInterrupt:
        stop_task(key)
        raise
    if state["last_error"]:
        raise RuntimeError(state["last_error"])
    result = state["last_result"]
    if not result or state["cancelled"]:
        raise InterruptedError(f"{day} 分钟补齐未完成")
    print(f"{day} 已复核，补入 1m {result['rows_1m']} 根、5m {result['rows_5m']} 根，"
          f"原已齐全 {len(result['already_complete'])} 只", flush=True)


def main() -> None:
    """检查所选交易日的 MySQL 缺口，按日下载、验收与入库。"""
    from pymysql import MySQLError

    from client.services.report_dates import BEIJING
    from client.services.tdx_import_service import (
        format_minute_gap_times, select_post_close_minute_dates, TdxImportService,
    )
    from client.services.trading_calendar import get_calendar

    parser = argparse.ArgumentParser(description="检查并补齐前三只 QTrader 自选 A 股的通达信分钟线")
    parser.add_argument("trade_date", type=date.fromisoformat, help="开始日期，格式为 YYYY-MM-DD")
    parser.add_argument("--end-date", type=date.fromisoformat, help="结束日期，默认只检查一个交易日")
    parser.add_argument("--check", action="store_true", help="仅列出数据库中的缺失日期和时点")
    args = parser.parse_args()
    try:
        calendar = get_calendar().verified_days()
        days = select_post_close_minute_dates(args.trade_date, args.end_date or args.trade_date,
                                              calendar, datetime.now(BEIJING))
        service = TdxImportService()
        codes = service.post_close_watchlist()
        if not codes:
            raise ValueError("自选中没有可采集的 A 股标的")
        if not args.check and not service.config.enabled:
            raise RuntimeError("通达信导入未启用")
        for day in days:
            gaps = service.post_close_minute_gaps(day, codes)
            if not gaps.missing:
                print(f"{day} 自选的 1m 和 5m 数据已齐全", flush=True)
                continue
            for code, missing in gaps.missing.items():
                for period, stamps in missing.items():
                    print(f"{day} {code} {period} 缺 {len(stamps)} 根 "
                          f"（{format_minute_gap_times(stamps, period)}）", flush=True)
            for code, conflicts in gaps.conflicts.items():
                for period, stamps in conflicts.items():
                    print(f"{day} {code} {period} 其他来源占用 "
                          f"（{format_minute_gap_times(stamps, period)}）", flush=True)
            if not args.check:
                _run_backfill_day(day)
    except KeyboardInterrupt:
        parser.exit(130, "已取消通达信分钟补齐\n")
    except (RuntimeError, ValueError, OSError, MySQLError, pywintypes.error) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
