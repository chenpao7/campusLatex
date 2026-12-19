# Campus LaTeX Editor — detailed workflow & notes

## Reuse of existing snapshot capability

Campus LaTeX already has:

- `bash /opt/latexsvc/run.sh backup` — exports all user projects into
  `/workspace/cep-paper/backups/<UTC>/<user>_<email>_projects.zip`;
- `run.sh daily` — runs that backup about once every 24 hours;
- Overleaf project history data under `/workspace/cep-paper/data/history`.

The existing backup is source-level and coarse (daily). `campus-latex-editor`
reuses the same official exporter for a **pre-edit baseline single-project ZIP** and adds:

- local Git repository for fine-grained text changes;
- configurable periodic autosave commits (`--save-interval-minutes`, default 10, `0` = manual only);
- verified incremental sync to the live Overleaf project;
- rollback to any Git commit/tag, with live re-verification.

Build artifacts (`output.*`, aux/log/fls/etc.) are not part of the exported project source and are not committed.

## Local state layout

```
~/.campus-latex-editor/
  servers/<ssh-hash>/projects/<PROJECT_ID>/
    config.json          # ssh, project, remote workdir, baseline, autosave interval
    repo/                # Git worktree containing project source
    backups/<UTC>/       # project.zip + dpkg-packages.txt.gz + meta.json
    staged.json          # files synced to remote workdir
    applied.json         # files last applied to live Overleaf project
    logs/                # compile/diagnose/verify logs
```

## Server paths

- Official backup snapshot: `/workspace/cep-paper/backups/<UTC>-editor-<PROJECT_ID>/project.zip`
- Mutable remote workdir: `/workspace/cep-paper/agent-work/<PROJECT_ID>/<UTC>/source`
- Helper script: `/opt/latexsvc/agent/overleaf_tool.mjs`

## SSH connection guidance

Use a key or an existing control master / tunnel:

```bash
# Open once on the operator's machine (password typed by operator, never stored):
ssh -M -S /tmp/campus-latex-editor.ctl -o ControlPersist=3600 -p PORT USER@HOST -N

export CAMPUS_LATEX_EDITOR_SSH='ssh -S /tmp/campus-latex-editor.ctl -p PORT USER@HOST'
```

If using a wrapper command, it must accept the remote command as a single trailing argument and forward stdout/stderr. Keep credentials out of the repo.

## Error-fix examples

- Missing class like `acmart.cls`: inspect `diagnose`; verify/install `texlive-publishers` (snapshot package list first); if fonts/styles missing, install only needed TeX packages/fonts and record them; re-run `compile --from-project`.
- Undefined references/citations after first pass: template usually resolves on subsequent passes; `latexmk` runs multiple passes automatically. If truly undefined, fix keys/paths or run bibtex/biber via `latexmk` support.
- Overfull/underfull boxes and typography: edit `.tex`/macros, keep changes in Git, recompile.
- Language polish/content rewrite: edit local Git files, commit checkpoint, compile (`stage` not needed before local edit; `stage` uploads), then `apply` verified. Use `commit` milestones; respect the user's autosave interval.

## Rollback semantics

- `rollback --to baseline` restores the exact pre-agent source state (Git reset + remote workdir restore + `sync --prune` + fresh project compile verification).
- System package installs are not automatically undone by project rollback; report the exact package command and reverse command (e.g. `apt-get remove texlive-publishers`). The baseline `dpkg-packages.txt.gz` is available for audit.
- The server-side backup ZIP under `/workspace/cep-paper/backups/...` is immutable after creation and can be restored manually if needed.

## Safety checklist

- [ ] User confirmed target project and write permission.
- [ ] User chose autosave interval; set via `init`/`set-interval`.
- [ ] `init` baseline zip checksum verified; Git baseline commit exists.
- [ ] Edits happen in local Git worktree; commits are meaningful/periodic.
- [ ] `compile` succeeds before `apply`.
- [ ] `apply` fresh-export verification reports OK, or rollback performed.
- [ ] No passwords/tokens/activation links captured in logs or chat.
