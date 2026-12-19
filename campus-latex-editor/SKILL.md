---
name: campus-latex-editor
description: Safely inspect and edit an existing Campus LaTeX (Overleaf CEP) project over SSH — fix LaTeX compile errors, install missing TeX packages, polish English academic writing, and revise content — with official project-export snapshots, local Git checkpoints, configurable autosave interval, verified apply, and rollback.
---

# Campus LaTeX Editor

Use this skill when the user wants an agent to work on a paper/project hosted on a Campus LaTeX (Overleaf CEP) server: fix compilation errors, install missing TeX dependencies, polish language, rewrite sections, unify terminology, fix references/figures, etc. It is not limited to compilation.

## Mandatory first questions (before touching the project)

Ask the user briefly, with choices where possible:

1. **Target**: project name/id or project URL on the Campus LaTeX server.
2. **Connection**: an already authorized SSH command (key/agent/ControlMaster recommended). Never ask the user to paste passwords, activation URLs, or private keys into chat; never write them into the repo or logs.
3. **Autosave interval**: how often should the local Git workspace save a checkpoint?
   - Options: every 5 min / every 10 min (default) / every 30 min / only manual (`0`), or after each successful compile/phase.
   - This is stored per project via `init --save-interval-minutes N` or `set-interval --minutes N`.
4. **Write authorization**: confirm whether the agent may modify the live Overleaf project. For read-only diagnosis, only run `list`/`diagnose`. Only `apply`/`rollback` writes to the live project.

## Tooling

