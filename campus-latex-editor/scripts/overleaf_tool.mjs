#!/usr/bin/env node
// Server-side helper for Campus LaTeX Editor skill.
// Runs with Overleaf's PnP loader inside /overleaf/services/web as latexsvc.

import fs from 'node:fs'
import fsp from 'node:fs/promises'
import path from 'node:path'
import os from 'node:os'
import crypto from 'node:crypto'

import { Project } from 'file:///overleaf/services/web/app/src/models/Project.mjs'
import { User } from 'file:///overleaf/services/web/app/src/models/User.mjs'
import ProjectGetter from 'file:///overleaf/services/web/app/src/Features/Project/ProjectGetter.mjs'
import ProjectEntityHandler from 'file:///overleaf/services/web/app/src/Features/Project/ProjectEntityHandler.mjs'
import EditorController from 'file:///overleaf/services/web/app/src/Features/Editor/EditorController.mjs'
import FileTypeManager from 'file:///overleaf/services/web/app/src/Features/Uploads/FileTypeManager.mjs'
import DocumentUpdaterHandler from 'file:///overleaf/services/web/app/src/Features/DocumentUpdater/DocumentUpdaterHandler.mjs'

const MARKER = '__CAMPUS_LATEX_RESULT__'

function emit(obj) {
  process.stdout.write('\n' + MARKER + JSON.stringify(obj) + '\n')
}

function parseArgs(argv) {
  const cmd = argv[0]
  const opts = { _: [] }
  for (let i = 1; i < argv.length; i++) {
    const a = argv[i]
    if (a.startsWith('--')) {
      const k = a.slice(2)
      if (k === 'prune') {
        opts.prune = true
      } else if (i + 1 < argv.length) {
        opts[k] = argv[++i]
      } else {
        opts[k] = true
      }
    } else {
      opts._.push(a)
    }
  }
  return { cmd, opts }
}

function relPath(p) {
  return String(p || '').replace(/\\/g, '/').replace(/^\/+/, '')
}

function sha256Text(s) {
  return crypto.createHash('sha256').update(s, 'utf8').digest('hex')
}

function gitBlobHash(buf) {
  return crypto
    .createHash('sha1')
    .update(Buffer.from(`blob ${buf.length}\0`))
    .update(buf)
    .digest('hex')
}

async function currentProjectState(projectId, flush = true) {
  if (flush) {
    await DocumentUpdaterHandler.promises.flushProjectToMongo(projectId)
  }
  const docsRaw = await ProjectEntityHandler.promises.getAllDocs(projectId)
  const filesRaw = await ProjectEntityHandler.promises.getAllFiles(projectId)
  const state = new Map()
  for (const [p, d] of Object.entries(docsRaw || {})) {
    state.set(relPath(p), {
      type: 'doc',
      hash: sha256Text((d.lines || []).join('\n')),
      lines: d.lines || [],
      id: String(d._id),
    })
  }
  for (const [p, f] of Object.entries(filesRaw || {})) {
    state.set(relPath(p), {
      type: 'file',
      hash: String(f.hash || ''),
      file: f,
      id: String(f._id),
    })
  }
  return state
}

function shouldIgnore(name) {
  return (
    name === '.DS_Store' ||
    name === '__MACOSX' ||
    name === '.git' ||
    name.startsWith('._')
  )
}

async function walkSource(root) {
  const files = []
  const dirs = []
  async function walk(dir, rel) {
    const entries = await fsp.readdir(dir, { withFileTypes: true })
    for (const ent of entries) {
      if (shouldIgnore(ent.name)) continue
      const abs = path.join(dir, ent.name)
      const relPathName = rel ? rel + '/' + ent.name : ent.name
      if (ent.isDirectory()) {
        dirs.push(relPathName)
        await walk(abs, relPathName)
      } else if (ent.isFile()) {
        files.push(relPathName)
      }
    }
  }
  await walk(root, '')
  files.sort()
  dirs.sort()
  return { files, dirs }
}

