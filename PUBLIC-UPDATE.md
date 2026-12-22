# Updating the public repository safely

Use this workflow when the public Russian-locale repository needs new scripts,
translations, or documentation.

## What is allowed

The publisher stages only these paths:

- `README.md`
- `AI-PROMPT.md`
- `LICENSE`
- `.gitignore`
- `data/`
- `scripts/`

It rejects `state/`, `backups/`, `exchange/`, `notes/`, private absolute paths,
SSH key names, host addresses, and common API-token formats.

## Preview first

Run from the repository root:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\publish-public.ps1 -DryRun
```

Review the listed files. Do not copy files from the internal `Projects`
repository wholesale: it contains two-PC paths, exchange data, runtime state,
and private operational notes.

## Commit and publish

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\publish-public.ps1 `
  -Message "fix: update Russian locale" -Push
```

Without `-Push`, the script creates only a local commit. `-Push` is the explicit
switch that sends `main` to GitHub.

## Before every release

1. Run `-DryRun`.
2. Check that the file list contains only public files.
3. Run `scripts\ru-fix.ps1 -Mode verify`.
4. Run the publisher with a clear Conventional Commit message.
5. Confirm the final `PUBLIC_UPDATE: PUSHED` marker and the GitHub commit.
