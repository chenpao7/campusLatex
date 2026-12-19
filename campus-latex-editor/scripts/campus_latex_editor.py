#!/usr/bin/env python3
"""Campus LaTeX Editor helper.

Works with an existing Campus LaTeX (Overleaf CEP) deployment over SSH.
Safety model:
  * baseline: official Overleaf single-project export into backups/ + local Git repo
  * ongoing edits: local Git worktree; periodic commits controlled by --save-interval-minutes
  * live project writes: Overleaf internal EditorController via overleaf_tool.mjs
  * every apply / rollback is verified by fresh project export + compile
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

MARKER = "__CAMPUS_LATEX_RESULT__"
REMOTE_TOOL = "/opt/latexsvc/agent/overleaf_tool.mjs"
REMOTE_BACKUP_ROOT = "/workspace/cep-paper/backups"
REMOTE_WORK_ROOT = "/workspace/cep-paper/agent-work"
REMOTE_COMPILE_ROOT = "/workspace/cep-paper/data/compiles"
REMOTE_SERVICE_USER = "latexsvc"
SKIP_NAMES = {".git", ".DS_Store", "__MACOSX"}


# ---------------------------------------------------------------------------
# basic io / transport
# ---------------------------------------------------------------------------
def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def eprint(*a, **kw):
    print(*a, file=sys.stderr, **kw)


def run_remote(ssh_cmd: str, script: str, timeout: int = 180, check: bool = True) -> str:
    b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    remote = f"echo {b64} | base64 -d | bash"
    argv = shlex.split(ssh_cmd) + [remote]
    try:
        proc = subprocess.run(argv, input="", capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"remote command timed out after {timeout}s") from exc
    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    if check and proc.returncode != 0:
        raise RuntimeError(f"remote command failed (rc={proc.returncode}):\n{out[-1200:]}")
    return out


def upload_bytes(ssh_cmd: str, data: bytes, remote_path: str, timeout: int = 120):
    b64 = base64.b64encode(data).decode("ascii")
    qpath = shlex.quote(remote_path)
    qparent = shlex.quote(str(Path(remote_path).parent))
    chunk = 24000
    pieces = [b64[i : i + chunk] for i in range(0, len(b64), chunk)] or [""]
    first = f"mkdir -p {qparent} && rm -f {qpath}.b64 {qpath}"
    # execute in batches to keep each SSH argv moderate
    script = first + "\n"
    for i, piece in enumerate(pieces):
        if i > 0 and i % 12 == 0:
            run_remote(ssh_cmd, script, timeout=timeout)
            script = ""
        script += f"printf '%s' {shlex.quote(piece)} >> {qpath}.b64\n"
    script += (
        f"base64 -d {qpath}.b64 > {qpath} && rm -f {qpath}.b64\n"
        f"chown {REMOTE_SERVICE_USER}:{REMOTE_SERVICE_USER} {qpath} 2>/dev/null || true\n"
        f"chmod 644 {qpath}\n"
    )
    run_remote(ssh_cmd, script, timeout=timeout)


def upload_file(ssh_cmd: str, local_path: Path, remote_path: str, timeout: int = 120):
    upload_bytes(ssh_cmd, Path(local_path).read_bytes(), remote_path, timeout=timeout)


def remote_file_size(ssh_cmd: str, remote_path: str) -> int:
    out = run_remote(ssh_cmd, f"stat -c %s {shlex.quote(remote_path)}")
    nums = re.findall(r"^\d+\s*$", out, flags=re.M)
    if not nums:
        raise RuntimeError(f"unable to stat {remote_path}: {out[-400:]}")
    return int(nums[-1].strip())


def download_file(ssh_cmd: str, remote_path: str, local_path: Path, chunk: int = 131072):
    size = remote_file_size(ssh_cmd, remote_path)
    q = shlex.quote(remote_path)
    local_path = Path(local_path)
    local_path.parent.mkdir(parents=True, exist_ok=True)
    with open(local_path, "wb") as fh:
        offset = 0
        while offset < size or (size == 0 and offset == 0):
            n = min(chunk, max(0, size - offset))
            script = (
                "echo __B64_S__\n"
                f"dd if={q} bs=1 skip={offset} count={n} 2>/dev/null | base64 | tr -d '\\n'\n"
                "echo\n"
                "echo __B64_E__\n"
            )
            out = run_remote(ssh_cmd, script, timeout=180)
            m = re.search(r"__B64_S__\r?\n(.*?)\r?\n__B64_E__", out, flags=re.S)
            if not m:
                raise RuntimeError("download marker missing")
            raw = re.sub(r"\s+", "", m.group(1))
            fh.write(base64.b64decode(raw))
            offset += n
            if size == 0:
                break


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(65536), b""):
            h.update(block)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# remote Overleaf helpers
# ---------------------------------------------------------------------------
OVERLEAF_PRELUDE = r"""
export PATH=/opt/latexsvc/node/bin:/usr/bin:/bin
export HOME=/opt/latexsvc
export OVERLEAF_SITE_URL=http://127.0.0.1:18445 OVERLEAF_CONFIG=/etc/overleaf/settings.js
export OVERLEAF_MONGO_URL='mongodb://127.0.0.1:27017/sharelatex?replicaSet=overleaf' OVERLEAF_REDIS_HOST=127.0.0.1
export OVERLEAF_ENABLE_REGISTER_PAGE=false OVERLEAF_ENABLE_REGISTRATION_PAGE=false OVERLEAF_ALLOW_ANONYMOUS_READ_AND_WRITE_SHARING=false
export OVERLEAF_APP_NAME='Campus LaTeX' WEB_API_USER=overleaf ADMIN_PRIVILEGE_AVAILABLE=true GRACEFUL_SHUTDOWN_DELAY_SECONDS=1
export NODE_ENV=production LOG_LEVEL=error SITE_MAINTENANCE_FILE=/etc/overleaf/site_status
export NODE_OPTIONS="--require /overleaf/.pnp.cjs --import /overleaf/.pnp.register.mjs"
export LISTEN_ADDRESS=127.0.0.1 TEXMFVAR=/var/lib/overleaf/tmp/texmf-var
source /etc/overleaf/env.sh
for key in WEB_API_PASSWORD STAGING_PASSWORD CRYPTO_RANDOM OT_JWT_AUTH_KEY OVERLEAF_INVITE_TOKEN_SECRET; do
  export "$key=$(cat /workspace/cep-paper/$key)"
