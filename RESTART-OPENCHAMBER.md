# Automatic OpenChamber restart

The normal `scripts\ru-fix.ps1 -Mode auto` calls this helper automatically.
For a manual restart with project repair, run:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\restart-openchamber.ps1 -RepairDesktopProjectStore
```

The helper closes the desktop and sends the local server its normal shutdown
command. It waits for the old application processes, then starts OpenChamber
without a fixed delay. Chromium crash reporters may exit separately.
With `-RepairDesktopProjectStore` the helper first backs up and repairs the
desktop project store from local `settings.json` before launching.
`OPENCHAMBER_RESTART_OK` confirms a new window and, when there was a local
server, a new ready server.

It does not delete `settings.json`, `preferences.json`, session data,
`opencode.db`, `app.asar`, or repository files. The repair switch writes only
the desktop project store after creating a backup.

Then run:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\ru-fix.ps1 -Mode auto
```

The helper never force-closes processes. In `-Mode auto` it runs outside
the application process tree and writes the outcome to
`state/automatic-restart.log`; `RESTART_STARTED` only confirms that the
worker was launched.
