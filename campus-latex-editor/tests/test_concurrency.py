#!/usr/bin/env python3
"""Concurrency safety tests for Campus LaTeX Editor apply/rollback planning."""

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "campus_latex_editor.py"
spec = importlib.util.spec_from_file_location("campus_latex_editor", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def local_entry(text: str) -> dict:
    data = text.encode("utf-8")
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "git": mod.git_blob_sha1_bytes(data),
    }


def remote_doc(text: str) -> dict:
    return {"type": "doc", "hash": hashlib.sha256(text.encode("utf-8")).hexdigest()}


def applied_entry(local: dict, remote: dict) -> dict:
    return {
        "type": remote["type"],
        "remote_hash": remote["hash"],
        "sha256": local["sha256"],
        "git": local["git"],
    }


def remote_manifest(*items):
    return [{"path": p, **r} for p, r in items]


class ConcurrencyPlanTests(unittest.TestCase):
    def setUp(self):
        self.a0 = "alpha original\n"
        self.b0 = "beta original\n"
        self.a1 = "alpha agent edit\n"
        self.b1 = "beta agent edit\n"
        self.teacher_a = "alpha teacher edit\n"

    def test_agent_edit_other_file_does_not_overwrite_teacher_edit(self):
        applied = {
            "A.tex": applied_entry(local_entry(self.a0), remote_doc(self.a0)),
            "B.tex": applied_entry(local_entry(self.b0), remote_doc(self.b0)),
        }
        local = {"A.tex": local_entry(self.a0), "B.tex": local_entry(self.b1)}
        remote = remote_manifest(
            ("A.tex", remote_doc(self.teacher_a)),
            ("B.tex", remote_doc(self.b0)),
        )
        ops, conflicts = mod.build_apply_plan(local, applied, remote)
        self.assertEqual(conflicts, [])
        self.assertEqual([o["path"] for o in ops], ["B.tex"])
        self.assertEqual(ops[0]["action"], "update")

    def test_same_file_teacher_and_agent_edit_conflicts(self):
        applied = {"A.tex": applied_entry(local_entry(self.a0), remote_doc(self.a0))}
        local = {"A.tex": local_entry(self.a1)}
        remote = remote_manifest(("A.tex", remote_doc(self.teacher_a)))
        ops, conflicts = mod.build_apply_plan(local, applied, remote)
        self.assertTrue(conflicts)
        self.assertEqual(conflicts[0]["path"], "A.tex")
        self.assertEqual(conflicts[0]["reason"], "remote_changed")
        self.assertNotIn("A.tex", [o["path"] for o in ops])

    def test_teacher_added_file_is_preserved_on_apply_and_rollback(self):
        applied = {"A.tex": applied_entry(local_entry(self.a0), remote_doc(self.a0))}
        local = {
            "A.tex": local_entry(self.a0),
            "agent_new.tex": local_entry("agent addition\n"),
        }
        remote = remote_manifest(
            ("A.tex", remote_doc(self.a0)),
            ("teacher_new.tex", remote_doc("teacher addition\n")),
        )
        ops, conflicts = mod.build_apply_plan(local, applied, remote)
        self.assertEqual(conflicts, [])
        self.assertEqual([(o["action"], o["path"]) for o in ops], [("add", "agent_new.tex")])
        self.assertNotIn("teacher_new.tex", [o["path"] for o in ops])

        # Simulate successful apply result for agent_new only.
        applied_after = mod.update_applied_manifest(
            applied,
            local,
            [
                {
                    "path": "agent_new.tex",
                    "action": "add",
                    "type": "doc",
                    "hash": local["agent_new.tex"]["sha256"],
                }
            ],
        )
        self.assertIn("agent_new.tex", applied_after)
        self.assertNotIn("teacher_new.tex", applied_after)

        # Rollback local tree to baseline: only agent-owned addition is removed.
        baseline_local = {"A.tex": local_entry(self.a0)}
        remote_after = remote_manifest(
            ("A.tex", remote_doc(self.a0)),
            ("agent_new.tex", remote_doc("agent addition\n")),
            ("teacher_new.tex", remote_doc("teacher addition\n")),
        )
        ops2, conflicts2 = mod.build_apply_plan(baseline_local, applied_after, remote_after)
        self.assertEqual(conflicts2, [])
        self.assertEqual([(o["action"], o["path"]) for o in ops2], [("delete", "agent_new.tex")])

    def test_teacher_modified_file_blocks_agent_delete(self):
        applied = {"A.tex": applied_entry(local_entry(self.a0), remote_doc(self.a0))}
        local = {}
        remote = remote_manifest(("A.tex", remote_doc(self.teacher_a)))
        ops, conflicts = mod.build_apply_plan(local, applied, remote)
        self.assertEqual(conflicts[0]["path"], "A.tex")
        self.assertEqual(conflicts[0]["reason"], "remote_changed")
        self.assertEqual(ops, [])

    def test_add_collision_with_teacher_new_file_conflicts(self):
        applied = {}
        local = {"same.tex": local_entry("agent version\n")}
        remote = remote_manifest(("same.tex", remote_doc("teacher version\n")))
        ops, conflicts = mod.build_apply_plan(local, applied, remote)
        self.assertEqual(conflicts[0]["reason"], "remote_exists")
        self.assertEqual(ops, [])

    def test_unchanged_agent_file_with_teacher_edit_is_not_touched(self):
        applied = {"A.tex": applied_entry(local_entry(self.a0), remote_doc(self.a0))}
        local = {"A.tex": local_entry(self.a0)}  # Agent did not change it.
        remote = remote_manifest(("A.tex", remote_doc(self.teacher_a)))
        ops, conflicts = mod.build_apply_plan(local, applied, remote)
        self.assertEqual(conflicts, [])
        self.assertEqual(ops, [])


