import ctypes
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from common.core import APP_COMMAND


def run():
    if not ctypes.windll.shell32.IsUserAnAdmin():
        args = [os.path.abspath(a) if os.path.exists(a) else a for a in sys.argv[1:]]
        ctypes.windll.shell32.ShellExecuteW(None, "runas", APP_COMMAND[0],
                                            subprocess.list2cmdline([*APP_COMMAND[1:], *args]), None, 1)
        sys.exit(0)
    from windows.backend import main
    main()


if __name__ == "__main__":
    run()