async function cmdList() {
  const users = await User.find({}, 'email').exec()
  const emailById = new Map(users.map(u => [String(u._id), u.email]))
  const projects = await Project.find(
    {},
    'name owner_ref compiler rootDoc_id updatedAt'
  ).exec()
  const out = projects
    .map(p => ({
      id: String(p._id),
      name: p.name,
      owner: String(p.owner_ref),
      ownerEmail: emailById.get(String(p.owner_ref)) || null,
      compiler: p.compiler || 'pdflatex',
      rootDocId: p.rootDoc_id ? String(p.rootDoc_id) : null,
      updatedAt: p.updatedAt || null,
    }))
    .sort((a, b) => String(b.updatedAt || '').localeCompare(String(a.updatedAt || '')))
  return { ok: true, projects: out }
}

async function cmdInfo(projectId) {
  if (!projectId) throw new Error('--project is required')
  const project = await ProjectGetter.promises.getProject(projectId)
  if (!project) throw new Error('project not found: ' + projectId)
  const owner = await User.findById(project.owner_ref, 'email').exec()
  const docs = await ProjectEntityHandler.promises.getAllDocs(projectId)
  const files = await ProjectEntityHandler.promises.getAllFiles(projectId)
  const docEntries = Object.entries(docs || {}).map(([p, d]) => ({
    path: relPath(p),
    type: 'doc',
    id: String(d._id),
    hash: sha256Text((Array.isArray(d.lines) ? d.lines : []).join('\n')),
    lines: Array.isArray(d.lines) ? d.lines.length : null,
  }))
  let rootDoc = null
  if (project.rootDoc_id) {
    const hit = docEntries.find(d => d.id === String(project.rootDoc_id))
    if (hit) rootDoc = hit.path
  }
  const fileEntries = Object.entries(files || {}).map(([p, f]) => ({
    path: relPath(p),
    type: 'file',
    id: String(f._id),
    hash: f.hash || null,
    size: f.size || null,
  }))
  const manifest = [...docEntries, ...fileEntries].sort((a, b) =>
    a.path.localeCompare(b.path)
  )
  return {
    ok: true,
    project: {
      id: String(project._id),
      name: project.name,
      owner: String(project.owner_ref),
      ownerEmail: owner?.email || null,
      compiler: project.compiler || 'pdflatex',
      rootDoc,
      rootDocId: project.rootDoc_id ? String(project.rootDoc_id) : null,
      updatedAt: project.updatedAt || null,
    },
    manifest,
  }
}

