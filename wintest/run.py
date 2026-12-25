"""Run kiwix-desktop.exe in real Windows consoles and check what the user sees.

run.py APPDIR RESULTS PART     outer driver, PART is cmd, powershell or none
run.py --inner SHELL APPDIR RESULTS   runs inside a new conhost window, shares
                               it with an interactive shell, types commands into
                               it and reads the text back from the screen buffer
run.py --launch EXE [ARGS]     starts EXE from a process that has no console
"""
import ctypes
import json
import os
import subprocess
import sys
import time
import traceback
from ctypes import wintypes as w
from pathlib import Path

import psutil
from PIL import ImageGrab

EXE = "kiwix-desktop.exe"
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
u32 = ctypes.WinDLL("user32", use_last_error=True)
k32.CreateFileW.restype = w.HANDLE
k32.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p,
                            w.DWORD, w.DWORD, w.HANDLE]
k32.CloseHandle.argtypes = [w.HANDLE]
k32.GetConsoleWindow.restype = w.HWND
ENUMPROC = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
u32.EnumWindows.argtypes = [ENUMPROC, w.LPARAM]
u32.EnumChildWindows.argtypes = [w.HWND, ENUMPROC, w.LPARAM]
u32.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
for f in (u32.IsWindow, u32.IsWindowVisible):
    f.argtypes = [w.HWND]
for f in (u32.GetWindowTextW, u32.GetClassNameW):
    f.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
u32.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]


class CSBI(ctypes.Structure):
    _fields_ = [("size", w._COORD), ("cursor", w._COORD), ("attr", w.WORD),
                ("window", w.SMALL_RECT), ("maxsize", w._COORD)]


class KeyEvent(ctypes.Structure):
    _fields_ = [("down", w.BOOL), ("repeat", w.WORD), ("vk", w.WORD),
                ("scan", w.WORD), ("char", w.WCHAR), ("state", w.DWORD)]


class InputRecord(ctypes.Structure):
    _fields_ = [("type", w.WORD), ("key", KeyEvent)]


k32.GetConsoleScreenBufferInfo.argtypes = [w.HANDLE, ctypes.POINTER(CSBI)]
k32.ReadConsoleOutputCharacterW.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD,
                                            w._COORD, ctypes.POINTER(w.DWORD)]
k32.WriteConsoleInputW.argtypes = [w.HANDLE, ctypes.POINTER(InputRecord),
                                   w.DWORD, ctypes.POINTER(w.DWORD)]


