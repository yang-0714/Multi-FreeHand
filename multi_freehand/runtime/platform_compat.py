"""Portable file locks, process control and executable launchers (standard library only)."""
from __future__ import annotations

import errno
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time

WINDOWS = os.name == "nt"
LOCK_EX, LOCK_NB, LOCK_UN = 2, 4, 8
_job_handle = None


def configure_stdio() -> None:
    """Use UTF-8 for our JSON protocol and for Python children on Windows."""
    if WINDOWS:
        os.environ["PYTHONIOENCODING"] = "utf-8"
        os.environ["PYTHONUTF8"] = "1"
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")


def own_process_tree() -> None:
    """Keep runtime descendants in a Windows job until this process exits.

    Call only in the runtime or a channel worker, before launching descendants.
    Never call in the CLI/web owner: a detached runtime must outlive those launchers.
    The non-inheritable handle intentionally stays open for the process lifetime.
    """
    global _job_handle
    if not WINDOWS or _job_handle is not None:
        return
    import ctypes
    from ctypes import wintypes as w

    class Basic(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                    ("flags", w.DWORD), ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t),
                    ("active", w.DWORD), ("affinity", ctypes.c_size_t),
                    ("priority", w.DWORD), ("scheduling", w.DWORD)]

    class IO(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in
                    ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]

    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", IO), ("process_memory", ctypes.c_size_t),
                    ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t),
                    ("peak_job", ctypes.c_size_t)]

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
    api.CreateJobObjectW.restype = w.HANDLE
    api.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    api.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    api.GetCurrentProcess.restype = w.HANDLE
    api.CloseHandle.argtypes = [w.HANDLE]
    handle = api.CreateJobObjectW(None, None)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    info = Extended()
    info.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    try:
        if not api.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not api.AssignProcessToJobObject(handle, api.GetCurrentProcess()):
            raise ctypes.WinError(ctypes.get_last_error())
    except BaseException:
        api.CloseHandle(handle)
        raise
    _job_handle = handle


def find_executable(name: str, environ: dict[str, str], skip_dirs=()) -> str | None:
    """Search an explicit PATH, honoring Windows PATHEXT and excluding our shims."""
    skipped = {Path(folder).resolve() for folder in skip_dirs}
    extensions = [""]
    if WINDOWS and not Path(name).suffix:
        extensions = [ext.lower() for ext in environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if ext]
    for entry in environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        directory = Path(entry.strip('"')).expanduser()
        if directory.resolve() in skipped:
            continue
        for ext in extensions:
            candidate = directory / (name + ext)
            if candidate.is_file() and (WINDOWS or os.access(candidate, os.X_OK)):
                return str(candidate)
    return None