async function cmdSync(projectId, opts) {
  if (!projectId) throw new Error('--project is required')
  if (!opts.source) throw new Error('--source is required')
  const srcRoot = path.resolve(opts.source)
  const st = await fsp.stat(srcRoot)
  if (!st.isDirectory()) throw new Error('source is not a directory: ' + srcRoot)

  const project = await ProjectGetter.promises.getProject(projectId)
  if (!project) throw new Error('project not found: ' + projectId)
  const userId = String(project.owner_ref)

  const { files: srcFiles, dirs: srcDirs } = await walkSource(srcRoot)
  const srcFileSet = new Set(srcFiles)
  const srcDirSet = new Set(srcDirs)

  const docsRaw = await ProjectEntityHandler.promises.getAllDocs(projectId)
  const filesRaw = await ProjectEntityHandler.promises.getAllFiles(projectId)
  const docs = new Map()
  for (const [p, d] of Object.entries(docsRaw || {})) docs.set(relPath(p), d)
  const files = new Map()
  for (const [p, f] of Object.entries(filesRaw || {})) files.set(relPath(p), f)

  let deletePaths = []
  if (opts['delete-file']) {
    const parsed = JSON.parse(await fsp.readFile(opts['delete-file'], 'utf8'))
    if (Array.isArray(parsed)) deletePaths = parsed.map(relPath)
  }
  if (opts.prune) {
    for (const p of docs.keys()) if (!srcFileSet.has(p)) deletePaths.push(p)
    for (const p of files.keys()) if (!srcFileSet.has(p)) deletePaths.push(p)
  }
  deletePaths = [...new Set(deletePaths)].filter(
    p => docs.has(p) || files.has(p)
  )

  const result = {
    ok: true,
    projectId,
    userId,
    added: [],
    updated: [],
    unchanged: [],
    deleted: [],
    foldersDeleted: [],
  }

  // Delete explicit / pruned files and docs first (deepest first).
  for (const p of [...deletePaths].sort((a, b) => b.split('/').length - a.split('/').length)) {
    try {
      await EditorController.promises.deleteEntityWithPath(
        projectId,
        '/' + p,
        'campus-latex-editor',
        userId
      )
      result.deleted.push(p)
      docs.delete(p)
      files.delete(p)
    } catch (err) {
      result.deleteErrors = result.deleteErrors || []
      result.deleteErrors.push({ path: p, error: String(err?.message || err) })
    }
  }

  // Prune extra folders, deepest first.
  if (opts.prune) {
    const entities = await ProjectEntityHandler.promises.getAllEntities(projectId)
    const folderPaths = []
    for (const f of entities.folders || []) {
      const p = relPath(f.path)
      if (p) folderPaths.push(p)
    }
    for (const p of folderPaths.sort((a, b) => b.split('/').length - a.split('/').length)) {
      if (srcDirSet.has(p)) continue
      try {
        await EditorController.promises.deleteEntityWithPath(
          projectId,
          '/' + p,
          'campus-latex-editor',
          userId
        )
        result.foldersDeleted.push(p)
      } catch (err) {
        result.deleteErrors = result.deleteErrors || []
        result.deleteErrors.push({ path: p, error: String(err?.message || err) })
      }
    }
  }

  for (const rel of srcFiles) {
    const abs = path.join(srcRoot, rel)
    const base = path.basename(rel)
    let typeInfo
    try {
      typeInfo = await FileTypeManager.promises.getType(base, abs, null)
    } catch (err) {
      typeInfo = { binary: false, encoding: 'utf8' }
    }
    if (typeInfo.binary) {
      const buf = await fsp.readFile(abs)
      const sha1 = crypto
        .createHash('sha1')
        .update(Buffer.from(`blob ${buf.length}\0`))
        .update(buf)
        .digest('hex')
      const existing = files.get(rel)
      if (existing && existing.hash && String(existing.hash).toLowerCase() === sha1) {
        result.unchanged.push(rel)
        continue
      }
      const wasExisting = !!(existing || docs.has(rel))
      await EditorController.promises.upsertFileWithPath(
        projectId,
        '/' + rel,
        abs,
        null,
        'campus-latex-editor',
        userId
      )
      ;(wasExisting ? result.updated : result.added).push(rel)
    } else {
      const content = await fsp.readFile(abs, typeInfo.encoding || 'utf8')
      const lines = content.split(/\r\n|\n|\r/)
      const existing = docs.get(rel)
      if (existing && Array.isArray(existing.lines)) {
        const same =
          existing.lines.length === lines.length &&
          existing.lines.every((ln, i) => ln === lines[i])
        if (same) {
          result.unchanged.push(rel)
          continue
        }
      }
      const wasExisting = !!(existing || files.has(rel))
      await EditorController.promises.upsertDocWithPath(
        projectId,
        '/' + rel,
        lines,
        'campus-latex-editor',
        userId
      )
      ;(wasExisting ? result.updated : result.added).push(rel)
    }
  }

  return result
}

async function cmdManifest(projectId) {
  if (!projectId) throw new Error('--project is required')
  const state = await currentProjectState(projectId, true)
  const manifest = [...state.entries()]
    .map(([p, v]) => ({ path: p, type: v.type, hash: v.hash }))
    .sort((a, b) => a.path.localeCompare(b.path))
  return { ok: true, manifest }
}