def open_console(name):
    h = k32.CreateFileW(name, 0xC0000000, 3, None, 3, 0, None)
    if h in (None, w.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    return h


def screen():
    h = open_console("CONOUT$")
    try:
        info = CSBI()
        if not k32.GetConsoleScreenBufferInfo(h, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        lines = []
        for y in range(info.cursor.Y + 1):
            buf = ctypes.create_unicode_buffer(info.size.X + 1)
            n = w.DWORD()
            k32.ReadConsoleOutputCharacterW(h, buf, info.size.X, w._COORD(0, y),
                                            ctypes.byref(n))
            lines.append(buf[:n.value].rstrip())
        return "\n".join(lines).strip()
    finally:
        k32.CloseHandle(h)


def type_line(text):
    h = open_console("CONIN$")
    try:
        for i, c in enumerate(text + "\r"):
            if c == "\r":
                time.sleep(0.5)
            for down in (True, False):
                r = InputRecord(1, KeyEvent(down, 1, 0x0D if c == "\r" else 0,
                                            0, c, 0))
                n = w.DWORD()
                if not k32.WriteConsoleInputW(h, ctypes.byref(r), 1, ctypes.byref(n)):
                    raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k32.CloseHandle(h)


def app_pids():
    return {p.pid for p in psutil.process_iter(["name"])
            if (p.info["name"] or "").lower() == EXE}


def kill_app():
    for name in (EXE, "QtWebEngineProcess.exe"):
        subprocess.run(["taskkill", "/F", "/T", "/IM", name], capture_output=True)
    time.sleep(1)


def text_of(fn, hwnd):
    buf = ctypes.create_unicode_buffer(4096)
    fn(hwnd, buf, 4096)
    return buf.value


def windows():
    """All visible top-level windows."""
    found = []

    def cb(hwnd, _):
        if u32.IsWindowVisible(hwnd):
            pid = w.DWORD()
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            found.append({"hwnd": hwnd, "pid": pid.value,
                          "class": text_of(u32.GetClassNameW, hwnd),
                          "title": text_of(u32.GetWindowTextW, hwnd)})
        return True

    u32.EnumWindows(ENUMPROC(cb), 0)
    return found


def app_windows():
    pids = app_pids()
    return [x for x in windows() if x["pid"] in pids]


def box_text(hwnd):
    texts = []

    def cb(child, _):
        texts.append(text_of(u32.GetWindowTextW, child))
        return True

    u32.EnumChildWindows(hwnd, ENUMPROC(cb), 0)
    return " | ".join(t for t in texts if t)


def shot(path):
    try:
        ImageGrab.grab(all_screens=True).save(path)
    except Exception as e:
        Path(str(path) + ".error.txt").write_text(str(e))


def wait_app(timeout=60):
    """Wait until the app has exited or shown a window."""
    start = time.time()
    seen = False
    while time.time() - start < timeout:
        pids = app_pids()
        seen = seen or bool(pids)
        wins = app_windows()
        if wins:
            return seen, wins
        if seen and not pids:
            break
        if not seen and time.time() - start > 10:
            break
        time.sleep(0.05)
    return seen, []


class Report:
    def __init__(self, path):
        self.path = path
        self.items = []

    def add(self, name, ok, detail=""):
        self.items.append({"name": name, "ok": bool(ok), "detail": detail})
        self.path.write_text(json.dumps(self.items, indent=1), encoding="utf-8")


def read_any(path):
    if not path.exists():
        return "<no file>"
    data = path.read_bytes()
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    return data.decode("utf-8-sig", "replace")


def inner(shell, appdir, results):
    rep = Report(results / f"{shell}.json")
    # Undo a "ignore Ctrl+C" state possibly inherited from the CI runner.
    k32.SetConsoleCtrlHandler(None, False)
    handler = ctypes.WINFUNCTYPE(w.BOOL, w.DWORD)(lambda ev: ev == 0)
    k32.SetConsoleCtrlHandler(handler, True)

    ps = shell == "powershell"
    subprocess.Popen("powershell.exe -NoLogo -NoProfile" if ps else "cmd.exe /k",
                     cwd=appdir)
    time.sleep(6)
    app = ".\\" + EXE if ps else EXE

    def run(tag, command):
        type_line("cls")
        time.sleep(1)
        type_line(command)
        seen, wins = wait_app()
        time.sleep(1.5)
        shot(results / f"{shell}-{tag}.png")
        out = screen()
        boxes = [f'{x["title"]}: {box_text(x["hwnd"])}' for x in wins]
        kill_app()
        return seen, boxes, out

    def terminal_case(tag, args, expected):
        seen, boxes, out = run(tag, f"{app} {args}")
        # The first line is the typed command.
        body = "\n".join(out.splitlines()[1:])
        detail = out + (f"\n[WINDOW SHOWN] {boxes}" if boxes else "")
        rep.add(f"{shell}: {tag} is printed in the terminal, no window",
                seen and not boxes and expected in body, detail)

    terminal_case("help", "--help", "Usage:")
    terminal_case("help-all", "--help-all", "Usage:")
    terminal_case("version", "--version", "libzim")
    terminal_case("bad-option", "--bogus", "Unknown option")
    terminal_case("bad-option-stdout-redirected", "--bogus > ignored.txt",
                  "Unknown option")

    pipe = "Out-File piped.txt" if ps else 'findstr /r "." > piped.txt'
    for tag, args, name, expected in (
            ("stdout-to-file", "--version > out.txt", "out.txt", "libzim"),
            ("stderr-to-file", "--bogus 2> err.txt", "err.txt", "Unknown option"),
            ("pipe", f"--version | {pipe}", "piped.txt", "libzim")):
        target = appdir / name
        target.unlink(missing_ok=True)
        seen, boxes, out = run(tag, f"{app} {args}")
        content = read_any(target)
        leaked = expected in "\n".join(out.splitlines()[1:])
        rep.add(f"{shell}: {tag} gets the output, terminal does not",
                seen and not boxes and expected in content and not leaked,
                f"{out}\n[{name}]\n{content}"
                + (f"\n[WINDOW SHOWN] {boxes}" if boxes else ""))

    # Normal GUI start from the shell.
    type_line("cls")
    time.sleep(1)
    type_line(app)
    seen, wins = wait_app(120)
    time.sleep(8)
    shot(results / f"{shell}-gui.png")
    rep.add(f"{shell}: normal start opens the main window",
            wins and app_pids() and wins[0]["class"] != "#32770", str(wins))
    pids = (w.DWORD * 64)()
    n = k32.GetConsoleProcessList(pids, 64)
    attached = set(pids[:n])
    rep.add(f"{shell}: running app is detached from the console",
            app_pids() and not (attached & app_pids()),
            f"attached: {sorted(attached)}, app: {sorted(app_pids())}")
    type_line("echo prompt-works")
    time.sleep(2)
    out = screen()
    rep.add(f"{shell}: prompt is usable while the app runs",
            "\nprompt-works" in out, out)

    # A control process proves that Ctrl+C really reaches this console.
    control = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    time.sleep(3)
    k32.GenerateConsoleCtrlEvent(0, 0)
    time.sleep(5)
    rep.add(f"{shell}: app survives Ctrl+C in the terminal",
            app_pids() and control.poll() is not None,
            f"app: {sorted(app_pids())}, control process exit: {control.poll()}")
    (results / f"{shell}-hwnd.txt").write_text(str(k32.GetConsoleWindow()))


def no_terminal(appdir, results, rep, me):
    def launch(*args):
        subprocess.Popen([*me, "--launch", str(appdir / EXE), *args],
                         creationflags=0x8)  # DETACHED_PROCESS

    consoles = ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS",
                "PseudoConsoleWindow")
    before = {x["hwnd"] for x in windows()}
    launch()
    seen, wins = wait_app(120)
    time.sleep(8)
    shot(results / "no-terminal-gui.png")
    extra = [x for x in windows()
             if x["hwnd"] not in before and x["class"] in consoles]
    rep.add("no terminal: app opens without a console window",
            wins and app_pids() and not extra, f"app: {wins}\nconsoles: {extra}")
    kill_app()

    launch("--help")
    seen, wins = wait_app()
    shot(results / "no-terminal-help.png")
    text = "; ".join(box_text(x["hwnd"]) for x in wins)
    rep.add("no terminal: --help still shows Qt's message box",
            "Usage:" in text, text)
    kill_app()


def outer(appdir, results, part):
    results.mkdir(exist_ok=True)
    for k in list(os.environ):
        if k.upper().startswith("QT"):
            del os.environ[k]
    kill_app()
    rep = Report(results / "outer.json")
    me = [sys.executable, os.path.abspath(__file__)]

    for shell in ("cmd", "powershell"):
        if shell != part:
            continue
        # conhost.exe forces a classic console window of its own.
        subprocess.Popen(["conhost.exe", *me, "--inner", shell, str(appdir),
                          str(results)])
        hwnd_file = results / f"{shell}-hwnd.txt"
        end = time.time() + 900
        while not hwnd_file.exists() and time.time() < end:
            if (results / f"{shell}-error.txt").exists():
                break
            time.sleep(1)
        if not hwnd_file.exists():
            err = results / f"{shell}-error.txt"
            rep.add(f"{shell}: test session completed", False,
                    err.read_text() if err.exists() else "timeout")
            kill_app()
            continue
        time.sleep(1)
        hwnd = int(hwnd_file.read_text())
        u32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE: the window's X button
        start = time.time()
        while u32.IsWindow(hwnd) and time.time() - start < 45:
            time.sleep(0.2)
        took = time.time() - start
        closed = not u32.IsWindow(hwnd)
        time.sleep(3)
        shot(results / f"{shell}-terminal-closed.png")
        rep.add(f"{shell}: app survives closing the terminal",
                closed and app_pids(),
                f"terminal closed: {closed} after {took:.1f} s, "
                f"app: {sorted(app_pids())}")
        kill_app()
        time.sleep(3)
        rep.add(f"{shell}: terminal is gone once the app has exited",
                not u32.IsWindow(hwnd))

    if part == "none":
        no_terminal(appdir, results, rep, me)

    items = []
    for name in ("cmd", "powershell", "outer"):
        p = results / f"{name}.json"
        if p.exists():
            items += json.loads(p.read_text(encoding="utf-8"))
    out = []
    for i in items:
        mark = "PASS" if i["ok"] else "FAIL"
        out.append(f"{mark}  {i['name']}\n" + "\n".join(
            "      " + l for l in i["detail"].splitlines()))
    text = "\n".join(out)
    (results / "report.txt").write_text(text, encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(text)
    failed = sum(not i["ok"] for i in items)
    print(f"\n{len(items) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    if sys.argv[1] == "--launch":
        subprocess.Popen(sys.argv[2:])
    elif sys.argv[1] == "--inner":
        res = Path(sys.argv[4])
        try:
            inner(sys.argv[2], Path(sys.argv[3]), res)
        except BaseException:
            (res / f"{sys.argv[2]}-error.txt").write_text(traceback.format_exc())
    else:
        sys.exit(outer(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(),
                       sys.argv[3]))
