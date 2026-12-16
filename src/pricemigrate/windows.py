"""Windows desktop integration. Imported without loading Windows DLLs on other systems."""
import ctypes
import os
from pathlib import Path
import subprocess
import sys


def keep_awake(busy: bool) -> None:
    # Execution state belongs to the calling thread. Jobs sets and clears it on its worker.
    continuous, system_required = 0x80000000, 1
    flags = continuous | (system_required if busy else 0)
    if not ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags)):
        raise OSError("Windows could not change the sleep setting.")


# Pass paths as data, even for profiles containing quotes, spaces or PowerShell metacharacters.
_SHORTCUT = r"""
$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject WScript.Shell
$folder = $env:PM_DEST
if (!$folder) { $folder = $shell.SpecialFolders.Item('Programs') }
if (!$folder) { throw 'Could not locate the Start menu.' }
[void][IO.Directory]::CreateDirectory($folder)
$path = [IO.Path]::Combine($folder, 'Price Migrator.lnk')
$marker = 'Price Migrator (created by pricemigrate install-shortcut)'
$link = $shell.CreateShortcut($path)
if ([IO.File]::Exists($path) -and $link.Description -ne $marker -and $env:PM_FORCE -ne '1') {
    throw 'This shortcut was not made by Price Migrator. Move it away first.'
}
$link.TargetPath = $env:PM_PYTHON
$link.Arguments = '-I -m pricemigrate open'
$link.WorkingDirectory = [IO.Path]::GetDirectoryName($env:PM_PYTHON)
$link.Description = $marker
$link.Save()
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::WriteLine($path)
"""


def install_shortcut(dest: Path | None, force: bool) -> Path:
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        raise OSError("This Python installation is missing pythonw.exe.")
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", _SHORTCUT],
        env=dict(os.environ, PM_DEST=str(dest.absolute()) if dest else "",
                 PM_PYTHON=str(pythonw), PM_FORCE=str(int(force))),
        capture_output=True, encoding="utf-8", errors="replace", check=False,
    )
    if result.returncode:
        raise OSError(result.stderr.strip() or "Could not create the Start menu shortcut.")
    return Path(result.stdout.strip())


def show_error(message: str) -> None:
    ctypes.windll.user32.MessageBoxW(None, message, "Price Migrator", 0x10)