async function prepareSourceForPlan(rel, srcRoot, op) {
  const abs = path.join(srcRoot, rel)
  const st = await fsp.stat(abs)
  if (!st.isFile()) throw new Error('not a regular file')
  const base = path.basename(rel)
  let typeInfo
  try {
    typeInfo = await FileTypeManager.promises.getType(base, abs, null)
  } catch {
    typeInfo = { binary: false, encoding: 'utf8' }
  }
  if (typeInfo.binary) {
    const buf = await fsp.readFile(abs)
    const hash = gitBlobHash(buf)
    if (op.new_git && op.new_git !== hash) throw new Error('source_changed_since_plan')
    if (!op.new_git && op.new_sha256) throw new Error('source_type_changed')
    return { type: 'file', hash, absPath: abs }
  }
  const content = await fsp.readFile(abs, typeInfo.encoding || 'utf8')
  const lines = content.split(/\r\n|\n|\r/)
  const hash = sha256Text(lines.join('\n'))
  if (op.new_sha256 && op.new_sha256 !== hash) throw new Error('source_changed_since_plan')
  if (!op.new_sha256 && op.new_git) throw new Error('source_type_changed')
  return { type: 'doc', hash, lines, absPath: abs }
}

const LEASE_DIR = '/workspace/cep-paper/agent-leases'

function leaseFile(projectId) {
  return path.join(LEASE_DIR, `${String(projectId).replace(/[^a-zA-Z0-9._-]/g, '_')}.lease.json`)
}

async function withLeaseMutex(projectId, fn) {
  await fsp.mkdir(LEASE_DIR, { recursive: true, mode: 0o700 })
  const mutex = path.join(
    LEASE_DIR,
    `.${String(projectId).replace(/[^a-zA-Z0-9._-]/g, '_')}.mutex`
  )
  const start = Date.now()
  while (true) {
    try {
      await fsp.mkdir(mutex, { mode: 0o700 })
      break
    } catch (err) {
      if (err?.code !== 'EEXIST') throw err
      if (Date.now() - start > 5000) {
        // Recover stale mutex left by a crashed process.
        try {
          const st = await fsp.stat(mutex)
          if (Date.now() - st.mtimeMs > 10000) {
            await fsp.rm(mutex, { recursive: true, force: true })
          }
        } catch {}
      }
      if (Date.now() - start > 8000) throw new Error('agent lease mutex timeout')
      await new Promise(resolve => setTimeout(resolve, 50))
    }
  }
  try {
    return await fn()
  } finally {
    await fsp.rm(mutex, { recursive: true, force: true }).catch(() => {})
  }
}

async function readLease(projectId) {
  try {
    const raw = await fsp.readFile(leaseFile(projectId), 'utf8')
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' ? parsed : null
  } catch (err) {
    if (err?.code === 'ENOENT') return null
    return null
  }
}

async function writeLease(projectId, lease) {
  const file = leaseFile(projectId)
  const tmp = `${file}.${process.pid}.tmp`
  await fsp.writeFile(tmp, JSON.stringify(lease, null, 2) + '\n', { mode: 0o600 })
  await fsp.rename(tmp, file)
}

async function leaseAcquire(projectId, owner, ttlSeconds) {
  if (!projectId) throw new Error('--project is required')
  if (!owner) throw new Error('--owner is required')
  const ttl = Math.max(5, Number(ttlSeconds) || 300)
  return withLeaseMutex(projectId, async () => {
    const now = Date.now()
    const current = await readLease(projectId)
    if (current && Number(current.expires_at_ms) > now && current.owner !== owner) {
      return { ok: true, status: 'busy', holder: current }
    }
    const lease = {
      project_id: projectId,
      owner,
      acquired_at_ms:
        current && current.owner === owner ? Number(current.acquired_at_ms) || now : now,
      renewed_at_ms: now,
      expires_at_ms: now + ttl * 1000,
      ttl_seconds: ttl,
      hostname: os.hostname(),
      pid: process.pid,
    }
    await writeLease(projectId, lease)
    return { ok: true, status: 'acquired', lease }
  })
}