done
export V1_HISTORY_PASSWORD=$STAGING_PASSWORD
cd /overleaf/services/web
"""


def run_as_latexsvc(ssh_cmd: str, inner: str, timeout: int = 180, extra_env: dict | None = None) -> str:
    env_parts = [
        "HOME=/opt/latexsvc",
        "PATH=/opt/latexsvc/node/bin:/usr/bin:/bin",
        "LANG=C.UTF-8",
    ]
    for k, v in (extra_env or {}).items():
        env_parts.append(f"{k}={shlex.quote(str(v))}")
    script = (
        f"set -e\n"
        f"runuser -u {REMOTE_SERVICE_USER} -- env -i {' '.join(env_parts)} bash -s <<'__EOS__'\n"
        f"{inner}\n__EOS__\n"
    )
    return run_remote(ssh_cmd, script, timeout=timeout)


def parse_node_result(out: str) -> dict:
    idx = out.rfind(MARKER)
    if idx < 0:
        raise RuntimeError("node tool did not return result marker:\n" + out[-1200:])
    line = out[idx + len(MARKER) :].splitlines()[0].strip()
    try:
        return json.loads(line)
    except Exception as exc:
        raise RuntimeError(f"invalid node result: {line[:500]}") from exc


def ensure_tool(ssh_cmd: str, script_dir: Path):
    tool_src = script_dir / "overleaf_tool.mjs"
    if not tool_src.is_file():
        raise RuntimeError(f"missing {tool_src}")
    upload_file(ssh_cmd, tool_src, REMOTE_TOOL)


def node_tool(ssh_cmd: str, args: list[str], timeout: int = 180) -> dict:
    inner = OVERLEAF_PRELUDE + "\nnode " + REMOTE_TOOL + " " + " ".join(shlex.quote(a) for a in args)
    out = run_as_latexsvc(ssh_cmd, inner, timeout=timeout)
    res = parse_node_result(out)
    if not res.get("ok"):
        raise RuntimeError(f"Overleaf tool error: {res.get('error') or res}")
    return res


def remote_export_project(ssh_cmd: str, project_id: str, dest_dir: str, timeout: int = 300):
    inner = OVERLEAF_PRELUDE + f"""
node modules/server-ce-scripts/scripts/export-user-projects.mjs --project-id {shlex.quote(project_id)} --output {shlex.quote(dest_dir + '/project.zip')} --log-level error
"""
    run_as_latexsvc(ssh_cmd, inner, timeout=timeout)
    run_remote(ssh_cmd, f"chmod 600 {shlex.quote(dest_dir + '/project.zip')} && chown {REMOTE_SERVICE_USER}:{REMOTE_SERVICE_USER} {shlex.quote(dest_dir + '/project.zip')} 2>/dev/null || true")


def remote_extract_zip(ssh_cmd: str, zip_path: str, dest_dir: str):
    script = f"""
