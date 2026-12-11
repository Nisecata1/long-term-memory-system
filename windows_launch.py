"""Start the local application under the desktop's process lifetime on Windows."""

import ctypes
import subprocess
from ctypes import wintypes
from pathlib import Path


def spawn_from_desktop(command: list[str], cwd: str | Path, visible: bool = False) -> int:
    """Avoid inheriting an MCP host's kill-on-close job, including venv children.

    Uses PROC_THREAD_ATTRIBUTE_PARENT_PROCESS with the current desktop shell.
    https://learn.microsoft.com/windows/win32/api/processthreadsapi/nf-processthreadsapi-updateprocthreadattribute
    """
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)

    class StartupInfo(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("reserved", wintypes.LPWSTR),
            ("desktop", wintypes.LPWSTR),
            ("title", wintypes.LPWSTR),
            ("x", wintypes.DWORD),
            ("y", wintypes.DWORD),
            ("width", wintypes.DWORD),
            ("height", wintypes.DWORD),
            ("x_chars", wintypes.DWORD),
            ("y_chars", wintypes.DWORD),
            ("fill", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("show", wintypes.WORD),
            ("reserved_size", wintypes.WORD),
            ("reserved_bytes", ctypes.POINTER(wintypes.BYTE)),
            ("stdin", wintypes.HANDLE),
            ("stdout", wintypes.HANDLE),
            ("stderr", wintypes.HANDLE),
        ]

    class StartupInfoEx(ctypes.Structure):
        _fields_ = [("startup", StartupInfo), ("attributes", ctypes.c_void_p)]

    class ProcessInfo(ctypes.Structure):
        _fields_ = [
            ("process", wintypes.HANDLE),
            ("thread", wintypes.HANDLE),
            ("pid", wintypes.DWORD),
            ("tid", wintypes.DWORD),
        ]

    user.GetShellWindow.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    kernel.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(StartupInfoEx),
        ctypes.POINTER(ProcessInfo),
    ]
    shell = user.GetShellWindow()
    if not shell:
        raise RuntimeError("Windows 桌面启动入口不可用，请手动运行 run.ps1 start。")
    parent_pid = wintypes.DWORD()
    user.GetWindowThreadProcessId(shell, ctypes.byref(parent_pid))
    parent = kernel.OpenProcess(0x0080, False, parent_pid.value)  # PROCESS_CREATE_PROCESS
    if not parent:
        raise ctypes.WinError(ctypes.get_last_error())
    initialized = False
    try:
        size = ctypes.c_size_t()
        kernel.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        attributes = ctypes.cast(buffer, ctypes.c_void_p)
        if not kernel.InitializeProcThreadAttributeList(attributes, 1, 0, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        initialized = True
        parent_handle = wintypes.HANDLE(parent)
        if not kernel.UpdateProcThreadAttribute(
            attributes, 0, 0x00020000, ctypes.byref(parent_handle), ctypes.sizeof(parent_handle), None, None
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        startup = StartupInfoEx()
        startup.startup.cb = ctypes.sizeof(startup)
        startup.startup.flags = 1  # STARTF_USESHOWWINDOW
        startup.startup.show = 1 if visible else 0
        startup.attributes = attributes
        info = ProcessInfo()
        flags = 0x00080000 | subprocess.CREATE_NEW_PROCESS_GROUP  # EXTENDED_STARTUPINFO_PRESENT
        flags |= subprocess.CREATE_NEW_CONSOLE if visible else subprocess.CREATE_NO_WINDOW
        line = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
        if not kernel.CreateProcessW(
            None, line, None, None, False, flags, None, str(cwd), ctypes.byref(startup), ctypes.byref(info)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(info.thread)
        kernel.CloseHandle(info.process)
        return info.pid
    finally:
        if initialized:
            kernel.DeleteProcThreadAttributeList(attributes)
        kernel.CloseHandle(parent)