async function leaseRenew(projectId, owner, ttlSeconds) {
  if (!projectId) throw new Error('--project is required')
  if (!owner) throw new Error('--owner is required')
  const ttl = Math.max(5, Number(ttlSeconds) || 300)
  return withLeaseMutex(projectId, async () => {
    const now = Date.now()
    const current = await readLease(projectId)
    if (!current) return { ok: true, status: 'missing' }
    if (current.owner !== owner) return { ok: true, status: 'busy', holder: current }
    if (Number(current.expires_at_ms) <= now) return { ok: true, status: 'expired', holder: current }
    current.renewed_at_ms = now
    current.expires_at_ms = now + ttl * 1000
    current.ttl_seconds = ttl
    await writeLease(projectId, current)
    return { ok: true, status: 'renewed', lease: current }
  })
}

async function leaseRelease(projectId, owner) {
  if (!projectId) throw new Error('--project is required')
  if (!owner) throw new Error('--owner is required')
  return withLeaseMutex(projectId, async () => {
    const current = await readLease(projectId)
    if (!current) return { ok: true, status: 'released', released: false }
    if (current.owner !== owner) return { ok: true, status: 'not_owner', holder: current, released: false }
    await fsp.rm(leaseFile(projectId), { force: true })
    return { ok: true, status: 'released', released: true }
  })
}

async function leaseStatus(projectId) {
  if (!projectId) throw new Error('--project is required')
  const current = await readLease(projectId)
  const now = Date.now()
  return {
    ok: true,
    active: !!(current && Number(current.expires_at_ms) > now),
    lease: current,
  }
}

async function checkLeaseHeld(projectId, owner) {
  const current = await readLease(projectId)
  const now = Date.now()
  if (!current) return { held: false, reason: 'lease_missing', holder: null }
  if (current.owner !== owner) {
    return { held: false, reason: 'lease_busy', holder: current }
  }
  if (Number(current.expires_at_ms) <= now) {
    return { held: false, reason: 'lease_expired', holder: current }
  }
  return { held: true, lease: current }
}

