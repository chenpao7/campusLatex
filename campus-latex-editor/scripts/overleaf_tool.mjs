#!/usr/bin/env node
// Server-side helper for Campus LaTeX Editor skill.
// Runs with Overleaf's PnP loader inside /overleaf/services/web as latexsvc.

import fs from 'node:fs'
import fsp from 'node:fs/promises'
import path from 'node:path'
import crypto from 'node:crypto'

import { Project } from 'file:///overleaf/services/web/app/src/models/Project.mjs'
import { User } from 'file:///overleaf/services/web/app/src/models/User.mjs'
import ProjectGetter from 'file:///overleaf/services/web/app/src/Features/Project/ProjectGetter.mjs'
import ProjectEntityHandler from 'file:///overleaf/services/web/app/src/Features/Project/ProjectEntityHandler.mjs'
import EditorController from 'file:///overleaf/services/web/app/src/Features/Editor/EditorController.mjs'
import FileTypeManager from 'file:///overleaf/services/web/app/src/Features/Uploads/FileTypeManager.mjs'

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

async function main() {
  const { cmd, opts } = parseArgs(process.argv.slice(2))
  if (cmd === 'list') {
    emit(await cmdList())
  } else if (cmd === 'info') {
    emit(await cmdInfo(opts.project))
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
