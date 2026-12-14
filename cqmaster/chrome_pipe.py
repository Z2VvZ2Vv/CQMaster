"""Launch Windows Chrome with the private DevTools pipe used to load extensions."""

import ctypes
from ctypes import wintypes
from contextlib import ExitStack
import json
import msvcrt
import os
import struct
from subprocess import list2cmdline
import _winapi


EXTENDED_STARTUPINFO_PRESENT = 0x80000
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x20002
OPEN_PIPE = 0x09


class StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("reserved", wintypes.LPWSTR),
        ("desktop", wintypes.LPWSTR),
        ("title", wintypes.LPWSTR),
        ("placement", wintypes.DWORD * 8),
        ("show_window", wintypes.WORD),
        ("crt_size", wintypes.WORD),
        ("crt_data", ctypes.c_void_p),
        ("std_handles", wintypes.HANDLE * 3),
        ("attributes", ctypes.c_void_p),
    ]


class ProcessInfo(ctypes.Structure):
    _fields_ = [
        ("process", wintypes.HANDLE),
        ("thread", wintypes.HANDLE),
        ("process_id", wintypes.DWORD),
        ("thread_id", wintypes.DWORD),
    ]


def launch(args, child_read, child_write):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.c_void_p, ctypes.c_void_p,
    ]
    kernel.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel.CreateProcessW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL,
        wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(StartupInfo),
        ctypes.POINTER(ProcessInfo),
    ]
    size = ctypes.c_size_t()
    kernel.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    if not kernel.InitializeProcThreadAttributeList(attributes, 1, 0, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        handles = (wintypes.HANDLE * 2)(child_read, child_write)
        if not kernel.UpdateProcThreadAttribute(attributes, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                                handles, ctypes.sizeof(handles), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
        # Windows' C runtime reads its inherited descriptors from STARTUPINFO.
        # Chrome expects its incoming and outgoing pipes on descriptors 3 and 4.
        descriptor_format = "<i5B5q" if ctypes.sizeof(ctypes.c_void_p) == 8 else "<i5B5i"
        crt_data = ctypes.create_string_buffer(struct.pack(
            descriptor_format, 5, 0, 0, 0, OPEN_PIPE, OPEN_PIPE, -1, -1, -1, child_read, child_write,
        ))
        startup = StartupInfo(cb=ctypes.sizeof(StartupInfo), crt_size=ctypes.sizeof(crt_data) - 1,
                              crt_data=ctypes.addressof(crt_data), attributes=ctypes.addressof(attributes))
        process = ProcessInfo()
        command = ctypes.create_unicode_buffer(list2cmdline(args))
        if not kernel.CreateProcessW(args[0], command, None, None, True, EXTENDED_STARTUPINFO_PRESENT, None, None,
                                     ctypes.byref(startup), ctypes.byref(process)):
            raise ctypes.WinError(ctypes.get_last_error())
        _winapi.CloseHandle(process.thread)
        return process.process
    finally:
        kernel.DeleteProcThreadAttributeList(attributes)


class ChromePipe:
    def __init__(self, args):
        with ExitStack() as child, ExitStack() as parent:
            chrome_read, parent_write = os.pipe()
            child.callback(os.close, chrome_read)
            self.writer = parent.enter_context(os.fdopen(parent_write, "wb", buffering=0))
            parent_read, chrome_write = os.pipe()
            child.callback(os.close, chrome_write)
            self.reader = parent.enter_context(os.fdopen(parent_read, "rb"))
            handles = [msvcrt.get_osfhandle(fd) for fd in (chrome_read, chrome_write)]
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            self.process = launch(args, *handles)
            parent.pop_all()

    def load_extension(self, path):
        self.writer.write(json.dumps({
            "id": 1, "method": "Extensions.loadUnpacked", "params": {"path": str(path)},
        }).encode("utf-8") + b"\0")
        message = bytearray()
        while char := self.reader.read(1):
            if char != b"\0":
                message.extend(char)
                continue
            response = json.loads(message)
            if response.get("id") == 1:
                if "error" in response:
                    raise OSError(response["error"]["message"])
                return response["result"]["id"]
            message.clear()
        raise OSError("Chrome closed before loading the extension.")

    def running(self):
        process = self.process
        return process is not None and _winapi.WaitForSingleObject(process, 0) == _winapi.WAIT_TIMEOUT

    def close(self):
        process = self.process
        if process is None:
            return
        try:
            self.writer.close()
            if _winapi.WaitForSingleObject(process, 4000) == _winapi.WAIT_TIMEOUT:
                try:
                    _winapi.TerminateProcess(process, 1)
                except PermissionError:
                    # Windows may refuse termination while Chrome is already
                    # exiting, before its process handle becomes signalled.
                    if _winapi.WaitForSingleObject(process, 4000) == _winapi.WAIT_TIMEOUT:
                        raise
                else:
                    _winapi.WaitForSingleObject(process, 4000)
        finally:
            try:
                self.reader.close()
            finally:
                self.process = None
                _winapi.CloseHandle(process)
