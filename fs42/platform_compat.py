"""Small cross-platform shims.

Everything here exists because a call upstream makes is either unavailable or
silently wrong on Windows.  Keeping them in one place makes it obvious what
the porting surface actually is.
"""

import errno
import logging
import os
import subprocess

_l = logging.getLogger("PLATFORM")

IS_WINDOWS = os.name == "nt"

# subprocess flag that keeps a console window from flashing over fullscreen
# video every time we shell out to ffprobe.
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0


def no_window_kwargs() -> dict:
    """subprocess kwargs that suppress a console flash on Windows."""
    if not IS_WINDOWS:
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    return {"creationflags": CREATE_NO_WINDOW, "startupinfo": startupinfo}


def run_hidden(cmd, **kwargs):
    """subprocess.run with no console flash and text output by default."""
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    kwargs.update(no_window_kwargs())
    return subprocess.run(cmd, **kwargs)


def pid_alive(pid: int) -> bool:
    """Is this process id currently running?

    ``os.kill(pid, 0)`` is the POSIX idiom, but on Windows ``os.kill`` maps to
    ``TerminateProcess`` for every signal except CTRL_C_EVENT/CTRL_BREAK_EVENT
    - so the usual liveness probe *kills* the process it was meant to test.
    Upstream does exactly that in the ticker and now-playing single-instance
    guards.
    """
    if pid is None or pid <= 0:
        return False
    if not IS_WINDOWS:
        try:
            os.kill(pid, 0)
        except OSError as e:
            return e.errno == errno.EPERM
        return True

    import ctypes
    from ctypes import wintypes

    SYNCHRONIZE = 0x00100000
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(
        SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid
    )
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return code.value == STILL_ACTIVE
        return False
    finally:
        kernel32.CloseHandle(handle)