def flock(file, operation: int) -> None:
    """Exclusive advisory lock; contention on a nonblocking acquire raises BlockingIOError."""
    fd = file if isinstance(file, int) else file.fileno()
    if not WINDOWS:
        import fcntl
        fcntl.flock(fd, operation)
        return
    import msvcrt
    position = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                # Windows permits locking a byte beyond EOF, including an empty lock file.
                msvcrt.locking(fd, msvcrt.LK_UNLCK if operation & LOCK_UN else msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if operation & LOCK_UN or exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if operation & LOCK_NB:
                    raise BlockingIOError(errno.EAGAIN, "file is locked") from exc
                time.sleep(0.05)
    finally:
        os.lseek(fd, position, os.SEEK_SET)


def process_options(*, detached: bool = False) -> dict:
    if WINDOWS:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP
        if detached:
            flags |= subprocess.DETACHED_PROCESS
        return {"creationflags": flags}
    return {"start_new_session": True}


def pid_alive(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if WINDOWS:
        import ctypes
        from ctypes import wintypes
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.OpenProcess.restype = wintypes.HANDLE
        api.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # Access denied still means the process exists.
        try:
            code = wintypes.DWORD()
            if not api.GetExitCodeProcess(handle, ctypes.byref(code)):
                raise ctypes.WinError(ctypes.get_last_error())
            return code.value == 259  # STILL_ACTIVE
        finally:
            api.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def terminate_tree(pid: int, *, force: bool = False) -> None:
    if pid <= 0 or pid == os.getpid():
        raise ValueError("refusing to terminate the current process or an invalid PID")
    if WINDOWS:
        # /T includes descendants; never use os.kill(pid, 0) on Windows (it terminates).
        command = ["taskkill", "/PID", str(pid), "/T"]
        result = subprocess.run(command + (["/F"] if force else []), capture_output=True)
        if result.returncode and pid_alive(pid):
            result = subprocess.run(command + ["/F"], capture_output=True)
            if result.returncode and pid_alive(pid):
                raise OSError("could not terminate process tree")
        return
    try:
        sig = signal.SIGKILL if force else signal.SIGTERM
        if os.getpgid(pid) == pid:
            os.killpg(pid, sig)
        else:
            os.kill(pid, sig)
    except ProcessLookupError:
        pass


def shell_command(command: str) -> list[str]:
    configured = os.environ.get("MULTI_FREEHAND_BASH")
    if configured:
        shell = shutil.which(configured)
        if not shell:
            raise RuntimeError("MULTI_FREEHAND_BASH does not point to an executable Bash")
    elif WINDOWS:
        candidates = [
            Path(os.environ.get(key, "")) / suffix
            for key, suffix in (("ProgramFiles", "Git/bin/bash.exe"),
                                ("ProgramFiles(x86)", "Git/bin/bash.exe"),
                                ("LOCALAPPDATA", "Programs/Git/bin/bash.exe"))
            if os.environ.get(key)
        ]
        shell = next((str(path) for path in candidates if path.is_file()), None)
        shell = shell or shutil.which("bash")
        if shell and "system32" in shell.lower().replace("\\", "/").split("/"):
            shell = None  # WSL's launcher cannot run native Windows Python with these paths.
        if not shell:
            raise RuntimeError("Install Git Bash (Git for Windows), or set MULTI_FREEHAND_BASH to bash.exe")
    else:
        shell = shutil.which("bash")
        if not shell:
            raise RuntimeError("Install bash, or set MULTI_FREEHAND_BASH to its executable")
    return [shell, "-lc", command]


def command_argv(argv: list[str], environ: dict[str, str] | None = None) -> list[str]:
    """Resolve Windows Python/npm launchers without passing arguments through cmd.exe."""
    if not WINDOWS or not argv:
        return list(argv)
    env = os.environ if environ is None else environ
    executable = (find_executable(argv[0], env) if environ is not None else shutil.which(argv[0])) or argv[0]
    path = Path(executable)
    if path.suffix.lower() not in (".cmd", ".bat"):
        return [executable, *argv[1:]]
    helper = path.with_suffix(".launcher.py")
    if helper.is_file():
        return [sys.executable, str(helper), *argv[1:]]
    # Standard npm-generated launchers name a Node script relative to %dp0%.
    text = path.read_text(encoding="utf-8-sig")
    scripts = re.findall(r'"%dp0%[\\/]([^"]+)"', text, re.IGNORECASE)
    # Node's bundled npm/npx use variables and %~dp0%, unlike global npm shims.
    if path.stem.lower() in ("npm", "npx"):
        scripts.insert(0, f"node_modules/npm/bin/{path.stem.lower()}-cli.js")
    for script in scripts:
        target = path.parent / script.replace("\\", "/")
        if target.is_file() and target.suffix.lower() not in (".exe", ".cmd", ".bat"):
            local_node = path.parent / "node.exe"
            node = str(local_node) if local_node.is_file() else (
                find_executable("node", env) if environ is not None else shutil.which("node"))
            if node:
                return [node, str(target), *argv[1:]]
    raise RuntimeError(f"Cannot launch {path.name} directly; configure an .exe or an explicit interpreter and script")


def write_launcher(path: Path, argv: list[str], *, pythonpath: Path, env: dict[str, str] | None = None) -> Path:
    """Generate POSIX and native Windows entry points; arguments remain separate argv values."""
    path.parent.mkdir(parents=True, exist_ok=True)
    values = dict(env or {})
    exports = "".join(f"export {key}={shlex.quote(value)}\n" for key, value in values.items())
    path.write_bytes((
        "#!/bin/sh\n" + exports
        + f'export PYTHONPATH={shlex.quote(str(pythonpath))}"${{PYTHONPATH:+:${{PYTHONPATH}}}}"\n'
        + f"exec {shlex.join(argv)} \"$@\"\n"
    ).encode("utf-8"))
    path.chmod(0o755)
    if WINDOWS:
        helper = path.with_name(path.name + ".launcher.py")
        helper.write_text(
            "import os, sys, subprocess\n"
            f"os.environ.update({values!r})\n"
            f"sys.path.insert(0, {str(pythonpath)!r})\n"
            f"os.environ['PYTHONPATH'] = {str(pythonpath)!r} + os.pathsep + os.environ.get('PYTHONPATH', '')\n"
            "from multi_freehand.runtime.platform_compat import command_argv, configure_stdio\n"
            "configure_stdio()\n"
            f"raise SystemExit(subprocess.call(command_argv({argv!r} + sys.argv[1:])))\n",
            encoding="utf-8",
        )
        cmd = path.with_name(path.name + ".cmd")
        # %* forwards cmd's original argument spelling; delayed expansion would corrupt exclamation marks.
        cmd.write_bytes((
            '@echo off\nsetlocal DisableDelayedExpansion\n'
            'for /f "tokens=2 delims=:" %%p in (\'chcp\') do set "_mfh_codepage=%%p"\n'
            'chcp 65001 >nul\n'
            f'"{sys.executable.replace("%", "%%")}" "%~dp0{helper.name}" %*\n'
            'set "_mfh_exit=%errorlevel%"\n'
            'if defined _mfh_codepage chcp %_mfh_codepage% >nul\n'
            "exit /b %_mfh_exit%\n"
        ).replace("\n", "\r\n").encode("utf-8"))
        # Git Bash invokes this sibling directly; let native Python manage its PATH separator.
        path.write_bytes((
            "#!/bin/sh\n"
            f"exec {shlex.quote(Path(sys.executable).as_posix())} {shlex.quote(helper.as_posix())} \"$@\"\n"
        ).encode("utf-8"))
        return cmd
    return path
