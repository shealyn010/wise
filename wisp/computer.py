"""Computer control on Windows: read the foreground window's controls (UI Automation) and send mouse/keyboard input.

No packages: every call runs a short PowerShell script that loads a few user32 functions with Add-Type (C# P/Invoke),
like vision.CAPTURE_PS. The process is made DPI-aware first, so element coordinates and clicks are both physical
screen pixels. Nothing the model chooses is ever spliced into a script: integers go through int(), key names are
mapped to virtual-key codes from a fixed table, and free text (text to type, the program name) travels in an
environment variable. Whether an action may run at all is Sentinel's decision (connector "computer"); this module only
carries it out.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess

MAX_ITEMS = 60
NAME_CHARS = 80
MAX_TEXT = 2000
MAX_KEYS = 4
APP_NAME = re.compile(r"^[\w .-]{1,60}$")
INTERACTIVE = ("Button", "Edit", "Document", "MenuItem", "ListItem", "Hyperlink", "TabItem", "CheckBox", "ComboBox",
               "RadioButton", "TreeItem")
BUTTONS = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}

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

# Shared C#: DPI awareness and SendInput. Fixed text; values arrive as typed arguments from the script below.
INPUT_CS = r"""
using System;
using System.Runtime.InteropServices;
public static class WispInput {
  [StructLayout(LayoutKind.Sequential)] public struct MOUSEINPUT { public int dx; public int dy; public int mouseData; public uint dwFlags; public uint time; public IntPtr dwExtraInfo; }
  [StructLayout(LayoutKind.Sequential)] public struct KEYBDINPUT { public ushort wVk; public ushort wScan; public uint dwFlags; public uint time; public IntPtr dwExtraInfo; }
  [StructLayout(LayoutKind.Explicit)] public struct UNION { [FieldOffset(0)] public MOUSEINPUT mi; [FieldOffset(0)] public KEYBDINPUT ki; }
  [StructLayout(LayoutKind.Sequential)] public struct INPUT { public uint type; public UNION u; }
  [DllImport("user32.dll", SetLastError = true)] static extern uint SendInput(uint n, INPUT[] inputs, int size);
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
  static void Send(INPUT[] a) {
    if (a.Length == 0) return;
    if (SendInput((uint)a.Length, a, Marshal.SizeOf(typeof(INPUT))) != (uint)a.Length) throw new Exception("SendInput failed");
  }
  static INPUT Mouse(uint flags, int data) { INPUT i = new INPUT(); i.type = 0; i.u.mi.dwFlags = flags; i.u.mi.mouseData = data; return i; }
  static INPUT Key(ushort vk, ushort scan, uint flags) { INPUT i = new INPUT(); i.type = 1; i.u.ki.wVk = vk; i.u.ki.wScan = scan; i.u.ki.dwFlags = flags; return i; }
  static bool Extended(ushort vk) { return (vk >= 0x21 && vk <= 0x28) || vk == 0x2D || vk == 0x2E || vk == 0x5B || vk == 0x5D; }
  public static void Click(int x, int y, uint down, uint up, int times) {
    if (!SetCursorPos(x, y)) throw new Exception("SetCursorPos failed");
    for (int n = 0; n < times; n++) Send(new INPUT[] { Mouse(down, 0), Mouse(up, 0) });
  }
  public static void Scroll(int clicks) { Send(new INPUT[] { Mouse(0x0800, clicks * 120) }); }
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

ELEMENTS_PS = PRELUDE + r"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type -Namespace WispW -Name U -MemberDefinition '[DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();'
$A = [System.Windows.Automation.AutomationElement]
$CT = [System.Windows.Automation.ControlType]
$h = [WispW.U]::GetForegroundWindow()
if ($h -eq [IntPtr]::Zero) { throw 'no foreground window' }
$root = $A::FromHandle($h)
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
    [void]$items.Add(@{ type = $c.ControlType.ProgrammaticName; name = [string]$c.Name;
      x = [int]($r.X + $r.Width / 2); y = [int]($r.Y + $r.Height / 2);
      password = [bool]$c.IsPassword; enabled = [bool]$c.IsEnabled })
  } catch { }
}
$out = @{ window = [string]$root.Current.Name; items = @($items) }
[Console]::Out.Write(($out | ConvertTo-Json -Compress -Depth 4))
"""

# Refuses (exit 3) when the focused control is a password box: passwords are typed by the user, never by Wisp.
TYPE_PS = PRELUDE + r"""
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
try { $f = [System.Windows.Automation.AutomationElement]::FocusedElement } catch { $f = $null }
if ($f -ne $null -and $f.Current.IsPassword) { exit 3 }
[WispInput]::Type([string]$env:WISP_CU_TEXT)
"""

OPEN_PS = "$ErrorActionPreference = 'Stop'\nStart-Process -FilePath ([string]$env:WISP_CU_APP)\n"


class PasswordFieldError(RuntimeError):
    """The focused control is a password field."""


# -- pure helpers (unit-tested) ----------------------------------------------------------------------
def parse_elements(raw: str) -> dict:
    """The PowerShell JSON -> {"window": str, "items": [{"id", "type", "name", "x", "y", "password", "enabled"}]}."""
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
        if len(items) >= MAX_ITEMS:
            break
    window = re.sub(r"\s+", " ", str(data.get("window") or "")).strip()[:NAME_CHARS * 2]
    return {"window": window, "items": items}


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
    if not isinstance(text, str) or not text:
        raise ValueError("text must not be empty")
    if len(text) > MAX_TEXT:
        raise ValueError(f"text is limited to {MAX_TEXT} characters")
    return text


def click_script(x, y, button: str = "left", double: bool = False) -> str:
    if button not in BUTTONS:
        raise ValueError("button must be left, right or middle")
    x, y = int(x), int(y)
    if not (-100000 < x < 100000 and -100000 < y < 100000):
        raise ValueError("coordinates out of range")
    down, up = BUTTONS[button]
    return PRELUDE + f"[WispInput]::Click({x}, {y}, {down}, {up}, {2 if double else 1})\n"


def keys_script(keys: str) -> str:
    codes = ",".join(str(int(c)) for c in key_codes(keys))
    return PRELUDE + f"[WispInput]::Keys([uint16[]]@({codes}))\n"


def scroll_script(amount) -> str:
    n = int(amount)
    if not (-20 <= n <= 20) or n == 0:
        raise ValueError("amount must be -20..20 and not 0 (positive scrolls up)")
    return PRELUDE + f"[WispInput]::Scroll({n})\n"


def type_job(text: str) -> tuple[str, dict]:
    return TYPE_PS, {"WISP_CU_TEXT": check_text(text)}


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
                           env={**os.environ, **(env or {})}, cwd=system32 if os.path.isdir(system32) else None)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"couldn't control the computer ({type(e).__name__})")
    if r.returncode == 3:
        raise PasswordFieldError("the focused field is a password field")
    if r.returncode != 0:
        raise RuntimeError("couldn't control the computer (no desktop session, or the action failed)")
    return r.stdout.decode("utf-8", errors="replace")


def elements() -> dict:
    """Interactive controls of the foreground window, numbered from 1 (at most 60)."""
    return parse_elements(_run(ELEMENTS_PS))


def click(x, y, button: str = "left", double: bool = False) -> None:
    _run(click_script(x, y, button, double))


def type_text(text: str) -> None:
    script, env = type_job(text)
    _run(script, env)


def press(keys: str) -> None:
    _run(keys_script(keys))


def scroll(amount) -> None:
    _run(scroll_script(amount))


def open_app(name: str) -> None:
    script, env = open_job(name)
    _run(script, env)
