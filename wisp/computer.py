"""Computer control on Windows: read a window's controls (UI Automation) and send mouse/keyboard input.

No packages: every call runs a short PowerShell script that loads a few user32 functions with Add-Type (C# P/Invoke),
like vision.CAPTURE_PS. The process is made DPI-aware first, so element coordinates and clicks are both physical
screen pixels. Nothing the model chooses is ever spliced into a script: integers go through int(), key names are
mapped to virtual-key codes from a fixed table, and free text (text to type, the program name, a control's name)
travels in an environment variable. Whether an action may run at all is Sentinel's decision (connector "computer");
this module only carries it out.

Every step is bound to the window the last look listed (its handle and process id), and re-checked in the same
script right before the input is sent: the window is brought back to the front (the user just clicked "Allow" inside
Wisp, so Wisp is in front), a click must land on that program and, for a listed control, on that very control, and
nothing ever lands on Wisp's own windows (this process and the desktop app that started it).
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import unicodedata

MAX_ITEMS = 60
NAME_CHARS = 80
MAX_TEXT = 2000
MAX_KEYS = 4
APP_NAME = re.compile(r"^[\w .-]{1,60}$")
INTERACTIVE = ("Button", "Edit", "Document", "MenuItem", "ListItem", "Hyperlink", "TabItem", "CheckBox", "ComboBox",
               "RadioButton", "TreeItem")
BUTTONS = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}
# How the approval card shows keys that the typed text turns into key presses (see WispInput.Type).
ENTER_MARK, TAB_MARK = "⏎", "⇥"
# Invisible characters that would make the approval card differ from what is typed: bidi overrides reorder the
# card's text, and control characters (other than newline/tab) arrive as raw keystrokes such as backspace or escape.
BIDI = set("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")

VK = {"enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "space": 0x20, "backspace": 0x08,
      "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D, "home": 0x24, "end": 0x23, "pageup": 0x21,
      "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22, "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
      "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B, "windows": 0x5B,
      "capslock": 0x14, "printscreen": 0x2C, "menu": 0x5D, "apps": 0x5D,
      "plus": 0xBB, "equals": 0xBB, "minus": 0xBD, "comma": 0xBC, "period": 0xBE, "slash": 0xBF, "semicolon": 0xBA,
      "quote": 0xDE, "backquote": 0xC0, "backslash": 0xDC, "bracketleft": 0xDB, "bracketright": 0xDD}
VK.update({f"f{i}": 0x6F + i for i in range(1, 13)})
VK.update({c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz0123456789"})
VK.update({"-": 0xBD, "=": 0xBB, ",": 0xBC, ".": 0xBE, "/": 0xBF, ";": 0xBA, "'": 0xDE, "`": 0xC0, "\\": 0xDC,
           "[": 0xDB, "]": 0xDD})

# The only variables a PowerShell child (and every program open_app starts from it) gets: no API keys, no WISP_*.
CHILD_ENV = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "USERNAME",
             "USERDOMAIN", "COMPUTERNAME", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
             "ALLUSERSPROFILE", "PUBLIC", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
             "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432", "COMSPEC", "OS", "PROCESSOR_ARCHITECTURE",
             "NUMBER_OF_PROCESSORS"}

# Exit codes of the scripts below.
EXIT_PASSWORD, EXIT_OWN, EXIT_GONE, EXIT_CHANGED = 3, 4, 5, 6

# Shared C#: DPI awareness, SendInput and the window checks. Fixed text; values arrive as typed arguments.
INPUT_CS = r"""
using System;
using System.Runtime.InteropServices;
public static class WispInput {
  [StructLayout(LayoutKind.Sequential)] public struct MOUSEINPUT { public int dx; public int dy; public int mouseData; public uint dwFlags; public uint time; public IntPtr dwExtraInfo; }
  [StructLayout(LayoutKind.Sequential)] public struct KEYBDINPUT { public ushort wVk; public ushort wScan; public uint dwFlags; public uint time; public IntPtr dwExtraInfo; }
  [StructLayout(LayoutKind.Explicit)] public struct UNION { [FieldOffset(0)] public MOUSEINPUT mi; [FieldOffset(0)] public KEYBDINPUT ki; }
  [StructLayout(LayoutKind.Sequential)] public struct INPUT { public uint type; public UNION u; }
  [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X; public int Y; }
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int L; public int T; public int R; public int B; }
  [DllImport("user32.dll", SetLastError = true)] static extern uint SendInput(uint n, INPUT[] inputs, int size);
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] static extern bool BringWindowToTop(IntPtr h);
  [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr h, int cmd);
  [DllImport("user32.dll")] static extern bool IsIconic(IntPtr h);
  [DllImport("user32.dll")] static extern bool IsWindow(IntPtr h);
  [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] static extern bool AttachThreadInput(uint a, uint b, bool attach);
  [DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();
  [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(POINT p);
  [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr h, uint flags);
  [DllImport("user32.dll")] static extern IntPtr GetTopWindow(IntPtr h);
  [DllImport("user32.dll")] static extern IntPtr GetWindow(IntPtr h, uint cmd);
  [DllImport("user32.dll")] static extern int GetWindowTextLength(IntPtr h);
  [DllImport("user32.dll")] static extern int GetWindowLong(IntPtr h, int index);
  [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr h, out RECT r);
  [DllImport("dwmapi.dll")] static extern int DwmGetWindowAttribute(IntPtr h, int attr, out int value, int size);
  static void Send(INPUT[] a) {
    if (a.Length == 0) return;
    if (SendInput((uint)a.Length, a, Marshal.SizeOf(typeof(INPUT))) != (uint)a.Length) throw new Exception("SendInput failed");
  }
  static INPUT Mouse(uint flags, int data) { INPUT i = new INPUT(); i.type = 0; i.u.mi.dwFlags = flags; i.u.mi.mouseData = data; return i; }
  static INPUT Key(ushort vk, ushort scan, uint flags) { INPUT i = new INPUT(); i.type = 1; i.u.ki.wVk = vk; i.u.ki.wScan = scan; i.u.ki.dwFlags = flags; return i; }
  static bool Extended(ushort vk) { return (vk >= 0x21 && vk <= 0x28) || vk == 0x2D || vk == 0x2E || vk == 0x5B || vk == 0x5D; }
  public static uint Pid(IntPtr h) { uint p; GetWindowThreadProcessId(h, out p); return p; }
  static bool Own(IntPtr h, int[] own) { uint p = Pid(h); foreach (int o in own) if (o > 0 && p == (uint)o) return true; return false; }
  static bool Listable(IntPtr h) {
    int cloaked = 0;
    try { DwmGetWindowAttribute(h, 14, out cloaked, 4); } catch { }
    return IsWindowVisible(h) && !IsIconic(h) && GetWindowTextLength(h) > 0 && cloaked == 0
      && (GetWindowLong(h, -20) & 0x80) == 0;  // not a tool window
  }
  // The window to operate: the foreground one or, when that is Wisp's own (the user just clicked Allow there),
  // the next normal window down the z-order, i.e. the one the user was using before.
  public static long Target(int[] own) {
    IntPtr f = GetForegroundWindow();
    if (f != IntPtr.Zero && !Own(f, own)) return f.ToInt64();
    for (IntPtr h = GetTopWindow(IntPtr.Zero); h != IntPtr.Zero; h = GetWindow(h, 2))
      if (Listable(h) && !Own(h, own)) return h.ToInt64();
    return 0;
  }
  // Bring the approved window (same handle, same process) back to the front. 0 ok, 4 Wisp's own, 5 gone/not in front.
  public static int Activate(long hwnd, int pid, int[] own) {
    IntPtr h = new IntPtr(hwnd);
    if (hwnd == 0 || !IsWindow(h) || Pid(h) != (uint)pid) return 5;
    if (Own(h, own)) return 4;
    if (GetForegroundWindow() == h) return 0;
    if (IsIconic(h)) ShowWindow(h, 9);
    for (int attempt = 0; attempt < 2 && GetForegroundWindow() != h; attempt++) {
      if (attempt == 1) Keys(new ushort[] { 0x12 });  // an Alt tap lifts the foreground lock for this process
      uint me = GetCurrentThreadId(), fp;
      uint fg = GetWindowThreadProcessId(GetForegroundWindow(), out fp);
      bool attached = fg != 0 && fg != me && AttachThreadInput(me, fg, true);
      try { BringWindowToTop(h); SetForegroundWindow(h); }
      finally { if (attached) AttachThreadInput(me, fg, false); }
      for (int n = 0; n < 20 && GetForegroundWindow() != h; n++) System.Threading.Thread.Sleep(25);
    }
    return GetForegroundWindow() == h ? 0 : 5;
  }
  // What a click at x,y would hit: 0 the approved program, 4 Wisp's own window, 5 another program.
  public static int Point(int x, int y, int pid, int[] own) {
    POINT p; p.X = x; p.Y = y;
    IntPtr w = WindowFromPoint(p);
    if (w == IntPtr.Zero) return 5;
    IntPtr root = GetAncestor(w, 2);
    if (root == IntPtr.Zero) root = w;
    if (Own(w, own) || Own(root, own)) return 4;
    return Pid(root) == (uint)pid ? 0 : 5;
  }
  public static int[] Center(long hwnd) {
    RECT r;
    if (!GetWindowRect(new IntPtr(hwnd), out r)) return new int[] { 0, 0 };
    return new int[] { (r.L + r.R) / 2, (r.T + r.B) / 2 };
  }
  public static void Click(int x, int y, uint down, uint up, int times) {
    if (!SetCursorPos(x, y)) throw new Exception("SetCursorPos failed");
    for (int n = 0; n < times; n++) Send(new INPUT[] { Mouse(down, 0), Mouse(up, 0) });
  }
  public static void Scroll(int x, int y, int clicks) {
    if (!SetCursorPos(x, y)) throw new Exception("SetCursorPos failed");
    Send(new INPUT[] { Mouse(0x0800, clicks * 120) });
  }
  public static void Keys(ushort[] vks) {
    INPUT[] a = new INPUT[vks.Length * 2];
    for (int n = 0; n < vks.Length; n++) {
      uint ext = Extended(vks[n]) ? 1u : 0u;
      a[n] = Key(vks[n], 0, ext);
      a[a.Length - 1 - n] = Key(vks[n], 0, ext | 2u);
    }
    Send(a);
  }
  public static void Type(string s) {
    foreach (char c in s) {
      if (c == '\r') continue;
      if (c == '\n') { Keys(new ushort[] { 0x0D }); continue; }
      if (c == '\t') { Keys(new ushort[] { 0x09 }); continue; }
      Send(new INPUT[] { Key(0, (ushort)c, 4u), Key(0, (ushort)c, 4u | 2u) });
    }
  }
}
"""

PRELUDE = ("$ErrorActionPreference = 'Stop'\n"
           "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
           "Add-Type -TypeDefinition @'\n" + INPUT_CS + "\n'@\n"
           "[void][WispInput]::SetProcessDPIAware()\n")

# __OWN__ is replaced with Wisp's own process ids (integers only).
ELEMENTS_PS = PRELUDE + r"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$A = [System.Windows.Automation.AutomationElement]
$CT = [System.Windows.Automation.ControlType]
$hw = [WispInput]::Target([int[]]@(__OWN__))
if ($hw -eq 0) { [Console]::Out.Write('{"window": "", "hwnd": 0, "pid": 0, "items": []}'); exit 0 }
$h = [IntPtr]$hw
$root = $A::FromHandle($h)
$process = (Get-Process -Id ([WispInput]::Pid($h))).ProcessName
$url = ''
$types = @($CT::Button, $CT::Edit, $CT::Document, $CT::MenuItem, $CT::ListItem, $CT::Hyperlink, $CT::TabItem,
           $CT::CheckBox, $CT::ComboBox, $CT::RadioButton, $CT::TreeItem)
$conds = [System.Windows.Automation.Condition[]]@($types | ForEach-Object {
  New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, $_) })
$cond = New-Object System.Windows.Automation.OrCondition(,$conds)
$found = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
$items = New-Object System.Collections.ArrayList
foreach ($e in $found) {
  if ($items.Count -ge 200) { break }
  try {
    $c = $e.Current
    if ($c.IsOffscreen) { continue }
    $r = $c.BoundingRectangle
    if ($r.IsEmpty -or $r.Width -le 0 -or $r.Height -le 0) { continue }
    $value = ''
    try { $value = [string]$e.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value } catch { }
    if (-not $value) {
      try { $value = [string]$e.GetCurrentPattern([System.Windows.Automation.LegacyIAccessiblePattern]::Pattern).Current.Value } catch { }
    }
    if ($c.ControlType -eq $CT::Edit -and $c.Name -match '地址|Address|Search or enter web address') { $url = $value }
    [void]$items.Add(@{ type = $c.ControlType.ProgrammaticName; name = [string]$c.Name;
      x = [int]($r.X + $r.Width / 2); y = [int]($r.Y + $r.Height / 2);
      password = [bool]$c.IsPassword; enabled = [bool]$c.IsEnabled; value = $value })
  } catch { }
}
$out = @{ window = [string]$root.Current.Name; hwnd = [long]$hw; pid = [long][WispInput]::Pid($h); items = @($items); process = $process; url = $url }
[Console]::Out.Write(($out | ConvertTo-Json -Compress -Depth 4))
"""

# Re-checks the control under x,y right before a click: walking up from the element at that point (a button's
# inner text is its own element) must reach one with the approved type and name. Both arrive in the environment.
VERIFY_PS = r"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$want = [string]$env:WISP_CU_NAME
$wantType = 'ControlType.' + [string]$env:WISP_CU_TYPE
try { $e = [System.Windows.Automation.AutomationElement]::FromPoint((New-Object System.Windows.Point(X, Y))) } catch { $e = $null }
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$ok = $false
for ($i = 0; $e -ne $null -and $i -lt 6 -and -not $ok; $i++) {
  $c = $e.Current
  $n = ([regex]::Replace([string]$c.Name, '\s+', ' ')).Trim()
  if ($n.Length -gt NAMECHARS) { $n = $n.Substring(0, NAMECHARS) }
  if ($c.ControlType.ProgrammaticName -eq $wantType -and $n -eq $want) { $ok = $true }
  if ($ok -and $env:WISP_CU_VALUE) {
    $v = ''
    try { $v = [string]$e.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value } catch { }
    if (-not $v) {
      try { $v = [string]$e.GetCurrentPattern([System.Windows.Automation.LegacyIAccessiblePattern]::Pattern).Current.Value } catch { }
    }
    if ($v -ne $env:WISP_CU_VALUE) { exit 6 }
  }
  $e = $walker.GetParent($e)
}
if (-not $ok) { exit 6 }
"""

# Refuses (exit 3) when the focused control is a password box: passwords are typed by the user, never by Wisp.
PASSWORD_PS = r"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
try { $f = [System.Windows.Automation.AutomationElement]::FocusedElement } catch { $f = $null }
if ($f -ne $null -and $f.Current.IsPassword) { exit 3 }
"""

OPEN_PS = "$ErrorActionPreference = 'Stop'\nStart-Process -FilePath ([string]$env:WISP_CU_APP)\n"


class PasswordFieldError(RuntimeError):
    """The focused control is a password field."""


class OwnWindowError(RuntimeError):
    """The step would land on one of Wisp's own windows."""


class ScreenChangedError(RuntimeError):
    """The approved window or control isn't there any more (closed, covered, replaced or not in front)."""


# -- pure helpers (unit-tested) ----------------------------------------------------------------------
def own_pids() -> list[int]:
    """Wisp's own processes: this server and the desktop app that started it (WISP_DESKTOP_PID)."""
    pids = [os.getpid()]
    try:
        desktop = int(os.environ.get("WISP_DESKTOP_PID") or 0)
    except ValueError:
        desktop = 0
    if desktop > 0 and desktop not in pids:
        pids.append(desktop)
    return pids


def child_env(extra: dict | None = None) -> dict:
    """A minimal environment for the PowerShell child (and anything it starts): never API keys or WISP_* settings."""
    env = {k: v for k, v in os.environ.items() if k.upper() in CHILD_ENV}
    env.update({k: v for k, v in (extra or {}).items() if k.startswith("WISP_CU_")})
    return env


def parse_elements(raw: str) -> dict:
    """The PowerShell JSON -> {"window", "hwnd", "pid", "items": [{"id", "type", "name", "x", "y", "password",
    "enabled"}]}."""
    try:
        data = json.loads((raw or "").strip().lstrip("\ufeff") or "{}")
    except json.JSONDecodeError:
        raise RuntimeError("couldn't read the window's controls")
    if not isinstance(data, dict):
        raise RuntimeError("couldn't read the window's controls")
    rows = data.get("items") or []
    if isinstance(rows, dict):  # PowerShell turns a one-element array into an object
        rows = [rows]
    items = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        kind = str(r.get("type") or "").removeprefix("ControlType.")
        if kind not in INTERACTIVE:
            continue
        try:
            x, y = int(r.get("x")), int(r.get("y"))
        except (TypeError, ValueError):
            continue
        name = re.sub(r"\s+", " ", str(r.get("name") or "")).strip()[:NAME_CHARS]
        items.append({"id": len(items) + 1, "type": kind, "name": name, "x": x, "y": y,
                      "password": bool(r.get("password")), "enabled": r.get("enabled") is not False})
        if r.get('value'):
            items[-1]['value'] = str(r['value'])[:4000]
        if len(items) >= MAX_ITEMS:
            break
    window = re.sub(r"\s+", " ", str(data.get("window") or "")).strip()[:NAME_CHARS * 2]
    try:
        hwnd, pid = int(data.get("hwnd") or 0), int(data.get("pid") or 0)
    except (TypeError, ValueError):
        hwnd, pid = 0, 0
    result = {"window": window, "hwnd": hwnd, "pid": pid, "items": items}
    for key in ('process', 'url'):
        if key in data:
            result[key] = str(data[key])
    return result


def key_codes(keys: str) -> list[int]:
    """'ctrl+shift+n' -> virtual-key codes. Unknown names raise ValueError."""
    parts = [p.strip().lower() for p in str(keys or "").split("+")]
    if str(keys).strip() == "+":
        parts = ["plus"]
    if not parts or any(not p for p in parts):
        raise ValueError("keys must look like enter, ctrl+s or alt+tab")
    if len(parts) > MAX_KEYS:
        raise ValueError(f"at most {MAX_KEYS} keys at once")
    unknown = [p for p in parts if p not in VK]
    if unknown:
        raise ValueError(f"unknown key name {unknown[0]!r}")
    return [VK[p] for p in parts]


def check_app(name: str) -> str:
    """A plain program name such as notepad or calc: no paths, no arguments, nothing a shell would interpret."""
    name = str(name or "").strip()
    if not APP_NAME.match(name) or not name[0].isalnum() or ".." in name or re.search(r"\s-", name):
        raise ValueError("app must be a plain program name like notepad (no paths or arguments)")
    return name


def check_text(text: str) -> str:
    """Text the approval card can show exactly: newline and tab are shown as ⏎ and ⇥, so those two marks, other
    control characters and bidi overrides are refused."""
    if not isinstance(text, str) or not text:
        raise ValueError("text must not be empty")
    if len(text) > MAX_TEXT:
        raise ValueError(f"text is limited to {MAX_TEXT} characters")
    if ENTER_MARK in text or TAB_MARK in text:
        raise ValueError(f"text can't contain {ENTER_MARK} or {TAB_MARK}; use a real newline or tab")
    for c in text:
        if c in BIDI or (unicodedata.category(c) == "Cc" and c not in "\n\t\r"):
            raise ValueError(f"text can't contain invisible control character U+{ord(c):04X}")
    return text


def shown_text(text: str) -> str:
    """The text exactly as typed, with the keys it presses made visible (\\r is skipped by Type)."""
    return text.replace("\r", "").replace("\n", ENTER_MARK).replace("\t", TAB_MARK)


def _own(own) -> str:
    return ",".join(str(int(p)) for p in (own if own is not None else own_pids()))


def _window(hwnd, pid) -> tuple[int, int]:
    hwnd, pid = int(hwnd), int(pid)
    if hwnd <= 0 or pid <= 0:
        raise ValueError("no window to act on: call computer_look first")
    return hwnd, pid


def _guard(code: str) -> str:
    """Run a WispInput check and leave with its exit code unless it returned 0."""
    return f"$rc = {code}\nif ($rc -ne 0) {{ exit $rc }}\n"


def click_script(x, y, button: str = "left", double: bool = False, *, hwnd=0, pid=0, verify: bool = False,
                 own=None) -> str:
    if button not in BUTTONS:
        raise ValueError("button must be left, right or middle")
    x, y = int(x), int(y)
    if not (-100000 < x < 100000 and -100000 < y < 100000):
        raise ValueError("coordinates out of range")
    hwnd, pid = _window(hwnd, pid)
    down, up = BUTTONS[button]
    o = _own(own)
    return (PRELUDE + _guard(f"[WispInput]::Activate({hwnd}, {pid}, [int[]]@({o}))")
            + _guard(f"[WispInput]::Point({x}, {y}, {pid}, [int[]]@({o}))")
            + (VERIFY_PS.replace("NAMECHARS", str(NAME_CHARS)).replace("X, Y", f"{x}, {y}") if verify else "")
            + f"[WispInput]::Click({x}, {y}, {down}, {up}, {2 if double else 1})\n")


def keys_script(keys: str, *, hwnd=0, pid=0, own=None) -> str:
    codes = ",".join(str(int(c)) for c in key_codes(keys))
    hwnd, pid = _window(hwnd, pid)
    return (PRELUDE + _guard(f"[WispInput]::Activate({hwnd}, {pid}, [int[]]@({_own(own)}))")
            + f"[WispInput]::Keys([uint16[]]@({codes}))\n")


def scroll_script(amount, *, hwnd=0, pid=0, x=None, y=None, own=None) -> str:
    n = int(amount)
    if not (-20 <= n <= 20) or n == 0:
        raise ValueError("amount must be -20..20 and not 0 (positive scrolls up)")
    hwnd, pid = _window(hwnd, pid)
    o = _own(own)
    # The wheel goes to the window under the cursor, which sits on Wisp's Allow button: move it onto the target.
    at = f"$pt = @({int(x)}, {int(y)})\n" if x is not None and y is not None else f"$pt = [WispInput]::Center({hwnd})\n"
    return (PRELUDE + _guard(f"[WispInput]::Activate({hwnd}, {pid}, [int[]]@({o}))") + at
            + _guard(f"[WispInput]::Point($pt[0], $pt[1], {pid}, [int[]]@({o}))")
            + f"[WispInput]::Scroll($pt[0], $pt[1], {n})\n")


def type_job(text: str, *, hwnd=0, pid=0, own=None) -> tuple[str, dict]:
    text = check_text(text)
    hwnd, pid = _window(hwnd, pid)
    script = (PRELUDE + _guard(f"[WispInput]::Activate({hwnd}, {pid}, [int[]]@({_own(own)}))") + PASSWORD_PS
              + "[WispInput]::Type([string]$env:WISP_CU_TEXT)\n")
    return script, {"WISP_CU_TEXT": text}


def open_job(name: str) -> tuple[str, dict]:
    return OPEN_PS, {"WISP_CU_APP": check_app(name)}


# -- running -------------------------------------------------------------------------------------------
def _run(script: str, env: dict | None = None, timeout: int = 30) -> str:
    if os.name != "nt":
        raise RuntimeError("computer control is only available on Windows")
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-EncodedCommand", encoded], capture_output=True, timeout=timeout,
                           env=child_env(env), cwd=system32 if os.path.isdir(system32) else None)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"couldn't control the computer ({type(e).__name__})")
    if r.returncode == EXIT_PASSWORD:
        raise PasswordFieldError("the focused field is a password field")
    if r.returncode == EXIT_OWN:
        raise OwnWindowError("that is one of Wisp's own windows (the pet may be covering the spot)")
    if r.returncode == EXIT_GONE:
        raise ScreenChangedError("the window from the last look is gone, belongs to another program at that spot, "
                                 "or couldn't be brought to the front")
    if r.returncode == EXIT_CHANGED:
        raise ScreenChangedError("the control at that spot is no longer the one you chose")
    if r.returncode != 0:
        raise RuntimeError("couldn't control the computer (no desktop session, or the action failed)")
    return r.stdout.decode("utf-8", errors="replace")