Helper script: `scripts/campus_latex_editor.py` (Python 3 stdlib + local `git`).
Server-side helper: `scripts/overleaf_tool.mjs` (automatically uploaded to the server and executed under Overleaf's own environment).

Set one of:

```bash
export CAMPUS_LATEX_EDITOR_SSH='ssh -S /tmp/campus-latex-editor.ctl -p LATEST_PORT USER@HOST'
# or pass --ssh 'ssh -p LATEST_PORT USER@HOST' to every command
```

Do not store SSH passwords in the repository. If password auth is unavoidable, use an operator-provided ControlMaster or wrapper.

## Dynamic SSH port / container changes (important)

The Campus LaTeX container may be replaced by the operator; when that happens the SSH port (and possibly host) changes. **The operator will send the latest port separately each time.** Therefore:

- Always ask/use the latest port provided by the operator at the start of each session. Never hardcode, cache long-term, guess, or port-scan an old port; never commit any real IP/port/password to the repo or logs.
- Re-create the local ControlMaster with the latest port when it changes, e.g.:

  ```bash
  ssh -f -M -S /tmp/campus-latex-editor.ctl -o ControlPersist=3600 \
    -o ExitOnForwardFailure=yes -p LATEST_PORT USER@HOST -N
  ```

- Local Git history/workspace is keyed by the Overleaf **project id**, not the SSH port, so changing the port does **not** lose snapshots/commits or require re-running `init`. Just pass the new `--ssh 'ssh -p NEW_PORT USER@HOST'` (or update `CAMPUS_LATEX_EDITOR_SSH`); existing local state is reused.
- If connection fails (refused/timeout/host-key change), stop and ask the operator for the latest container port/connection details; do not try alternate ports or change server settings.

## Teacher-accessible server workspace

When the operator provides a teacher OS account, the only project/shared directory it may read or write is `/workspace/tex/` (for example `/workspace/tex/paper` with the LaTeX source). Other directories under `/workspace` (and `/workspace/cep-paper`, the live Overleaf data) are root/service-only and must not be accessed by the teacher agent. Teacher-side agents should edit only under `/workspace/tex/` via the teacher SSH account; do not use sudo/root or look for credentials.

## Workflow

### 1. Read-only locate and diagnose

```bash
python3 scripts/campus_latex_editor.py list
python3 scripts/campus_latex_editor.py --project <PROJECT_ID> diagnose
```

`diagnose` reads the latest `output.log`/`output.stdout` from the project compile cache and prints project metadata, compiler, root doc, and concise error lines. Save detailed reasoning from the full log under the local workspace `logs/`.

### 2. Create baseline BEFORE any modification

```bash
python3 scripts/campus_latex_editor.py --project <PROJECT_ID> init --save-interval-minutes 10
```

`init`:

- reuses the deployment's official Overleaf project export (same exporter as `/opt/latexsvc/run.sh backup`) into
  `/workspace/cep-paper/backups/<UTC>-editor-<PROJECT_ID>/project.zip`;
- extracts a remote working copy under `/workspace/cep-paper/agent-work/<PROJECT_ID>/<UTC>/source`;
- downloads the verified snapshot zip + `dpkg-packages.txt.gz` locally under `~/.campus-latex-editor/.../backups/<UTC>/`;
- creates a local Git repo under `~/.campus-latex-editor/.../repo` with a `baseline` commit/tag and manifests.

If a workspace already exists, `init` refuses unless `--force`; use `status`/`history`/`rollback` instead. Never start editing the live project without a verified baseline.

### 3. Work locally in the Git worktree

Edit files under the printed Git workdir (for example `sections/01_intro.tex`, `main.tex`, `references.bib`). Use normal LaTeX/Git practice. Keep edits focused; do not commit build outputs.

Checkpointing:

- Ask the user for the autosave interval at session start and set it when initializing or with `set-interval`.
- The interval is enforced opportunistically whenever a helper command runs; additionally commit at each meaningful milestone/successful compile:
  ```bash
  python3 scripts/campus_latex_editor.py --project <PROJECT_ID> commit -m "fix: ..."
  ```
- `history` shows recent commits; `status` shows dirty state/interval/HEAD.

### 4. Compile locally-staged tree on the server

```bash
python3 scripts/campus_latex_editor.py --project <PROJECT_ID> stage
python3 scripts/campus_latex_editor.py --project <PROJECT_ID> compile
```

`stage` uploads only changed/new files into the remote workdir and removes deleted ones. `compile` runs `latexmk` as `latexsvc` under the same TeX Live, with no shell escape, using the project's compiler/root doc. Logs are saved to the local `logs/` directory. Fix errors and repeat.

Useful checks:

- `compile --from-project`: fresh export from the live Overleaf project, then compile (what the user sees).
- `verify`: same fresh live-project verification without changing anything.
- `diagnose`: quick look at the latest Overleaf compile cache.

### 5. Handle missing TeX packages carefully

- Missing single `.cls/.sty` without many dependencies: prefer a project-local file (tracked in Git) or a verified local texmf addition; record exactly what was added.
- Missing Debian/TeX Live package: verify candidate (`apt-cache policy`, simulation), snapshot package state already exists from `init`, install the minimal package, compile, and report the exact install + rollback command in the final message. Example:
  ```bash
  apt-get install -y --no-install-recommends texlive-publishers
  # rollback: apt-get remove texlive-publishers
  ```
- Never overwrite system files silently; record every system-level change in the workspace `logs/`/final report.

### 6. Apply to the live Overleaf project with verification

Only after the staged tree compiles cleanly:

```bash
python3 scripts/campus_latex_editor.py --project <PROJECT_ID> apply -m "fix: ..."
```

`apply` (conflict-safe, Agent-owned files only):

1. commits any dirty local worktree changes as a checkpoint;
2. acquires a server-side project-level Agent lease (`/workspace/cep-paper/agent-leases`, 300s TTL, released in `finally`); if another Agent holds an active lease the operation aborts before planning/staging/writing;
3. fetches a fresh manifest of the **live** Overleaf project (flushing pending doc updates) and computes only files touched by this Agent (local content differs from the last applied baseline). Untouched local files are never uploaded, even if collaborators changed them online;
3. validates every planned update/add/delete with optimistic concurrency:
   - update/delete requires live content and type to equal the Agent's last-applied version;
   - add requires the path to be absent on the live project;
   - any conflict aborts the **entire** apply **before any write** (exit code 2), printing conflicting paths; nothing is silently merged or overwritten;
4. if preflight passes, re-validates the same plan and Agent lease on the server right before writing and updates the project only through Overleaf's `EditorController` path API (`upsertDocWithPath` / `upsertFileWithPath` / `deleteEntityWithPath`) — never edits MongoDB or compile cache directly;
5. only deletes files the Agent itself previously wrote and that still match the Agent's last-applied hash; collaborator-added files are always preserved by default;
6. re-exports the live project and compiles it; reports `[verify-project] OK` with PDF size/pages or rollback guidance on failure.

On conflict: stop, report the conflict list, do not retry blindly; coordinate with the collaborator, refresh/re-init a clean baseline (or have the teacher/operator resolve) before applying again. Use `--no-verify` only when the user explicitly asks. `--prune` is deprecated/ignored: collaborator files are never pruned.

### 7. History and rollback

```bash
python3 scripts/campus_latex_editor.py --project <PROJECT_ID> history
python3 scripts/campus_latex_editor.py --project <PROJECT_ID> rollback --to baseline
python3 scripts/campus_latex_editor.py --project <PROJECT_ID> rollback --to <commit>
```

`rollback` resets the local Git worktree, then uses the same conflict-safe Agent-owned-only plan: it restores only paths the Agent previously changed, requires live content to still match the Agent's last-applied version, aborts without writing (and restores local HEAD) on any conflict, and never deletes or prunes collaborator-added files. On success it re-verifies by fresh export + compile. The original server-side backup zip in `/workspace/cep-paper/backups/...` remains as an independent fallback.

Concurrency regression tests: `python3 -m unittest discover -s campus-latex-editor/tests -v`.

## Rules

- Never commit or print secrets/tokens/activation URLs/passwords.
- Never run destructive commands (`rm` on project dirs, database edits, service restarts) unless explicitly authorized.
- Compilation is not sandboxed; only work on trusted projects as the deployment assumes.
- Report: baseline snapshot path/commit, files changed, compile result (ok/errors/pages), system packages installed, apply verification, rollback reference.
