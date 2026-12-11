import os
import sys


def run_browser_helper():
    if not getattr(sys, "frozen", False):
        return False
    arguments = sys.argv[1:]
    if arguments == ["-m", "browser_harness.daemon"]:
        import runpy

        runpy.run_module("browser_harness.daemon", run_name="__main__", alter_sys=True)
        return True
    if len(arguments) == 9 and arguments[:2] == ["-P", "-c"]:
        from browser_use.browser.local import WATCHDOG

        if arguments[2] == WATCHDOG:
            if sys.stdin is None:
                # The windowed bootloader can omit Python's stdin even when the watchdog has a pipe.
                import ctypes
                from ctypes import wintypes
                import msvcrt

                handle = ctypes.windll.kernel32.GetStdHandle
                handle.restype = wintypes.HANDLE
                fd = msvcrt.open_osfhandle(handle(-10), os.O_RDONLY)
                sys.stdin = os.fdopen(fd, "r")
            sys.argv = ["-c", *arguments[3:]]
            exec(compile(WATCHDOG, "<Browser Use watchdog>", "exec"), {"__name__": "__main__"})
            return True
    return False


if __name__ == "__main__":
    if not run_browser_helper():
        from cqmaster.ui import main

        main()