def elements(hwnd=0, pid=0) -> dict:
    """Interactive controls of the window to operate (never Wisp's own), numbered from 1 (at most 60)."""
    script = ELEMENTS_PS.replace("__OWN__", _own(None))
    if hwnd:
        hwnd, pid = _window(hwnd, pid)
        script = script.replace('$hw = [WispInput]::Target([int[]]@(' + _own(None) + '))',
                                f'$hw = {hwnd}\nif ([WispInput]::Pid([IntPtr]$hw) -ne {pid}) {{ exit 5 }}')
    return parse_elements(_run(script))


def browser_window() -> dict:
    """Only window metadata before consent; no screen capture or control/page enumeration."""
    script = PRELUDE + r'''
$hw = [WispInput]::Target([int[]]@(__OWN__))
if ($hw -eq 0) { exit 5 }
$p = Get-Process -Id ([WispInput]::Pid([IntPtr]$hw))
@{hwnd=$hw; pid=$p.Id; process=$p.ProcessName} | ConvertTo-Json -Compress
'''
    return json.loads(_run(script.replace('__OWN__', _own(None))))


def search_input(text, element, *, hwnd, pid):
    """Re-focus and verify the named search field in the same script as typing/Enter; no stale focus."""
    script = click_script(element['x'], element['y'], hwnd=hwnd, pid=pid, verify=True)
    script += PASSWORD_PS + r'''
$f = [System.Windows.Automation.AutomationElement]::FocusedElement
if ($f.Current.ControlType.ProgrammaticName -ne ('ControlType.' + $env:WISP_CU_TYPE) -or
    $f.Current.Name -ne $env:WISP_CU_NAME) { exit 6 }
'''
    env = {'WISP_CU_NAME': element['name'], 'WISP_CU_TYPE': element['type']}
    if text is None:
        script += '[WispInput]::Keys([uint16[]]@(13))\n'
    else:
        env['WISP_CU_TEXT'] = check_text(text)
        script += '[WispInput]::Type([string]$env:WISP_CU_TEXT)\n'
    _run(script, env)