def kill_stray(pid, name_prefix: str) -> bool:
    """Kill process ``pid`` if it is still running and is what we think it is.

    For cleaning up after a component that died without closing its helper -
    above all the player's mpv, which otherwise stays fullscreen and on top
    with nothing left to control it.  The name check guards against a
    recycled process id.  POSIX has process groups for this (see the
    supervisor); Windows has nothing as simple, hence this.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or pid == os.getpid() or not pid_alive(pid):
        return False
    try:
        import psutil

        process = psutil.Process(pid)
        wanted = name_prefix.lower()
        # The bundled Linux mpv runs through a loader, so its process name
        # is not "mpv"; the program path on its command line still is.
        names = [process.name()] + [os.path.basename(part) for part in process.cmdline()[:6]]
        if not any(name.lower().startswith(wanted) for name in names):
            return False
        process.kill()
        try:
            process.wait(timeout=3)
        except psutil.Error:
            pass
        return True
    except Exception as e:
        _l.debug("Could not stop stray process %s: %s", pid, e)
        return False


def mpv_ipc_name(suffix=None) -> str:
    """Endpoint name to hand to python-mpv-jsonipc.

    python_mpv_jsonipc prefixes ``\\\\.\\pipe\\`` itself on Windows, so we must
    pass a bare name there - passing a full pipe path yields a doubled prefix
    and a connection that never opens.  On POSIX it wants a real filesystem
    path.
    """
    # PID alone is not unique enough: PIDs are reused, and an mpv left behind
    # by a crashed session would still be serving the old name - the new
    # player then talks to the wrong mpv and everything falls over as soon as
    # that one goes away.  A random tail makes each session's endpoint its own.
    import secrets

    token = suffix if suffix is not None else f"{os.getpid()}-{secrets.token_hex(3)}"
    if IS_WINDOWS:
        return f"fs42-mpv-{token}"
    from fs42 import paths

    return str(paths.cache(f"mpv-{token}.socket"))


def terminate_ipc_endpoint(endpoint: str):
    """Clean up a stale unix socket.  No-op for Windows named pipes."""
    if IS_WINDOWS or not endpoint:
        return
    try:
        os.unlink(endpoint)
    except OSError:
        pass


class InstanceLock:
    """Advisory single-instance lock backed by a real file lock.

    Replaces the tempdir PID files upstream uses, which race and (see
    ``pid_alive``) probe liveness with a call that kills processes on Windows.
    """

    def __init__(self, path):
        self.path = str(path)
        self._handle = None

    def acquire(self) -> bool:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        try:
            self._handle = open(self.path, "a+")
        except OSError as e:
            _l.warning("Could not open instance lock %s: %s", self.path, e)
            return True  # fail open - a lock problem should not block playback

        try:
            if IS_WINDOWS:
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._handle.close()
            self._handle = None
            return False

        self._handle.seek(0)
        self._handle.truncate()
        self._handle.write(str(os.getpid()))
        self._handle.flush()
        return True

    def release(self):
        if self._handle is None:
            return
        try:
            if IS_WINDOWS:
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._handle.close()
            self._handle = None

    def __enter__(self):
        self.acquired = self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def install_shutdown_handlers(callback):
    """Register the platform's 'please stop' signals.

    SIGTERM can be registered on Windows but is never delivered; SIGBREAK is
    the closest equivalent and does arrive for console apps.
    """
    import signal

    names = ["SIGINT"]
    names.append("SIGBREAK" if IS_WINDOWS else "SIGTERM")
    for name in names:
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, lambda s, f: callback(s))
        except (ValueError, OSError) as e:
            # Not the main thread, or unsupported on this platform.
            _l.debug("Could not install handler for %s: %s", name, e)


def atomic_write_text(path, text: str, encoding="utf-8"):
    """Write a file so readers never observe a partial result.

    ``os.replace`` is atomic on both NTFS and POSIX.  Upstream truncates and
    rewrites in place, which produces torn reads on Linux and PermissionError
    on Windows when a reader has the file open.
    """
    import tempfile

    path = str(path)
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=".fs42-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(text)
        # On Windows the swap fails with a PermissionError while any other
        # process (the player, the web console) has the file open for
        # reading; those opens last milliseconds, so wait them out.
        for attempt in range(40):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if not IS_WINDOWS or attempt == 39:
                    raise
                import time

                time.sleep(0.05)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------
# Keyboard focus (Windows)
#
# Windows refuses to let a background process bring a window to the front,
# and every process here is "background" from its point of view: the user
# double-clicked the supervisor, which spawned the player, which spawned mpv.
# So the fullscreen video can come up without keyboard focus, and Escape,
# the arrows and the number keys go to whatever had it before.  The usual
# workaround - a synthetic Alt tap right before SetForegroundWindow - is what
# focus_window_of_pid does.  On other platforms the window manager handles
# this and the call is a no-op.
# --------------------------------------------------------------------------

def _windows_of_pid(pid: int):
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _lparam):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True

    user32.EnumWindows(visit, 0)
    return found


def focus_window_of_pid(pid: int) -> bool:
    """Bring the visible top-level window of ``pid`` to the foreground.

    Returns True once that window is the foreground window.

    Windows only lets the foreground process (or one it allows) change the
    foreground window.  This used to tap Alt first to get around that, but a
    lone Alt press-and-release puts whichever window has focus into menu
    mode - so after closing the menu the next arrow key opened the video
    window's system menu instead of changing channel.  Now: a plain attempt,
    then borrowing the foreground thread's input state (AttachThreadInput),
    then a zero-distance mouse nudge, which counts as input from us without
    pressing anything.
    """
    if not IS_WINDOWS or not pid:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]

        windows = _windows_of_pid(pid)
        if not windows:
            return False
        hwnd = windows[0]

        def is_foreground():
            return (user32.GetForegroundWindow() or 0) == (hwnd or 0)

        if is_foreground() or user32.SetForegroundWindow(hwnd) and is_foreground():
            return True

        foreground = user32.GetForegroundWindow()
        their_thread = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
        our_thread = kernel32.GetCurrentThreadId()
        attached = False
        if their_thread and their_thread != our_thread:
            attached = bool(user32.AttachThreadInput(our_thread, their_thread, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(our_thread, their_thread, False)
        if is_foreground():
            return True

        MOUSEEVENTF_MOVE = 0x0001
        user32.mouse_event(MOUSEEVENTF_MOVE, 0, 0, 0, 0)
        user32.SetForegroundWindow(hwnd)
        return is_foreground()
    except Exception:
        return False


def allow_any_foreground():
    """Let any process take the foreground next (call from the foreground app)."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes

        ASFW_ANY = -1
        ctypes.windll.user32.AllowSetForegroundWindow(ASFW_ANY)
    except Exception:
        pass


def focus_window_of_pid_soon(pid: int, attempts: int = 20, interval: float = 0.5):
    """focus_window_of_pid on a background thread, retrying while the window
    is still being created."""
    if not IS_WINDOWS or not pid:
        return
    import threading
    import time

    def worker():
        for _ in range(attempts):
            if focus_window_of_pid(pid):
                return
            time.sleep(interval)

    threading.Thread(target=worker, name="fs42-focus", daemon=True).start()
