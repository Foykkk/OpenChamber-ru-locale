'use strict'

const fs = require('fs')
const path = require('path')
const { ClassicLevel } = require('classic-level')

const [databasePath, settingsPath] = process.argv.slice(2)
if (!databasePath || !settingsPath) throw new Error('database and settings paths are required')

function normalizePath(value) {
  return String(value || '').replace(/\\/gu, '/').replace(/\/+$/u, '')
}

function projectId(projectPath) {
  return `path_${Buffer.from(projectPath, 'utf8').toString('base64').replace(/=+$/u, '').replace(/\//gu, '_').replace(/\+/gu, '-')}`
}

function userRoot() {
  return normalizePath(process.env.USERPROFILE || process.env.HOME || '').toLowerCase()
}

function readProjects() {
  const settings = JSON.parse(fs.readFileSync(settingsPath, 'utf8').replace(/^\uFEFF/u, ''))
  if (!Array.isArray(settings.projects) || settings.projects.length === 0) throw new Error('settings.projects is empty')
  const now = Date.now()
  return settings.projects.map((project, index) => {
    const projectPath = normalizePath(project.path)
    if (!projectPath) throw new Error('settings.projects contains an empty path')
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
  if (typeof value !== 'string' || value.length < 2 || value[0] !== '\x01') return null
  try {
    const parsed = JSON.parse(value.slice(1))
    return Array.isArray(parsed) && parsed.every(item => item && typeof item.path === 'string') ? parsed : null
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
    if (textKey.includes('projects') && textKey.includes('openchamber-ui') && decodeProjects(String(value))) return textKey
  }
  return null
}

async function main() {
  const desired = readProjects()
  const root = userRoot()
  if (!root || !desired.every(item => {
    const value = item.path.toLowerCase()
    return value === root || value.startsWith(`${root}/`)
  })) throw new Error('settings.projects contains a path outside the current user profile')

  const db = new ClassicLevel(databasePath, { keyEncoding: 'utf8', valueEncoding: 'utf8' })
  await db.open()
  try {
    const key = await findStoreKey(db)
    if (!key) throw new Error('desktop project store key not found')
    const current = decodeProjects(await db.get(key))
    if (JSON.stringify(current) !== JSON.stringify(desired)) {
      await db.put(key, `\x01${JSON.stringify(desired)}`)
      console.log('DESKTOP_PROJECT_STORE_REPAIRED')
    } else {
      console.log('DESKTOP_PROJECT_STORE_OK')
    }
    console.log(`DESKTOP_PROJECT_COUNT=${desired.length}`)
    console.log('DESKTOP_PROJECT_LOCAL_ONLY=true')
  } finally {
    await db.close()
  }
}

main().catch(error => {
  console.error(error.message)
  process.exitCode = 1
})