class ApplyFlowConflictTests(unittest.TestCase):
    def _setup_workspace(self, tmp: Path, local_text: str, baseline_text: str):
        sdir = tmp / "state"
        repo = sdir / "repo"
        repo.mkdir(parents=True)
        (repo / "A.tex").write_text(local_text)
        applied = {
            "A.tex": applied_entry(local_entry(baseline_text), remote_doc(baseline_text)),
        }
        mod.save_json(sdir / "applied.json", applied)
        cfg = {"project_id": "proj", "remote_workdir": "/tmp/remote-work"}
        return sdir, repo, cfg, applied

    def test_conflict_aborts_before_any_remote_write_or_stage(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir, repo, cfg, _ = self._setup_workspace(tmp, "agent edit\n", "base\n")
            calls = []

            def fake_node_tool(ssh_cmd, args, timeout=180):
                calls.append(list(args))
                if args[0] == "lease-acquire":
                    return {"ok": True, "status": "acquired", "lease": {"owner": "self"}}
                if args[0] == "lease-release":
                    return {"ok": True, "status": "released"}
                if args[0] == "manifest":
                    return {
                        "ok": True,
                        "manifest": [
                            {"path": "A.tex", **remote_doc("teacher edit\n")},
                        ],
                    }
                raise AssertionError("apply-plan must not be called on preflight conflict")

            with mock.patch.object(mod, "node_tool", side_effect=fake_node_tool), mock.patch.object(
                mod, "remote_stage_changes"
            ) as fake_stage, mock.patch.object(mod, "upload_file") as fake_upload:
                before_applied = (sdir / "applied.json").read_text()
                res, _ = mod.apply_remote_changes("ssh", sdir, cfg, repo)
            self.assertEqual(res["status"], "conflict")
            self.assertEqual(res["applied"], [])
            fake_stage.assert_not_called()
            fake_upload.assert_not_called()
            self.assertFalse(any(c[0] == "apply-plan" for c in calls))
            self.assertEqual([c[0] for c in calls].count("lease-acquire"), 1)
            self.assertEqual([c[0] for c in calls].count("lease-release"), 1)
            self.assertEqual((sdir / "applied.json").read_text(), before_applied)

    def test_agent_lease_busy_aborts_before_manifest_or_stage(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir, repo, cfg, _ = self._setup_workspace(tmp, "agent edit\n", "base\n")
            calls = []

            def fake_node_tool(ssh_cmd, args, timeout=180):
                calls.append(list(args))
                if args[0] == "lease-acquire":
                    return {
                        "ok": True,
                        "status": "busy",
                        "holder": {"owner": "other-agent", "expires_at_ms": 123456},
                    }
                raise AssertionError("no other remote calls expected while lease is busy")

            with mock.patch.object(mod, "node_tool", side_effect=fake_node_tool), mock.patch.object(
                mod, "remote_stage_changes"
            ) as fake_stage, mock.patch.object(mod, "upload_file") as fake_upload:
                before_applied = (sdir / "applied.json").read_text()
                res, _ = mod.apply_remote_changes("ssh", sdir, cfg, repo)
            self.assertEqual(res["status"], "conflict")
            self.assertEqual(res["conflicts"][0]["reason"], "agent_lease_busy")
            self.assertEqual(res["conflicts"][0]["path"], "<agent-lease>")
            self.assertEqual([c[0] for c in calls], ["lease-acquire"])
            fake_stage.assert_not_called()
            fake_upload.assert_not_called()
            self.assertEqual((sdir / "applied.json").read_text(), before_applied)

    def test_successful_apply_updates_only_touched_entry(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # local changes B only; A stays baseline even though teacher changed A.
            sdir, repo, cfg, applied = self._setup_workspace(tmp, "base\n", "base\n")
            (repo / "B.tex").write_text("agent B\n")
            applied["B.tex"] = applied_entry(local_entry("base B\n"), remote_doc("base B\n"))
            mod.save_json(sdir / "applied.json", applied)
            node_calls = []

            def fake_node_tool(ssh_cmd, args, timeout=180):
                node_calls.append(list(args))
                if args[0] == "lease-acquire":
                    return {"ok": True, "status": "acquired", "lease": {"owner": "self"}}
                if args[0] == "lease-release":
                    return {"ok": True, "status": "released"}
                if args[0] == "manifest":
                    return {
                        "ok": True,
                        "manifest": [
                            {"path": "A.tex", **remote_doc("teacher A\n")},
                            {"path": "B.tex", **remote_doc("base B\n")},
                        ],
                    }
                if args[0] == "apply-plan":
                    return {
                        "ok": True,
                        "status": "applied",
                        "conflicts": [],
                        "applied": [
                            {
                                "path": "B.tex",
                                "action": "update",
                                "type": "doc",
                                "hash": local_entry("agent B\n")["sha256"],
                            }
                        ],
                    }
                raise AssertionError("unexpected node call: " + repr(args))

            with mock.patch.object(mod, "node_tool", side_effect=fake_node_tool), mock.patch.object(
                mod, "remote_stage_changes", return_value={}
            ), mock.patch.object(mod, "upload_file"), mock.patch.object(mod, "run_remote"):
                res, _ = mod.apply_remote_changes("ssh", sdir, cfg, repo)
            self.assertEqual(res["status"], "applied")
            self.assertEqual([i["path"] for i in res["applied"]], ["B.tex"])
            saved = json.loads((sdir / "applied.json").read_text())
            # A's expected baseline hash is preserved, not replaced by teacher's live version.
            self.assertEqual(saved["A.tex"]["remote_hash"], remote_doc("base\n")["hash"])
            self.assertEqual(saved["B.tex"]["remote_hash"], local_entry("agent B\n")["sha256"])
            self.assertIn("apply-plan", [c[0] for c in node_calls])
            self.assertEqual([c[0] for c in node_calls].count("lease-acquire"), 1)
            self.assertEqual([c[0] for c in node_calls].count("lease-release"), 1)
            apply_call = next(c for c in node_calls if c[0] == "apply-plan")
            self.assertIn("--owner", apply_call)


if __name__ == "__main__":
    unittest.main()