set -e
rm -rf {shlex.quote(dest_dir)}
mkdir -p {shlex.quote(dest_dir)}
chown {REMOTE_SERVICE_USER}:{REMOTE_SERVICE_USER} {shlex.quote(dest_dir)}
runuser -u {REMOTE_SERVICE_USER} -- env -i HOME=/opt/latexsvc PATH=/usr/bin:/bin unzip -q {shlex.quote(zip_path)} -d {shlex.quote(dest_dir)}
chown -R {REMOTE_SERVICE_USER}:{REMOTE_SERVICE_USER} {shlex.quote(dest_dir)}
"""
    run_remote(ssh_cmd, script, timeout=180)


# ---------------------------------------------------------------------------
# state / git
# ---------------------------------------------------------------------------
def editor_home(cli_home: str | None) -> Path:
    root = cli_home or os.environ.get("CAMPUS_LATEX_EDITOR_HOME") or "~/.campus-latex-editor"
    p = Path(os.path.expanduser(root))
    p.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p, 0o700)
    except OSError:
        pass
    return p


def state_dir(home: Path, ssh_cmd: str, project_id: str) -> Path:
    # Keep workspace history independent of the current SSH port / container endpoint.
    # A container switch can change the forwarded port (and possibly host); the
    # Overleaf project id remains the stable key across reconnects.
    legacy = sorted(home.glob("servers/*/projects/" + project_id))
    for cand in legacy:
        if (cand / "config.json").is_file():
            return cand
    return home / "projects" / project_id


def load_config(sdir: Path) -> dict:
    cfg = sdir / "config.json"
    if not cfg.is_file():
        raise RuntimeError(f"no initialized workspace at {sdir}; run init first")
    return json.loads(cfg.read_text())


def save_config(sdir: Path, cfg: dict):
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "config.json").write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc


def git_has_changes(repo: Path) -> bool:
    return bool(git(repo, "status", "--porcelain").stdout.strip())


def git_commit_all(repo: Path, message: str) -> bool:
    git(repo, "add", "-A")
    if not git_has_changes(repo):
        return False
    git(repo, "commit", "-m", message)
    return True


def git_blob_sha1_bytes(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def file_hash_entry(path: Path) -> dict:
    data = Path(path).read_bytes()
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "git": git_blob_sha1_bytes(data),
    }


def walk_local_manifest(repo: Path) -> dict:
    manifest = {}
    for root, dirs, files in os.walk(repo):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_NAMES)
        for name in sorted(files):
            if name in SKIP_NAMES or name.startswith("._"):
                continue
            p = Path(root) / name
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(repo).as_posix()
            manifest[rel] = file_hash_entry(p)
    return dict(sorted(manifest.items()))


def remote_manifest_map(remote_manifest: list) -> dict:
    out = {}
    for item in remote_manifest or []:
        if not isinstance(item, dict) or "path" not in item:
            continue
        out[str(item["path"]).lstrip("/")] = {
            "type": item.get("type"),
            "hash": item.get("hash"),
        }
    return out


def current_remote_entry(remote_map: dict, rel: str):
    cur = remote_map.get(rel)
    if not cur:
        return None
    return {"type": cur.get("type"), "hash": cur.get("hash")}


def build_apply_plan(local_manifest: dict, applied_manifest: dict, remote_manifest: list):
    """Compute conflict-safe, Agent-owned-only operations.

    Only paths whose local content differs from the last Agent-applied state are
    considered touched by the Agent. Every touched path is compared against a
    fresh live-project manifest before any write is allowed. Files created by
    collaborators are never scheduled for deletion.
    """
    remote_map = remote_manifest_map(remote_manifest)
    ops = []
    conflicts = []

    for rel in sorted(local_manifest):
        local = local_manifest[rel]
        expected = applied_manifest.get(rel)
        if expected is None:
            cur = current_remote_entry(remote_map, rel)
            if cur is not None:
                conflicts.append({"path": rel, "reason": "remote_exists", "current": cur})
            else:
                ops.append(
                    {
                        "action": "add",
                        "path": rel,
                        "expected": None,
                        "new_sha256": local["sha256"],
                        "new_git": local["git"],
                    }
                )
            continue
        unchanged = (
            local.get("sha256") == expected.get("sha256")
            and local.get("git") == expected.get("git")
        )
        if unchanged:
            continue
        exp = {"type": expected.get("type"), "hash": expected.get("remote_hash")}
        cur = current_remote_entry(remote_map, rel)
        if cur is None:
            conflicts.append({"path": rel, "reason": "remote_missing", "expected": exp})
        elif cur["type"] != exp["type"] or cur["hash"] != exp["hash"]:
            conflicts.append(
                {"path": rel, "reason": "remote_changed", "expected": exp, "current": cur}
            )
        else:
            ops.append(
                {
                    "action": "update",
                    "path": rel,
                    "expected": exp,
                    "new_sha256": local["sha256"],
                    "new_git": local["git"],
                }
            )

    # Agent deletions: only paths previously owned/known to the Agent and only
    # when the live file still matches the Agent's last-applied version.
    for rel in sorted(applied_manifest):
        if rel in local_manifest:
            continue
        expected = applied_manifest[rel]
        exp = {"type": expected.get("type"), "hash": expected.get("remote_hash")}
        cur = current_remote_entry(remote_map, rel)
        if cur is None:
            conflicts.append({"path": rel, "reason": "remote_missing", "expected": exp})
        elif cur["type"] != exp["type"] or cur["hash"] != exp["hash"]:
            conflicts.append(
                {"path": rel, "reason": "remote_changed", "expected": exp, "current": cur}
            )
        else:
            ops.append({"action": "delete", "path": rel, "expected": exp})

    return ops, conflicts


def update_applied_manifest(applied_manifest: dict, local_manifest: dict, applied_results: list) -> dict:
    updated = dict(applied_manifest)
    for item in applied_results:
        rel = item["path"]
        if item.get("action") == "delete":
            updated.pop(rel, None)
        else:
            local = local_manifest[rel]
            updated[rel] = {
                "type": item["type"],
                "remote_hash": item["hash"],
                "sha256": local["sha256"],
                "git": local["git"],
            }
    return updated


def save_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True) + "\n")


def load_json(path: Path, default=None):
    if not path.is_file():
        return default
    return json.loads(path.read_text())


def maybe_autosave(sdir: Path, cfg: dict):
    interval = int(cfg.get("save_interval_minutes", 10) or 0)
    if interval <= 0:
        return
    repo = sdir / "repo"
    if not repo.is_dir() or not git_has_changes(repo):
        return
    last = float(cfg.get("last_autosave_epoch") or 0)
    now = time.time()
    if now - last >= interval * 60:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if git_commit_all(repo, f"auto: periodic snapshot ({stamp})"):
            cfg["last_autosave_epoch"] = now
            save_config(sdir, cfg)
            print(f"[autosave] committed working changes to Git ({interval} min interval)")
        else:
            cfg["last_autosave_epoch"] = now
            save_config(sdir, cfg)


# ---------------------------------------------------------------------------
# error summary / remote compile
# ---------------------------------------------------------------------------
ERROR_PATTERNS = [
    re.compile(r"^! .*"),
    re.compile(r"^.*:\d+: .*"),
    re.compile(r"^LaTeX Error: .*"),
    re.compile(r"^Package .* Error: .*"),
    re.compile(r"^.*File `.*' not found.*"),
    re.compile(r"^Emergency stop\."),
    re.compile(r"^.*Fatal error occurred.*"),
    re.compile(r"^Undefined control sequence\."),
    re.compile(r"^.*Citation `.*' .*undefined.*"),
    re.compile(r"^.*Reference `.*' .*undefined.*"),
]


def summarize_log(text: str, max_lines: int = 40) -> list[str]:
    out = []
    seen = set()
    for line in text.splitlines():
        s = line.strip("\r")
        if any(p.match(s) for p in ERROR_PATTERNS):
            key = re.sub(r"\s+", " ", s.strip())
            if key and key not in seen:
                seen.add(key)
                out.append(s.strip())
                if len(out) >= max_lines:
                    break
    return out


def compile_summary_from_log(log_text: str, rc: int, pdf_size: int | None, pages: int | None) -> dict:
    errors = summarize_log(log_text)
    warnings = []
    for line in log_text.splitlines():
        if "Warning" in line and ("undefined" in line or "Font" in line or "Overfull" in line):
            s = line.strip()
            if s and s not in warnings:
                warnings.append(s)
            if len(warnings) >= 15:
                break
    ok = rc == 0 and bool(pdf_size)
    tail = "\n".join(log_text.splitlines()[-25:])
    return {
        "ok": ok,
        "exit_code": rc,
        "pdf_size": pdf_size,
        "pages": pages,
        "errors": errors,
        "warnings": warnings,
        "log_tail": tail,
    }


def remote_compile(ssh_cmd: str, project_meta: dict, source_mode: str, source_path: str | None, timeout: int = 240) -> tuple[dict, str]:
    project_id = project_meta["id"]
    compiler = project_meta.get("compiler") or "pdflatex"
    root_doc = project_meta.get("rootDoc") or "main.tex"
    engine_flag = {"pdflatex": "-pdf", "xelatex": "-xelatex", "lualatex": "-lualatex", "latex": "-pdf"}.get(compiler, "-pdf")
    from_project = source_mode == "project"

    # Remote script: prepare build directory then compile as latexsvc.
    prep_lines = [
        "set -euo pipefail",
        "work=$(mktemp -d /tmp/campus-latex-editor.XXXXXX)",
        "trap 'rm -rf \"$work\"' EXIT",
        "chmod 755 \"$work\"",
        "mkdir -p \"$work/proj\" \"$work/export\"",
        "chown latexsvc:latexsvc \"$work/proj\" \"$work/export\"",
    ]
    if from_project:
        inner_export = OVERLEAF_PRELUDE + """
