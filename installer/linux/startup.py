import os
import pwd
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from common.core import APP_COMMAND

MS_MOVE = 8192
CLONE_NEWNS = 0x20000
SESSION_VARIABLES = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
                     "LANG", "LANGUAGE", "LC_ALL", "LC_MESSAGES")


def elevate():
    if os.geteuid() == 0 or sys.argv[1:2] == ["--choose"] or not shutil.which("pkexec"):
        return
    if "XAUTHORITY" not in os.environ and os.path.isfile(os.path.expanduser("~/.Xauthority")):
        os.environ["XAUTHORITY"] = os.path.expanduser("~/.Xauthority")
    env = [f"{k}={os.environ[k]}" for k in SESSION_VARIABLES if k in os.environ]
    args = [os.path.abspath(a) if os.path.exists(a) else a for a in sys.argv[1:]]
    os.execvp("pkexec", ["pkexec", "env", *env, *APP_COMMAND, *args])


def unescape(path):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), path)


def read_mounts(pid):
    mounts = {}
    with open(f"/proc/{pid}/mountinfo", errors="surrogateescape") as f:
        for x in (line.split() for line in f):
            end = x.index("-", 6)
            mounts[x[0]] = (x[1], unescape(x[4]), x[2], unescape(x[end + 2]),
                            any(o.startswith("shared:") for o in x[6:end]))
    return mounts


def unmount_in(pid, ids):
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)

    def call(name, *args):
        if getattr(libc, name)(*[os.fsencode(a) if isinstance(a, str) else a for a in args]):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), args[0])

    def move(source, target):
        call("mount", source, target, None, MS_MOVE, None)

    mounts = read_mounts(pid)
    root = os.open(f"/proc/{pid}/root", os.O_RDONLY)
    with open(f"/proc/{pid}/ns/mnt") as ns:
        call("setns", ns.fileno(), CLONE_NEWNS)
    os.fchdir(root)
    os.chroot(".")

    def chain(i):
        found = []
        while i in mounts and i not in found:
            found.append(i)
            i = mounts[i][0]
        return found

    def inside(path, base):
        return path == base or path.startswith(base.rstrip("/") + "/")

    def layers(i):
        count, top = 1, i
        while top := next((m for m, (parent, point, *_) in mounts.items()
                           if parent == top and point == mounts[i][1]), None):
            count += 1
        return count

    def holder(path):
        found = [m for m, (_, point, *_) in mounts.items() if inside(path, point)]
        deepest = max(len(mounts[m][1]) for m in found)
        found = [m for m in found if len(mounts[m][1]) == deepest]
        return next(m for m in found if not any(mounts[n][0] == m for n in found))

    def usable(path, covers):
        return (os.path.isdir(path) and os.access(path, os.W_OK) and not mounts[holder(path)][4]
                and not any(inside(path, mounts[m][1]) for m in covers))

    for below in sorted((chain(i) for i in ids if i in mounts), key=len, reverse=True):
        target = mounts[below[0]][1]
        covers = sorted((m for m, (parent, point, *_) in mounts.items()
                         if m not in below and parent in below and inside(target, point)),
                        key=lambda m: len(mounts[m][1]))
        spare = next((d for d in ("/tmp", "/run", "/dev", "/") if usable(d, covers)), None)
        if covers and not spare:
            raise OSError(f"no private writable folder to move the mounts over {target} aside")
        moved = []
        try:
            for cover in covers:
                for _ in range(layers(cover)):
                    moved.append((mounts[cover][1], tempfile.mkdtemp(prefix="porteux-move-", dir=spare)))
                    move(*moved[-1])
            call("umount2", target, 0)
            del mounts[below[0]]
        finally:
            for point, spot in reversed(moved):
                try:
                    move(spot, point)
                    os.rmdir(spot)
                except OSError as e:
                    print(f"couldn't put {point} back: {e}", file=sys.stderr)


def session_user():
    uid = int(os.environ.get("PKEXEC_UID") or os.environ.get("SUDO_UID") or 0)
    return pwd.getpwuid(uid) if uid else None


def parent_pid(pid):
    with open(f"/proc/{pid}/stat") as f:
        return int(f.read().rsplit(")", 1)[1].split()[1])


def user_session_env(uid, keys=("DBUS_SESSION_BUS_ADDRESS",)):
    pids = []
    pid = os.getppid()
    try:
        while pid > 1:
            pids.append(pid)
            pid = parent_pid(pid)
    except (OSError, ValueError, IndexError):
        pass
    pids += sorted(int(p) for p in os.listdir("/proc") if p.isdigit())
    for pid in pids:
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            with open(f"/proc/{pid}/environ", "rb") as f:
                env = dict(v.split(b"=", 1) for v in f.read().split(b"\0") if b"=" in v)
        except OSError:
            continue
        if any(k.encode() in env for k in keys):
            return {k.decode(errors="replace"): v.decode(errors="replace") for k, v in env.items()}
    return {}


def adopt_user_display():
    user = session_user()
    if os.geteuid() != 0 or not user:
        return
    session = user_session_env(user.pw_uid, ("WAYLAND_DISPLAY", "DISPLAY"))
    for key in ("WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DISPLAY", "XAUTHORITY"):
        if key not in os.environ and key in session:
            os.environ[key] = session[key]
    xauthority = os.path.join(user.pw_dir, ".Xauthority")
    if "XAUTHORITY" not in os.environ and os.path.isfile(xauthority):
        os.environ["XAUTHORITY"] = xauthority
    os.environ.setdefault("GSETTINGS_BACKEND", "memory")
    os.environ.setdefault("NO_AT_BRIDGE", "1")


def run():
    if sys.argv[1:2] == ["--unmount-in"]:
        try:
            unmount_in(sys.argv[2], sys.argv[3:])
        except Exception as e:
            sys.exit(str(e))
        sys.exit(0)
    elevate()
    adopt_user_display()
    from linux.backend import main
    main()


if __name__ == "__main__":
    run()