def capture_window(hwnd, pid) -> bytes:
    """Print only the approved window, even when another app covers it. Never capture the desktop."""
    import tempfile
    hwnd, pid = _window(hwnd, pid)
    fd, path = tempfile.mkstemp(suffix='.png')
    os.close(fd)
    try:
        script = PRELUDE + f'if ([WispInput]::Pid([IntPtr]{hwnd}) -ne {pid}) {{ exit 5 }}\n' + r'''
Add-Type -AssemblyName System.Drawing
Add-Type -Namespace WispCapture -Name Native -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h, IntPtr dc, uint flags);
[StructLayout(LayoutKind.Sequential)] public struct RECT { public int L,T,R,B; }
[DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
'@
$r = New-Object WispCapture.Native+RECT
if (-not [WispCapture.Native]::GetWindowRect([IntPtr]HWND, [ref]$r)) { exit 5 }
$bmp = New-Object System.Drawing.Bitmap ($r.R-$r.L), ($r.B-$r.T)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$dc = $g.GetHdc()
try { $ok = [WispCapture.Native]::PrintWindow([IntPtr]HWND, $dc, 2) } finally { $g.ReleaseHdc($dc) }
try { if (-not $ok) { exit 5 }; $bmp.Save([string]$env:WISP_CU_PATH, [System.Drawing.Imaging.ImageFormat]::Png) }
finally { $g.Dispose(); $bmp.Dispose() }
'''
        _run(script.replace('HWND', str(hwnd)), {'WISP_CU_PATH': path})
        with open(path, 'rb') as f:
            raw = f.read()
        if not raw.startswith(b'\x89PNG'):
            raise RuntimeError('无法截取已授权浏览器窗口')
        return raw
    finally:
        os.remove(path)


