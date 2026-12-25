'use strict'

// =============================================================================
// repair-openchamber-project-store.cjs - rebuild the desktop project list
//   inside the leveldb store from settings.json (source of truth)
//
// RESPONSIBILITY: open the leveldb store (ClassicLevel), find the project-list
//   key, and rewrite it so it matches settings.json projects exactly. Prints
//   markers for restart-openchamber.ps1 to parse. MUST NOT create/fix chat data,
//   MUST NOT delete the store, MUST NOT touch settings.json (read-only).
// CALLED BY:      restart-openchamber.ps1 Repair-DesktopProjectStore (only
//   after the app family is stopped and a backup was taken); preflight in
//   ru-fix.ps1 only checks node/npm, this file is not run there.
// ENTRY POINTS:   node repair-openchamber-project-store.cjs <leveldbPath>
//   <settings.jsonPath>; requires classic-level@3 on NODE_PATH (installed by
//   Prepare-RepairTools before the app is closed).
// KEY OUTPUT:     DESKART... no - exact markers: DESKTOP_PROJECT_STORE_REPAIRED
//   or DESKTOP_PROJECT_STORE_OK, DESKTOP_PROJECT_COUNT=<n>,
//   DESKTOP_PROJECT_LOCAL_ONLY=<true|false>; exit 1 with a message on stderr
//   when the key is missing or settings.projects is empty.
// STATE:          reads the leveldb dir + settings.json; writes only the
//   projects key in the store when it differs (no rewrite when already equal).
// INVARIANTS:     the store value format is "\x01" + JSON (see decodeProjects);
//   the preferred key is matched exactly, with a scan fallback for renamed keys;
//   path encoding must stay byte-compatible with the app's projectId().
// MAINTENANCE:    see locale/notes/script-annotations.md - `node --check`
//   after edits; keep marker strings identical, restart-openchamber.ps1 parses
//   them with -match 'DESKTOP_PROJECT_STORE_(OK|REPAIRED)'.
// =============================================================================

const fs = require('fs')
const path = require('path')
const { ClassicLevel } = require('classic-level')

const [databasePath, settingsPath] = process.argv.slice(2)
if (!databasePath || !settingsPath) {
  throw new Error('database and settings paths are required')
}

function projectId(projectPath) {
  return `path_${Buffer.from(projectPath, 'utf8')
    .toString('base64')
    .replace(/=+$/u, '')
    .replace(/\//gu, '_')
    .replace(/\+/gu, '-')}`
}

function normalizePath(value) {
  return String(value || '').replace(/\\/gu, '/').replace(/\/+$/u, '')
}

function currentUserRoot() {
  return normalizePath(process.env.USERPROFILE || process.env.HOME || '').toLowerCase()
}

function readProjects() {
  const settings = JSON.parse(fs.readFileSync(settingsPath, 'utf8').replace(/^\uFEFF/u, ''))
  if (!Array.isArray(settings.projects) || settings.projects.length === 0) {
    throw new Error('settings.projects is empty')
  }

  const now = Date.now()
  return settings.projects.map((project, index) => {
    const projectPath = normalizePath(project.path)
    if (!projectPath) {
      throw new Error('settings.projects contains an empty path')
    }

    return {
      id: projectId(projectPath),
      path: projectPath,
      label: String(project.label || path.posix.basename(projectPath) || 'Project'),
      labelSource: String(project.labelSource || 'auto'),
      addedAt: now + index,
      lastOpenedAt: now + index,
    }
  })
}

function decodeProjects(value) {
  if (typeof value !== 'string' || value.length < 2 || value[0] !== '\x01') {
    return null
  }
  try {
    const parsed = JSON.parse(value.slice(1))
    return Array.isArray(parsed) && parsed.every(item => item && typeof item.path === 'string')
      ? parsed
      : null
  } catch {
    return null
  }
}

async function findStoreKey(db) {
  const preferred = '_openchamber-ui://app\0\x01projects:openchamber-ui%3A%2F%2Fapp'
  try {
    await db.get(preferred)
    return preferred
  } catch (error) {
    if (error.code !== 'LEVEL_NOT_FOUND') throw error
  }

  for await (const [key, value] of db.iterator()) {
    const textKey = String(key)
    if (textKey.includes('projects') && textKey.includes('openchamber-ui') && decodeProjects(String(value))) {
      return textKey
    }
  }
  return null
}

async function main() {
  const desired = readProjects()
  const db = new ClassicLevel(databasePath, {
    keyEncoding: 'utf8',
    valueEncoding: 'utf8',
  })
  await db.open()
  try {
    const key = await findStoreKey(db)
    if (!key) throw new Error('desktop project store key not found')
    const current = decodeProjects(await db.get(key))
    const serialized = `\x01${JSON.stringify(desired)}`
    if (JSON.stringify(current) !== JSON.stringify(desired)) {
      await db.put(key, serialized)
    console.log('DESKTOP_PROJECT_STORE_REPAIRED')
    } else {
      console.log('DESKTOP_PROJECT_STORE_OK')
    }
    console.log(`DESKTOP_PROJECT_COUNT=${desired.length}`)
    const userRoot = currentUserRoot()
    console.log(`DESKTOP_PROJECT_LOCAL_ONLY=${Boolean(userRoot) && desired.every(item => {
      const projectPath = item.path.toLowerCase()
      return projectPath === userRoot || projectPath.startsWith(`${userRoot}/`)
    })}`)
  } finally {
    await db.close()
  }
}

main().catch(error => {
  console.error(error.message)
  process.exitCode = 1
})