node modules/server-ce-scripts/scripts/export-user-projects.mjs --project-id """ + shlex.quote(project_id) + """ --output "$OUTFILE" --log-level error >/dev/null 2>&1
"""
        prep_lines += [
            f"runuser -u {REMOTE_SERVICE_USER} -- env -i HOME=/opt/latexsvc PATH=/opt/latexsvc/node/bin:/usr/bin:/bin LANG=C.UTF-8 OUTFILE=\"$work/export/proj.zip\" bash -s >/dev/null <<'__EXPORT_EOS__'",
            inner_export,
            "__EXPORT_EOS__",
            "chown latexsvc:latexsvc \"$work/export/proj.zip\" 2>/dev/null || true",
            "runuser -u latexsvc -- env -i HOME=/opt/latexsvc PATH=/usr/bin:/bin unzip -q \"$work/export/proj.zip\" -d \"$work/proj\"",
        ]
    else:
        prep_lines += [
            f"cp -a {shlex.quote(source_path)}/. \"$work/proj/\"",
        ]
    prep_lines += [
        "rm -rf \"$work/proj/out\"",
        "chown -R latexsvc:latexsvc \"$work/proj\"",
        "set +e",
        f"runuser -u latexsvc -- env -i HOME=/opt/latexsvc PATH=/usr/bin:/bin LANG=C.UTF-8 PROJ=\"$work/proj\" ROOT={shlex.quote(root_doc)} ENGINE={shlex.quote(engine_flag)} TIMEOUT={int(timeout)} bash -s <<'__BUILD_EOS__'",
        r'''cd "$PROJ"
timeout "$TIMEOUT" latexmk -f -no-shell-escape -interaction=nonstopmode -halt-on-error -file-line-error -synctex=1 -outdir=out -jobname=output "$ENGINE" "$ROOT" > driver.log 2>&1
rc=$?
echo "__COMPILE_RC__=$rc"
if [ -f out/output.pdf ]; then
  echo "__PDF_SIZE__=$(stat -c %s out/output.pdf)"
  pages=$(pdfinfo out/output.pdf 2>/dev/null | awk '/^Pages:/{print $2}')
  echo "__PAGES__=${pages:-}"
else
  echo "__PDF_SIZE__=0"
fi
if [ -f out/output.log ]; then
  echo "__LOG_B64_BEGIN__"
  base64 out/output.log | tr -d '\n'
  echo
  echo "__LOG_B64_END__"
else
  echo "__LOG_B64_BEGIN__"
  base64 driver.log | tr -d '\n'
  echo
  echo "__LOG_B64_END__"
fi''',
        "__BUILD_EOS__",
        "exit 0",
    ]
    script = "\n".join(prep_lines) + "\n"
    out = run_remote(ssh_cmd, script, timeout=timeout + 120)

    def find_int(tag: str) -> int | None:
        m = re.search(tag + r"=(\d*)", out)
        if not m:
            return None
        return int(m.group(1)) if m.group(1) else None

    rc = find_int("__COMPILE_RC__")
    pdf_size = find_int("__PDF_SIZE__") or 0
    pages = find_int("__PAGES__")
    m = re.search(r"__LOG_B64_BEGIN__\r?\n(.*?)\r?\n__LOG_B64_END__", out, flags=re.S)
    log_text = ""
    if m:
        try:
            log_text = base64.b64decode(re.sub(r"\s+", "", m.group(1))).decode("utf-8", errors="replace")
        except Exception:
            log_text = ""
    summary = compile_summary_from_log(log_text, rc if rc is not None else -1, pdf_size, pages)
    return summary, log_text


# ---------------------------------------------------------------------------
# workspace commands
# ---------------------------------------------------------------------------
def cmd_list(ssh_cmd: str, script_dir: Path):
    ensure_tool(ssh_cmd, script_dir)
    res = node_tool(ssh_cmd, ["list"])
    projects = res["projects"]
    if not projects:
        print("No projects found.")
        return
    print(f"{'PROJECT_ID':24}  {'COMPILER':9}  {'ROOTDOC':18}  NAME")
    for p in projects:
        print(f"{p['id']:24}  {str(p.get('compiler') or ''):9}  {'-':18}  {p.get('name')}")
    print("\nUse --project <PROJECT_ID> with other commands.")


def cmd_init(args, ssh_cmd: str, script_dir: Path):
    project_id = args.project
    if not project_id:
        raise RuntimeError("--project is required")
    ensure_tool(ssh_cmd, script_dir)
    info = node_tool(ssh_cmd, ["info", "--project", project_id])
    meta = info["project"]
    home = editor_home(args.home)
    sdir = state_dir(home, ssh_cmd, project_id)
    repo = sdir / "repo"
    if (sdir / "config.json").is_file() and not args.force:
        raise RuntimeError(f"workspace already exists: {sdir} (use rollback/history, or --force to re-init)")

    ts = now_utc()
    remote_backup_dir = f"{REMOTE_BACKUP_ROOT}/{ts}-editor-{project_id}"
    remote_workdir = f"{REMOTE_WORK_ROOT}/{project_id}/{ts}/source"

    print(f"[init] project: {project_id} — {meta.get('name')}")
    print(f"[init] creating official project export snapshot: {remote_backup_dir}/project.zip")
    run_remote(
        ssh_cmd,
        f"set -e; mkdir -p {shlex.quote(remote_backup_dir)}; chown {REMOTE_SERVICE_USER}:{REMOTE_SERVICE_USER} {shlex.quote(remote_backup_dir)}; chmod 700 {shlex.quote(remote_backup_dir)}",
    )
    remote_export_project(ssh_cmd, project_id, remote_backup_dir)
    remote_extract_zip(ssh_cmd, f"{remote_backup_dir}/project.zip", remote_workdir)
    remote_export_sha = None
    sha_out = run_remote(ssh_cmd, f"sha256sum {shlex.quote(remote_backup_dir + '/project.zip')}")
    m = re.search(r"([0-9a-f]{64})", sha_out)
    if m:
        remote_export_sha = m.group(1)

    # also snapshot current installed packages (for auditing/rolling back missing-package installs)
    pkg_gz_b64 = run_remote(
        ssh_cmd,
        "dpkg-query -W -f='${Package}=${Version}\\n' 2>/dev/null | gzip | base64 | tr -d '\\n'",
        timeout=120,
    )
    m = re.search(r"([A-Za-z0-9+/=]{20,})", pkg_gz_b64)
    pkg_gz = base64.b64decode(m.group(1)) if m else b""

    # local snapshot archive
    snap_dir = sdir / "backups" / ts
    snap_dir.mkdir(parents=True, exist_ok=True)
    local_zip = snap_dir / "project.zip"
    print("[init] downloading snapshot zip to local workspace")
    download_file(ssh_cmd, f"{remote_backup_dir}/project.zip", local_zip)
    local_sha = sha256_file(local_zip)
    if remote_export_sha and local_sha != remote_export_sha:
        raise RuntimeError("snapshot zip checksum mismatch")
    if pkg_gz:
        (snap_dir / "dpkg-packages.txt.gz").write_bytes(pkg_gz)

    # extract into local git repo
    if repo.exists():
        import shutil

        shutil.rmtree(repo)
    repo.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(local_zip) as zf:
        for member in zf.namelist():
            dest = (repo / member).resolve()
            if not str(dest).startswith(str(repo.resolve())):
                raise RuntimeError(f"unsafe zip member: {member}")
        zf.extractall(repo)
    # remove junk files from extraction
    for p in list(repo.rglob("*")):
        if p.name in {".DS_Store"} or p.name.startswith("._"):
            if p.is_file():
                p.unlink()
    git(repo, "init")
    git(repo, "config", "user.name", "Campus LaTeX Editor")
    git(repo, "config", "user.email", "editor@campus-latex.local")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", f"baseline: {ts} ({meta.get('name')})")
    git(repo, "tag", "-f", "baseline")
    baseline_commit = git(repo, "rev-parse", "HEAD").stdout.strip()

    manifest = walk_local_manifest(repo)
    remote_manifest = node_tool(ssh_cmd, ["manifest", "--project", project_id])["manifest"]
    remote_by_path = {m["path"]: m for m in remote_manifest}
    applied_manifest = {}
    for rel, local in manifest.items():
        rm = remote_by_path.get(rel)
        if rm:
            applied_manifest[rel] = {
                "type": rm["type"],
                "remote_hash": rm["hash"],
                "sha256": local["sha256"],
                "git": local["git"],
            }
    save_json(sdir / "staged.json", manifest)
    save_json(sdir / "applied.json", applied_manifest)
    save_json(sdir / "baseline.json", applied_manifest)
    save_json(snap_dir / "meta.json", meta)

    interval = args.save_interval_minutes if args.save_interval_minutes is not None else 10
    cfg = {
        "ssh_cmd": ssh_cmd,
        "project_id": project_id,
        "project": meta,
        "remote_backup_dir": remote_backup_dir,
        "remote_snapshot_zip": f"{remote_backup_dir}/project.zip",
        "remote_workdir": remote_workdir,
        "snapshot_timestamp": ts,
        "local_snapshot_zip": str(local_zip),
        "baseline_commit": baseline_commit,
        "save_interval_minutes": int(interval),
        "last_autosave_epoch": time.time(),
        "created_at": ts,
    }
    save_config(sdir, cfg)
    print(f"baseline commit: {baseline_commit[:12]}")
    print(f"snapshot zip   : {local_zip} (sha256 {local_sha[:16]}...)")
    print(f"remote backup  : {remote_backup_dir}/project.zip")
    print(f"git workdir    : {repo}")
    print(f"autosave       : every {interval} min (0 = manual only)")
    print(f"compiler       : {meta.get('compiler')}  rootDoc: {meta.get('rootDoc')}")


def ensure_state(args, ssh_cmd: str) -> tuple[Path, dict]:
    if not args.project:
        raise RuntimeError("--project is required")
    home = editor_home(args.home)
    sdir = state_dir(home, ssh_cmd, args.project)
    cfg = load_config(sdir)
    return sdir, cfg


def cmd_diagnose(args, ssh_cmd: str, script_dir: Path):
    sdir, cfg = ensure_state(args, ssh_cmd)
    ensure_tool(ssh_cmd, script_dir)
    info = node_tool(ssh_cmd, ["info", "--project", args.project])
    meta = info["project"]
    script = f"""