def click(x, y, button: str = "left", double: bool = False, *, hwnd=0, pid=0, name=None, kind=None, value=None) -> None:
    """Click at x,y inside the approved window; with name/kind, only if that control is still under x,y."""
    verify = kind is not None
    env = {"WISP_CU_NAME": str(name or ""), "WISP_CU_TYPE": str(kind)} if verify else None
    if verify and value:
        env['WISP_CU_VALUE'] = value
    if verify and kind not in INTERACTIVE:
        raise ValueError("unknown control type")
    _run(click_script(x, y, button, double, hwnd=hwnd, pid=pid, verify=verify), env)


def type_text(text: str, *, hwnd=0, pid=0) -> None:
    script, env = type_job(text, hwnd=hwnd, pid=pid)
    _run(script, env)


def press(keys: str, *, hwnd=0, pid=0) -> None:
    _run(keys_script(keys, hwnd=hwnd, pid=pid))


def scroll(amount, *, hwnd=0, pid=0, x=None, y=None) -> None:
    _run(scroll_script(amount, hwnd=hwnd, pid=pid, x=x, y=y))


def open_app(name: str) -> None:
    script, env = open_job(name)
    _run(script, env)


# -- one desktop, one user at a time ------------------------------------------------------------------------------
# Mouse, keyboard and focus are shared: two runs clicking and typing at once would scramble each other. A run takes
# the desktop with its first look or step and keeps it until it ends (release) or has been idle for LEASE_IDLE
# seconds; any other run waits up to LEASE_WAIT seconds and then gets a "desktop busy" error to report.
LEASE_IDLE = 60
LEASE_WAIT = 30
_lease = {"owner": None, "label": "", "last": 0.0}


async def acquire_desktop(owner: str, label: str = "", wait: float | None = None) -> bool:
    import asyncio
    import time
    deadline = time.monotonic() + (LEASE_WAIT if wait is None else wait)
    while True:
        now = time.monotonic()
        if _lease["owner"] in (None, owner) or now - _lease["last"] > LEASE_IDLE:
            if _lease["owner"] != owner or label:
                _lease["label"] = label
            _lease.update(owner=owner, last=now)
            return True
        if now >= deadline:
            return False
        await asyncio.sleep(0.25)


def desktop_holder() -> str:
    return _lease["label"] or "another task"


def release_desktop(owner: str) -> None:
    if _lease["owner"] == owner:
        _lease.update(owner=None, label="", last=0.0)