async function cmdApplyPlan(projectId, opts) {
  if (!projectId) throw new Error('--project is required')
  if (!opts.plan) throw new Error('--plan is required')
  if (!opts.source) throw new Error('--source is required')
  if (!opts.owner) throw new Error('--owner is required for apply-plan')
  const srcRoot = path.resolve(opts.source)
  const plan = JSON.parse(await fsp.readFile(opts.plan, 'utf8'))
  const ops = Array.isArray(plan.ops) ? plan.ops : []
  const project = await ProjectGetter.promises.getProject(projectId)
  if (!project) throw new Error('project not found: ' + projectId)
  const userId = String(project.owner_ref)

  // Single-Agent project lease: two Agents may never write concurrently.
  const leaseCheck = await checkLeaseHeld(projectId, opts.owner)
  if (!leaseCheck.held) {
    return {
      ok: true,
      status: 'conflict',
      conflicts: [
        {
          path: '<agent-lease>',
          reason: leaseCheck.reason,
          current: leaseCheck.holder
            ? { owner: leaseCheck.holder.owner, expires_at_ms: leaseCheck.holder.expires_at_ms }
            : null,
        },
      ],
      applied: [],
    }
  }

  // Authoritative preflight against fresh project content; abort before any write.
  const state = await currentProjectState(projectId, true)
  const conflicts = []
  const prepared = []
  for (const op of ops) {
    const rel = relPath(op.path)
    if (!rel || rel.split('/').some(seg => seg === '' || seg === '.' || seg === '..')) {
      conflicts.push({ path: rel, reason: 'invalid_path' })
      continue
    }
    const current = state.get(rel) || null
    const action = op.action
    if (action === 'add') {
      if (current) {
        conflicts.push({
          path: rel,
          reason: 'remote_exists',
          current: { type: current.type, hash: current.hash },
        })
        continue
      }
      try {
        const prep = await prepareSourceForPlan(rel, srcRoot, op)
        prepared.push({ op: { ...op, path: rel, action }, prep, current })
      } catch (err) {
        conflicts.push({ path: rel, reason: String(err?.message || err) })
      }
    } else if (action === 'update' || action === 'delete') {
      const exp = op.expected || {}
      if (!current) {
        conflicts.push({
          path: rel,
          reason: 'remote_missing',
          expected: { type: exp.type, hash: exp.hash },
        })
        continue
      }
      if (current.type !== exp.type || current.hash !== exp.hash) {
        conflicts.push({
          path: rel,
          reason: 'remote_changed',
          expected: { type: exp.type, hash: exp.hash },
          current: { type: current.type, hash: current.hash },
        })
        continue
      }
      if (action === 'delete') {
        prepared.push({ op: { ...op, path: rel, action }, current })
      } else {
        try {
          const prep = await prepareSourceForPlan(rel, srcRoot, op)
          prepared.push({ op: { ...op, path: rel, action }, prep, current })
        } catch (err) {
          conflicts.push({ path: rel, reason: String(err?.message || err) })
        }
      }
    } else {
      conflicts.push({ path: rel, reason: 'unknown_action', action })
    }
  }
  if (conflicts.length > 0) {
    return { ok: true, status: 'conflict', conflicts, applied: [] }
  }

  // Perform writes only after every operation passed preflight.
  const applied = []
  const ordered = [...prepared].sort((a, b) => {
    if (a.op.action === 'delete' && b.op.action !== 'delete') return -1
    if (a.op.action !== 'delete' && b.op.action === 'delete') return 1
    return a.op.path.localeCompare(b.op.path)
  })
  for (const item of ordered) {
    const { op, prep } = item
    const rel = op.path
    if (op.action === 'delete') {
      await EditorController.promises.deleteEntityWithPath(
        projectId,
        '/' + rel,
        'campus-latex-editor',
        userId
      )
      applied.push({ path: rel, action: 'delete' })
    } else if (prep.type === 'file') {
      await EditorController.promises.upsertFileWithPath(
        projectId,
        '/' + rel,
        prep.absPath,
        null,
        'campus-latex-editor',
        userId
      )
      applied.push({ path: rel, action: op.action, type: 'file', hash: prep.hash })
    } else {
      await EditorController.promises.upsertDocWithPath(
        projectId,
        '/' + rel,
        prep.lines,
        'campus-latex-editor',
        userId
      )
      applied.push({ path: rel, action: op.action, type: 'doc', hash: prep.hash })
    }
  }
  return { ok: true, status: 'applied', conflicts: [], applied }
}

async function main() {
  const { cmd, opts } = parseArgs(process.argv.slice(2))
  if (cmd === 'list') {
    emit(await cmdList())
  } else if (cmd === 'info') {
    emit(await cmdInfo(opts.project))
  } else if (cmd === 'manifest') {
    emit(await cmdManifest(opts.project))
  } else if (cmd === 'apply-plan') {
    emit(await cmdApplyPlan(opts.project, opts))
  } else if (cmd === 'lease-acquire') {
    emit(await leaseAcquire(opts.project, opts.owner, opts.ttl))
  } else if (cmd === 'lease-renew') {
    emit(await leaseRenew(opts.project, opts.owner, opts.ttl))
  } else if (cmd === 'lease-release') {
    emit(await leaseRelease(opts.project, opts.owner))
  } else if (cmd === 'lease-status') {
    emit(await leaseStatus(opts.project))
  } else if (cmd === 'sync') {
    emit(await cmdSync(opts.project, opts))
  } else {
    throw new Error('unknown command: ' + cmd)
  }
}

try {
  await main()
  process.exit(0)
} catch (err) {
  emit({ ok: false, error: String(err?.message || err), stack: String(err?.stack || '') })
  process.exit(1)
}