d=$(ls -td {shlex.quote(REMOTE_COMPILE_ROOT)}/{shlex.quote(args.project)}-* 2>/dev/null | head -1 || true)
echo "__DIR__=$d"
if [ -n "$d" ]; then
  echo "__LOG_S__"
  if [ -f "$d/output.log" ]; then base64 "$d/output.log" | tr -d '\\n'; fi
  echo
  echo "__LOG_E__"
  echo "__STDOUT_S__"
  if [ -f "$d/output.stdout" ]; then tail -80 "$d/output.stdout" | base64 | tr -d '\\n'; fi
  echo
  echo "__STDOUT_E__"
fi
"""
    out = run_remote(ssh_cmd, script)
    def decode(tag_s, tag_e):
        m = re.search(tag_s + r"\r?\n(.*?)\r?\n" + tag_e, out, flags=re.S)
        if not m:
            return ""
        try:
            return base64.b64decode(re.sub(r"\s+", "", m.group(1))).decode("utf-8", errors="replace")
        except Exception:
            return ""
    log_text = decode("__LOG_S__", "__LOG_E__")
    stdout_text = decode("__STDOUT_S__", "__STDOUT_E__")
    m = re.search(r"__DIR__=(.*)", out)
    compile_dir = m.group(1).strip() if m else ""

    logs_dir = sdir / "logs"
    logs_dir.mkdir(exist_ok=True)
    if log_text:
        (logs_dir / "last-diagnose.log").write_text(log_text)
    errors = summarize_log(log_text)
    print(f"Project: {meta['id']} — {meta.get('name')}")
    print(f"Compiler: {meta.get('compiler')}  rootDoc: {meta.get('rootDoc')}")
    print(f"Latest compile dir: {compile_dir or '(none)'}")
    if errors:
        print("\nErrors:")
        for line in errors[:30]:
            print("  " + line)
    else:
        print("\nNo fatal LaTeX error lines found in latest output.log.")
    if stdout_text.strip():
        tail = [ln for ln in stdout_text.splitlines() if ln.strip()][-8:]
        print("\nLast driver output:")
        for ln in tail:
            print("  " + ln[:200])
    maybe_autosave(sdir, cfg)


def remote_stage_changes(ssh_cmd: str, cfg: dict, sdir: Path):
    repo = sdir / "repo"
    remote_workdir = cfg["remote_workdir"]
    manifest = walk_local_manifest(repo)
    old = load_json(sdir / "staged.json", {}) or {}
    added = [p for p in manifest if p not in old]
    changed = [p for p in manifest if p in old and manifest[p] != old[p]]
    removed = [p for p in old if p not in manifest]
    for rel in added + changed:
        local = repo / rel
        rpath = f"{remote_workdir}/{rel}"
        # ensure parent dirs exist and are accessible to latexsvc
        parent = str(Path(rpath).parent)
        run_remote(
            ssh_cmd,
            f"mkdir -p {shlex.quote(parent)} && chown {REMOTE_SERVICE_USER}:{REMOTE_SERVICE_USER} {shlex.quote(parent)} 2>/dev/null || true",
        )
        upload_file(ssh_cmd, local, rpath)
    for rel in removed:
        rpath = f"{remote_workdir}/{rel}"
        run_remote(ssh_cmd, f"rm -f {shlex.quote(rpath)}")
    run_remote(
        ssh_cmd,
        f"chown -R {REMOTE_SERVICE_USER}:{REMOTE_SERVICE_USER} {shlex.quote(remote_workdir)} 2>/dev/null || true",
    )
    save_json(sdir / "staged.json", manifest)
    return {
        "manifest": manifest,
        "added": added,
        "changed": changed,
        "removed": removed,
    }


def cmd_stage(args, ssh_cmd: str, script_dir: Path):
    sdir, cfg = ensure_state(args, ssh_cmd)
    res = remote_stage_changes(ssh_cmd, cfg, sdir)
    print(
        f"staged to remote workdir: +{len(res['added'])} added, "
        f"~{len(res['changed'])} changed, -{len(res['removed'])} removed"
    )
    for label, items in (("added", res["added"]), ("changed", res["changed"]), ("removed", res["removed"])):
        for item in items[:20]:
            print(f"  {label}: {item}")
    maybe_autosave(sdir, cfg)


def cmd_compile(args, ssh_cmd: str, script_dir: Path):
    sdir, cfg = ensure_state(args, ssh_cmd)
    ensure_tool(ssh_cmd, script_dir)
    if args.from_project:
        meta = node_tool(ssh_cmd, ["info", "--project", args.project])["project"]
        summary, log_text = remote_compile(ssh_cmd, meta, "project", None, timeout=args.timeout)
    else:
        remote_stage_changes(ssh_cmd, cfg, sdir)
        summary, log_text = remote_compile(ssh_cmd, cfg["project"], "workdir", cfg["remote_workdir"], timeout=args.timeout)
    logs_dir = sdir / "logs"
    logs_dir.mkdir(exist_ok=True)
    log_name = f"compile-{'project' if args.from_project else 'workdir'}-{now_utc()}.log"
    (logs_dir / log_name).write_text(log_text)
    print(json.dumps({k: v for k, v in summary.items() if k != "log_tail"}, indent=2, ensure_ascii=False))
    if not summary["ok"] and summary["errors"]:
        print("\nFirst errors:")
        for line in summary["errors"][:20]:
            print("  " + line)
    elif not summary["ok"]:
        print("\nLog tail:")
        print(summary["log_tail"])
    print(f"saved log: {logs_dir / log_name}")
    maybe_autosave(sdir, cfg)
    if not summary["ok"]:
        sys.exit(1)


def print_conflicts(prefix: str, conflicts: list):
    print(f"[{prefix}] CONFLICT: live project changed; no changes were written")
    for c in conflicts[:50]:
        detail = f"  {c.get('path')}: {c.get('reason')}"
        if c.get("expected"):
            detail += f" expected={c['expected']}"
        if c.get("current"):
            detail += f" current={c['current']}"
        print(detail)
    if len(conflicts) > 50:
        print(f"  ... and {len(conflicts) - 50} more conflicts")


def get_agent_id(sdir: Path, cfg: dict) -> str:
    agent_id = cfg.get("agent_id")
    if not agent_id:
        agent_id = uuid.uuid4().hex
        cfg["agent_id"] = agent_id
        save_config(sdir, cfg)
    return agent_id


def apply_remote_changes(ssh_cmd: str, sdir: Path, cfg: dict, repo: Path):
    local_manifest = walk_local_manifest(repo)
    applied = load_json(sdir / "applied.json", {}) or {}
    for rel, entry in applied.items():
        if not isinstance(entry, dict) or "remote_hash" not in entry:
            raise RuntimeError(
                "applied.json uses the old manifest format; re-init this workspace before applying"
            )
    owner = get_agent_id(sdir, cfg)
    lease_res = node_tool(
        ssh_cmd,
        [
            "lease-acquire",
            "--project",
            cfg["project_id"],
            "--owner",
            owner,
            "--ttl",
            "300",
        ],
        timeout=60,
    )
    if lease_res.get("status") != "acquired":
        holder = lease_res.get("holder") or {}
        return {
            "status": "conflict",
            "ops": [],
            "conflicts": [
                {
                    "path": "<agent-lease>",
                    "reason": "agent_lease_busy",
                    "current": {
                        "owner": holder.get("owner"),
                        "expires_at_ms": holder.get("expires_at_ms"),
                    },
                }
            ],
            "applied": [],
        }, local_manifest

    try:
        remote_res = node_tool(ssh_cmd, ["manifest", "--project", cfg["project_id"]], timeout=180)
        ops, conflicts = build_apply_plan(local_manifest, applied, remote_res["manifest"])
        if conflicts:
            return {
                "status": "conflict",
                "ops": ops,
                "conflicts": conflicts,
                "applied": [],
            }, local_manifest
        if not ops:
            return {
                "status": "noop",
                "ops": [],
                "conflicts": [],
                "applied": [],
            }, local_manifest

        # Only files touched by the Agent need to reach the remote workdir.
        remote_stage_changes(ssh_cmd, cfg, sdir)
        plan_local = sdir / "apply-plan.json"
        save_json(plan_local, {"ops": ops})
        remote_plan = f"/tmp/campus-latex-editor-plan-{os.getpid()}.json"
        upload_file(ssh_cmd, plan_local, remote_plan)
        try:
            res = node_tool(
                ssh_cmd,
                [
                    "apply-plan",
                    "--project",
                    cfg["project_id"],
                    "--source",
                    cfg["remote_workdir"],
                    "--plan",
                    remote_plan,
                    "--owner",
                    owner,
                ],
                timeout=180,
            )
        finally:
            run_remote(ssh_cmd, f"rm -f {shlex.quote(remote_plan)}")

        if res.get("status") == "conflict":
            return {
                "status": "conflict",
                "ops": ops,
                "conflicts": res.get("conflicts", []),
                "applied": [],
            }, local_manifest
        if res.get("status") != "applied":
            raise RuntimeError("unexpected apply-plan result: " + json.dumps(res, ensure_ascii=False))

        new_applied = update_applied_manifest(applied, local_manifest, res.get("applied", []))
        save_json(sdir / "applied.json", new_applied)
        return {
            "status": "applied",
            "ops": ops,
            "conflicts": [],
            "applied": res.get("applied", []),
        }, local_manifest
    finally:
        try:
            node_tool(
                ssh_cmd,
                ["lease-release", "--project", cfg["project_id"], "--owner", owner],
                timeout=60,
            )
        except Exception as exc:  # best effort; lease TTL will also expire it
            eprint(f"[lease] warning: release failed: {exc}")


def cmd_apply(args, ssh_cmd: str, script_dir: Path):
    sdir, cfg = ensure_state(args, ssh_cmd)
    ensure_tool(ssh_cmd, script_dir)
    repo = sdir / "repo"
    if git_has_changes(repo):
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        git_commit_all(repo, args.message or f"checkpoint before apply ({stamp})")
        cfg["last_autosave_epoch"] = time.time()
        save_config(sdir, cfg)
        print("[apply] committed working changes before applying")
    if getattr(args, "prune", False):
        print("[apply] note: --prune is ignored; collaborator files are always preserved")
    res, _ = apply_remote_changes(ssh_cmd, sdir, cfg, repo)
    if res["status"] == "conflict":
        print_conflicts("apply", res["conflicts"])
        sys.exit(2)
    if res["status"] == "noop":
        print("[apply] no Agent-owned changes to apply; live project untouched")
        return
    applied_items = res.get("applied", [])
    added = [i["path"] for i in applied_items if i.get("action") == "add"]
    updated = [i["path"] for i in applied_items if i.get("action") == "update"]
    deleted = [i["path"] for i in applied_items if i.get("action") == "delete"]
    print(
        f"[apply] project updated: added={len(added)} "
        f"updated={len(updated)} deleted={len(deleted)}"
    )
    for p in added[:20]:
        print("  added:", p)
    for p in updated[:20]:
        print("  updated:", p)
    for p in deleted[:20]:
        print("  deleted:", p)
    if args.no_verify:
        print("[apply] skipped live project verification (--no-verify)")
        return
    meta = node_tool(ssh_cmd, ["info", "--project", args.project])["project"]
    summary, log_text = remote_compile(ssh_cmd, meta, "project", None, timeout=args.timeout)
    logs_dir = sdir / "logs"
    logs_dir.mkdir(exist_ok=True)
    (logs_dir / f"verify-project-{now_utc()}.log").write_text(log_text)
    print("[verify-project] " + json.dumps({k: v for k, v in summary.items() if k != "log_tail"}, ensure_ascii=False))
    if not summary["ok"]:
        print("[verify-project] FAILED")
        for line in summary["errors"][:20]:
            print("  " + line)
        print("Use 'rollback --to <commit>' to return to a known-good version.")
        sys.exit(1)
    print("[verify-project] OK — live Overleaf project compiles")


def cmd_verify(args, ssh_cmd: str, script_dir: Path):
    sdir, cfg = ensure_state(args, ssh_cmd)
    ensure_tool(ssh_cmd, script_dir)
    meta = node_tool(ssh_cmd, ["info", "--project", args.project])["project"]
    summary, log_text = remote_compile(ssh_cmd, meta, "project", None, timeout=args.timeout)
    logs_dir = sdir / "logs"
    logs_dir.mkdir(exist_ok=True)
    (logs_dir / f"verify-project-{now_utc()}.log").write_text(log_text)
    print(json.dumps({k: v for k, v in summary.items() if k != "log_tail"}, indent=2, ensure_ascii=False))
    if not summary["ok"]:
        for line in summary["errors"][:20]:
            print("  " + line)
        sys.exit(1)


def cmd_commit(args, ssh_cmd: str, script_dir: Path):
    sdir, cfg = ensure_state(args, ssh_cmd)
    repo = sdir / "repo"
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    msg = args.message or f"edit: checkpoint ({stamp})"
    changed = git_commit_all(repo, msg)
    if changed:
        cfg["last_autosave_epoch"] = time.time()
        save_config(sdir, cfg)
        print(f"committed: {git(repo, 'rev-parse', '--short', 'HEAD').stdout.strip()} — {msg}")
    else:
        print("nothing to commit")


def cmd_status(args, ssh_cmd: str, script_dir: Path):
    sdir, cfg = ensure_state(args, ssh_cmd)
    repo = sdir / "repo"
    print(f"project        : {cfg['project_id']} — {cfg['project'].get('name')}")
    print(f"compiler       : {cfg['project'].get('compiler')}  rootDoc: {cfg['project'].get('rootDoc')}")
    print(f"git workdir    : {repo}")
    print(f"HEAD           : {git(repo, 'rev-parse', '--short', 'HEAD').stdout.strip()}")
    print(f"dirty          : {git_has_changes(repo)}")
    print(f"autosave       : {cfg.get('save_interval_minutes')} min (0 = manual)")
    print(f"remote workdir : {cfg.get('remote_workdir')}")
    print(f"baseline zip   : {cfg.get('remote_snapshot_zip')}")
    log = git(repo, "log", "--oneline", "--decorate", "-8").stdout.strip()
    print("recent commits :\n" + ("\n".join("  " + ln for ln in log.splitlines()) if log else "  (none)"))


def cmd_history(args, ssh_cmd: str, script_dir: Path):
    sdir, cfg = ensure_state(args, ssh_cmd)
    repo = sdir / "repo"
    print(git(repo, "log", "--oneline", "--decorate", "--stat", "-20").stdout)


def cmd_set_interval(args, ssh_cmd: str, script_dir: Path):
    sdir, cfg = ensure_state(args, ssh_cmd)
    if args.minutes < 0:
        raise RuntimeError("--minutes must be >= 0")
    cfg["save_interval_minutes"] = int(args.minutes)
    save_config(sdir, cfg)
    print(f"autosave interval set to {args.minutes} min" + (" (manual only)" if args.minutes == 0 else ""))


def cmd_rollback(args, ssh_cmd: str, script_dir: Path):
    sdir, cfg = ensure_state(args, ssh_cmd)
    ensure_tool(ssh_cmd, script_dir)
    repo = sdir / "repo"
    target = args.to or "baseline"
    old_head = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "reset", "--hard", target)
    print(f"[rollback] local worktree reset to {target} ({git(repo, 'rev-parse', '--short', 'HEAD').stdout.strip()})")
    if getattr(args, "prune", False):
        print("[rollback] note: --prune is ignored; collaborator files are always preserved")
    res, _ = apply_remote_changes(ssh_cmd, sdir, cfg, repo)
    if res["status"] == "conflict":
        git(repo, "reset", "--hard", old_head)
        print_conflicts("rollback", res["conflicts"])
        print("[rollback] aborted; local worktree restored to previous commit; live project untouched")
        sys.exit(2)
    if res["status"] == "noop":
        print("[rollback] no Agent-owned changes to rollback; live project untouched")
        return
    applied_items = res.get("applied", [])
    added = [i["path"] for i in applied_items if i.get("action") == "add"]
    updated = [i["path"] for i in applied_items if i.get("action") == "update"]
    deleted = [i["path"] for i in applied_items if i.get("action") == "delete"]
    print(
        f"[rollback] project updated: added={len(added)} "
        f"updated={len(updated)} deleted={len(deleted)}"
    )
    for p in added[:20]:
        print("  restored:", p)
    for p in updated[:20]:
        print("  restored:", p)
    for p in deleted[:20]:
        print("  removed:", p)
    if args.no_verify:
        print("[rollback] skipped live project verification (--no-verify)")
        return
    meta = node_tool(ssh_cmd, ["info", "--project", args.project])["project"]
    summary, log_text = remote_compile(ssh_cmd, meta, "project", None, timeout=args.timeout)
    logs_dir = sdir / "logs"
    logs_dir.mkdir(exist_ok=True)
    (logs_dir / f"rollback-verify-{now_utc()}.log").write_text(log_text)
    print("[rollback-verify] " + json.dumps({k: v for k, v in summary.items() if k != "log_tail"}, ensure_ascii=False))
    if not summary["ok"]:
        for line in summary["errors"][:20]:
            print("  " + line)
        sys.exit(1)


# ---------------------------------------------------------------------------
# cli
# ---------------------------------------------------------------------------
def build_parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--ssh", default=os.environ.get("CAMPUS_LATEX_EDITOR_SSH"), help="SSH command prefix or wrapper script; or set CAMPUS_LATEX_EDITOR_SSH")
    p.add_argument("--project", help="Overleaf project id")
    p.add_argument("--home", help="local workspace root (default ~/.campus-latex-editor)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="list Overleaf projects on the server")

    init = sub.add_parser("init", help="create baseline snapshot + local git workspace")
    init.add_argument("--save-interval-minutes", type=int, default=10)
    init.add_argument("--force", action="store_true")

    sub.add_parser("diagnose", help="read latest compile log and summarize errors")
    sub.add_parser("status", help="show workspace and git status")
    sub.add_parser("stage", help="upload local edits into remote workdir (does not touch Overleaf project)")
    cp = sub.add_parser("compile", help="compile remote workdir or live project")
    cp.add_argument("--from-project", action="store_true", help="fresh export from Overleaf project, then compile")
    cp.add_argument("--timeout", type=int, default=240)
    sub.add_parser("verify", help="fresh export live Overleaf project, compile and verify")
    ver = sub.choices["verify"]
    ver.add_argument("--timeout", type=int, default=240)

    cm = sub.add_parser("commit", help="git commit current edits")
    cm.add_argument("--message", "-m")

    ap = sub.add_parser("apply", help="sync local git worktree to Overleaf project and verify")
    ap.add_argument("--message", "-m")
    ap.add_argument("--prune", action="store_true")
    ap.add_argument("--no-verify", action="store_true")
    ap.add_argument("--timeout", type=int, default=240)

    sub.add_parser("history", help="show git history")
    si = sub.add_parser("set-interval", help="configure periodic git autosave interval")
    si.add_argument("--minutes", type=int, required=True)

    rb = sub.add_parser("rollback", help="restore local/remote project to a git commit/tag")
    rb.add_argument("--to", default="baseline")
    rb.add_argument("--prune", action="store_true")
    rb.add_argument("--no-verify", action="store_true")
    rb.add_argument("--timeout", type=int, default=240)
    return p


def main():
    parser = build_parser()
    args = parser.parse_args()
    ssh_cmd = args.ssh
    if not ssh_cmd:
        eprint("Error: provide --ssh '<ssh command prefix>' or set CAMPUS_LATEX_EDITOR_SSH")
        sys.exit(2)
    script_dir = Path(__file__).resolve().parent
    try:
        if args.cmd == "list":
            cmd_list(ssh_cmd, script_dir)
        elif args.cmd == "init":
            cmd_init(args, ssh_cmd, script_dir)
        elif args.cmd == "diagnose":
            cmd_diagnose(args, ssh_cmd, script_dir)
        elif args.cmd == "stage":
            cmd_stage(args, ssh_cmd, script_dir)
        elif args.cmd == "compile":
            cmd_compile(args, ssh_cmd, script_dir)
        elif args.cmd == "verify":
            cmd_verify(args, ssh_cmd, script_dir)
        elif args.cmd == "commit":
            cmd_commit(args, ssh_cmd, script_dir)
        elif args.cmd == "apply":
            cmd_apply(args, ssh_cmd, script_dir)
        elif args.cmd == "history":
            cmd_history(args, ssh_cmd, script_dir)
        elif args.cmd == "set-interval":
            cmd_set_interval(args, ssh_cmd, script_dir)
        elif args.cmd == "rollback":
            cmd_rollback(args, ssh_cmd, script_dir)
        elif args.cmd == "status":
            cmd_status(args, ssh_cmd, script_dir)
        else:
            parser.print_help()
    except KeyboardInterrupt:
        eprint("interrupted")
        sys.exit(130)
    except Exception as exc:
        eprint(f"Error: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
