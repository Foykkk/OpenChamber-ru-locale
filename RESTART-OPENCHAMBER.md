# Automatic OpenChamber restart

The normal `scripts\ru-fix.ps1 -Mode auto` calls this helper automatically.
For a manual restart with project repair, run:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\restart-openchamber.ps1 -RepairDesktopProjectStore
```

The helper asks OpenChamber to close, waits up to 10 seconds, force-closes
only remaining `OpenChamber*` processes, starts the installed
`OpenChamber.exe`, and prints `OPENCHAMBER_RESTART_OK` after a new process is
visible. With `-RepairDesktopProjectStore`, it first backs up Chromium's
desktop project store and rebuilds it from local `settings.json`.

It does not delete `settings.json`, `preferences.json`, session data,
`opencode.db`, `app.asar`, or repository files. The repair switch writes only
the desktop project store after creating a backup.

Then run:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\ru-fix.ps1 -Mode auto
```

Use `-NoForce` when unsaved work must be preserved; the script will stop
instead of force-closing a remaining process.
