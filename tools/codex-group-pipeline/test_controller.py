"""Durable queue tests: all platform effects are a temporary adapter process."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

try:
    import controller
except ModuleNotFoundError:
    controller = None


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


ADAPTER = '''import json, os, time
from pathlib import Path
def step(stage, job, project, workdir):
    log = Path(project["logPath"])
    with log.open("a", encoding="utf-8") as stream:
        stream.write(stage + "\\n")
    if project.get("crashStage") == stage:
        os._exit(43)
    if project.get("sleepStage") == stage:
        time.sleep(30)
    if project.get("failStage") == stage:
        raise RuntimeError("actual review FAIL: source mismatch")
    if project.get("resultFailStage") == stage:
        return {"complete": False, "waiting": True, "reviewStatus": "FAIL", "error": "receipt rejected"}
    if stage == "WAIT_REVIEW" and project.get("waitFor"):
        if not Path(project["waitFor"]).exists():
            return {"complete": False, "waiting": True, "reviewStatus": "PENDING"}
    if stage == "PREPARE":
        return {"complete": True, "requestPath": job.get("requestPath"), "prepared": True}
    if stage == "WRITE":
        Path(project["writePath"]).write_text("committed", encoding="utf-8")
    if stage == "READBACK":
        assert Path(project["writePath"]).read_text(encoding="utf-8") == "committed"
        assert job["_artifacts"]["prepared"]
    return {"complete": True, "lastCompletedStage": stage}
'''


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(controller, "durable controller implementation is missing")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.config_path = self.root / "config.json"
        self.adapter = self.root / "adapter.py"
        self.adapter.write_text(ADAPTER, encoding="utf-8")
        self.source = self.root / "frozen.txt"
        self.source.write_text("tool v1", encoding="utf-8")
        import toolchain
        self.manifest = self.root / "toolchain.json"
        self.assertTrue(toolchain.freeze(self.manifest, [self.source, self.adapter])["eligible"])
        self.project_path = self.root / "projects" / "demo.json"
        self.project = {"project": "demo", "logPath": str(self.root / "calls.log"),
                        "writePath": str(self.root / "written.txt")}
        write_json(self.project_path, self.project)
        self.dependency = self.root / "script.txt"
        self.dependency.write_text("original script", encoding="utf-8")
        self.request = self.root / "request.json"
        write_json(self.request, {"schemaVersion": 1, "fixture": True})
        self.config = {"schemaVersion": 1, "stateDir": str(self.root / "state"),
                       "queueDir": str(self.root / "queue"), "projectsDir": str(self.root / "projects"),
                       "toolchainManifest": str(self.manifest), "pollSeconds": 0.02,
                       "codexExecutable": sys.executable, "adapterPath": str(self.adapter),
                       "pythonExecutable": sys.executable, "stageTimeoutSeconds": 5,
                       "reviewPollSeconds": 0.000001}
        write_json(self.config_path, self.config)
        self.job = {"schemaVersion": 1, "jobId": "job-1", "project": "demo", "group": "1-1",
                    "revision": "r1", "generateVideo": False, "requestPath": str(self.request),
                    "dependencies": [{"path": str(self.dependency),
                                      "sha256": hashlib.sha256(self.dependency.read_bytes()).hexdigest()}],
                    "authorization": {"writeVideoPrompt": True, "generateVideo": False},
                    "target": {"canvasId": "canvas-1", "nodeId": "node-1"}}
        self.job_path = self.root / "job.json"

    def enqueue(self, job=None):
        write_json(self.job_path, job or self.job)
        return controller.Controller(self.config_path).enqueue(self.job_path)

    def state(self, job_id="job-1"):
        return json.loads((self.root / "state" / "jobs" / (job_id + ".json")).read_text(encoding="utf-8"))

    def run_once(self):
        return controller.Controller(self.config_path).run_once()

    def advance_to(self, stage):
        for _ in range(20):
            if self.state()["stage"] == stage:
                return
            self.run_once()
        self.fail("did not reach " + stage + ": " + str(self.state()))

    def calls(self):
        path = self.root / "calls.log"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def test_generate_video_true_is_rejected_without_queue_side_effect(self):
        self.job["generateVideo"] = True
        with self.assertRaises(ValueError):
            self.enqueue()
        self.assertFalse(list((self.root / "queue").glob("*.json")))

    def test_authorization_generation_true_is_rejected(self):
        self.job["authorization"]["generateVideo"] = True
        with self.assertRaises(ValueError):
            self.enqueue()

    def test_unsafe_job_identity_is_rejected(self):
        self.job["jobId"] = "../escape"
        with self.assertRaises(ValueError):
            self.enqueue()

    def test_duplicate_target_is_rejected_while_first_job_active(self):
        self.enqueue()
        duplicate = copy.deepcopy(self.job)
        duplicate["jobId"] = "job-2"
        with self.assertRaises(ValueError):
            self.enqueue(duplicate)
        self.assertFalse((self.root / "queue" / "job-2.json").exists())

    def test_toolchain_drift_blocks_before_any_adapter_call(self):
        self.enqueue()
        self.source.write_text("changed tool", encoding="utf-8")
        self.run_once()
        self.assertEqual("BLOCKED", self.state()["stage"])
        self.assertIn("toolchain", json.dumps(self.state()["error"]).lower())
        self.assertEqual([], self.calls())

    def test_dependency_change_on_resume_blocks_next_external_stage(self):
        self.enqueue()
        self.advance_to("LOCAL_CHECK")
        self.dependency.write_text("altered script", encoding="utf-8")
        self.run_once()
        self.assertEqual("BLOCKED", self.state()["stage"])
        self.assertEqual(["PREPARE"], self.calls())

    def test_queued_job_mutation_is_not_adopted_on_restart(self):
        self.enqueue()
        queued = self.root / "queue" / "job-1.json"
        value = json.loads(queued.read_text(encoding="utf-8"))
        value["revision"] = "r2"
        write_json(queued, value)
        self.run_once()
        self.assertEqual("BLOCKED", self.state()["stage"])
        self.assertEqual([], self.calls())

    def test_project_mutation_is_not_adopted_on_resume(self):
        self.enqueue()
        self.project["logPath"] = str(self.root / "redirected.log")
        write_json(self.project_path, self.project)
        self.run_once()
        self.assertEqual("BLOCKED", self.state()["stage"])
        self.assertEqual([], self.calls())

    def second_project_fixture(self):
        second_adapter = self.root / "other-adapter.py"
        second_adapter.write_text(ADAPTER + '''
_original_step = step
def step(stage, job, project, workdir):
    result = _original_step(stage, job, project, workdir)
    result["adapterIdentity"] = "other-trusted-adapter"
    return result
''', encoding="utf-8")
        import toolchain
        manifest = self.root / "toolchain-other.json"
        self.assertTrue(toolchain.freeze(manifest, [self.source, self.adapter, second_adapter])["eligible"])
        self.config["toolchainManifest"] = str(manifest)
        write_json(self.config_path, self.config)
        project = {"project": "other", "adapterPath": str(second_adapter),
                   "logPath": str(self.root / "other-calls.log"), "writePath": str(self.root / "other-written.txt")}
        write_json(self.root / "projects" / "other.json", project)
        second_job = copy.deepcopy(self.job)
        second_job.update(jobId="job-2", project="other")
        second_job["target"]["nodeId"] = "node-2"
        return second_adapter, second_job

    def test_different_projects_dispatch_their_own_frozen_adapter_and_keep_legacy_fallback(self):
        _, second_job = self.second_project_fixture()
        self.enqueue()
        self.enqueue(second_job)
        self.run_once()
        self.run_once()
        first, second = self.state(), self.state("job-2")
        self.assertEqual("LOCAL_CHECK", first["stage"])
        self.assertEqual("LOCAL_CHECK", second["stage"])
        self.assertNotIn("adapterIdentity", first["artifacts"])
        self.assertIn("adapterIdentity", second["artifacts"], "the project-specific adapter did not execute")
        self.assertEqual("other-trusted-adapter", second["artifacts"]["adapterIdentity"])
        self.assertEqual(["PREPARE"], self.calls())
        self.assertEqual("PREPARE\n", (self.root / "other-calls.log").read_text(encoding="utf-8"))

    def test_unlisted_project_adapter_is_rejected_before_author_or_any_external_stage(self):
        unlisted = self.root / "unlisted.py"
        unlisted.write_text(ADAPTER, encoding="utf-8")
        self.project["adapterPath"] = str(unlisted)
        write_json(self.project_path, self.project)
        task = self.root / "author-task.json"
        write_json(task, {"fixture": True})
        self.job["authorTask"] = str(task)
        with self.assertRaises((ValueError, controller.StageFailure)):
            self.enqueue()
        self.assertFalse(list((self.root / "queue").glob("*.json")))
        self.assertEqual([], self.calls())

    def test_project_adapter_requires_an_absolute_existing_file(self):
        for invalid in ("relative-adapter.py", str(self.root / "missing-adapter.py"), str(self.root)):
            with self.subTest(adapterPath=invalid):
                self.project["adapterPath"] = invalid
                write_json(self.project_path, self.project)
                with self.assertRaises(ValueError):
                    self.enqueue()
        self.assertEqual([], self.calls())

    def test_job_cannot_override_trusted_adapter_even_with_a_valid_frozen_path(self):
        self.job["adapterPath"] = str(self.adapter)
        with self.assertRaises(ValueError):
            self.enqueue()
        self.assertFalse(list((self.root / "queue").glob("*.json")))

    def test_project_adapter_drift_blocks_next_external_stage(self):
        second_adapter, second_job = self.second_project_fixture()
        self.enqueue(second_job)
        self.run_once()
        self.run_once()
        self.assertEqual("LOCAL_CHECK", self.state("job-2")["stage"])
        second_adapter.write_text("raise RuntimeError('altered adapter must not run')", encoding="utf-8")
        self.run_once()
        self.assertEqual("BLOCKED", self.state("job-2")["stage"])
        self.assertEqual("PREPARE\n", (self.root / "other-calls.log").read_text(encoding="utf-8"))

    def test_wait_polling_stays_waiting_without_author_worker(self):
        self.project["waitFor"] = str(self.root / "receipt.ready")
        write_json(self.project_path, self.project)
        self.enqueue()
        self.advance_to("WAIT_REVIEW")
        for _ in range(3):
            self.run_once()
        self.assertEqual("WAIT_REVIEW", self.state()["stage"])
        self.assertEqual(3, self.calls().count("WAIT_REVIEW"))
        self.assertNotIn("AUTHOR", self.calls())
        self.assertFalse((self.root / "written.txt").exists())

    def test_wait_backoff_does_not_block_other_queued_jobs(self):
        self.project["waitFor"] = str(self.root / "receipt.ready")
        write_json(self.project_path, self.project)
        self.config["reviewPollSeconds"] = 30
        write_json(self.config_path, self.config)
        self.enqueue()
        self.advance_to("WAIT_REVIEW")
        self.run_once()
        second = copy.deepcopy(self.job)
        second["jobId"] = "job-2"
        second["target"]["nodeId"] = "node-2"
        self.enqueue(second)
        self.run_once()
        self.run_once()
        self.assertEqual(1, self.calls().count("WAIT_REVIEW"))
        self.assertEqual("LOCAL_CHECK", self.state("job-2")["stage"])
        self.assertIn("nextPollAt", self.state())

    def test_unchanged_waiting_status_is_not_repeated_in_event_log(self):
        self.project["waitFor"] = str(self.root / "receipt.ready")
        write_json(self.project_path, self.project)
        self.enqueue()
        self.advance_to("WAIT_REVIEW")
        for _ in range(3):
            self.run_once()
        events = [json.loads(line) for line in (self.root / "state" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(3, self.calls().count("WAIT_REVIEW"))
        self.assertEqual(1, sum(event["event"] == "waiting" for event in events))

    def test_due_review_poll_checks_changed_dependencies_before_adapter(self):
        self.project["waitFor"] = str(self.root / "receipt.ready")
        write_json(self.project_path, self.project)
        self.enqueue()
        self.advance_to("WAIT_REVIEW")
        self.run_once()
        self.dependency.write_text("modified while waiting", encoding="utf-8")
        self.run_once()
        self.assertEqual("BLOCKED", self.state()["stage"])
        self.assertEqual(1, self.calls().count("WAIT_REVIEW"))

    def test_failed_review_never_reaches_write_and_does_not_retry(self):
        self.project["failStage"] = "WAIT_REVIEW"
        write_json(self.project_path, self.project)
        self.enqueue()
        self.advance_to("WAIT_REVIEW")
        self.run_once()
        self.assertEqual("NEEDS_REPAIR", self.state()["stage"])
        self.assertIn("actual review FAIL", json.dumps(self.state()["error"]))
        for _ in range(3):
            self.run_once()
        self.assertEqual(1, self.calls().count("WAIT_REVIEW"))
        self.assertNotIn("WRITE", self.calls())

    def test_crashed_write_is_blocked_and_never_automatically_retried(self):
        self.project["crashStage"] = "WRITE"
        write_json(self.project_path, self.project)
        self.enqueue()
        self.advance_to("WRITE")
        self.run_once()
        self.assertEqual("BLOCKED", self.state()["stage"])
        self.assertTrue(self.state()["writeResultUnknown"])
        for _ in range(3):
            self.run_once()
        self.assertEqual(1, self.calls().count("WRITE"))
        self.assertNotIn("READBACK", self.calls())

    def test_unknown_write_keeps_target_reserved_for_manual_reconciliation(self):
        self.project["crashStage"] = "WRITE"
        write_json(self.project_path, self.project)
        self.enqueue()
        self.advance_to("WRITE")
        self.run_once()
        replacement = copy.deepcopy(self.job)
        replacement["jobId"] = "job-2"
        with self.assertRaises(ValueError):
            self.enqueue(replacement)

    def reconciliation_fixture(self):
        self.project["crashStage"] = "WRITE"
        write_json(self.project_path, self.project)
        self.enqueue()
        self.advance_to("WRITE")
        self.run_once()
        proof_log = self.root / "pre-dispatch.txt"
        proof_log.write_text("fixture: refused before dispatch", encoding="utf-8")
        comparison = self.root / "read-only-comparison.json"
        write_json(comparison, {"fixture": True, "before": "unchanged", "after": "unchanged"})
        evidence = {"schemaVersion": 1, "jobId": "job-1", "jobSHA256": self.state()["jobSHA256"],
                    "target": self.job["target"], "determination": "no_new_write_dispatched",
                    "reason": "Operator checked the pre-dispatch refusal and unchanged target.",
                    "operator": "Codex", "artifacts": [
                        {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                        for path in (proof_log, comparison)]}
        evidence_path = self.root / "reconciliation.json"
        write_json(evidence_path, evidence)
        return evidence_path, evidence

    def test_explicit_reconciliation_releases_only_unknown_write_reservation(self):
        evidence_path, _ = self.reconciliation_fixture()
        original_error = copy.deepcopy(self.state()["error"])
        entry = str(Path(controller.__file__))
        process = subprocess.run([sys.executable, entry, "--config", str(self.config_path), "reconcile",
                                  "--job-id", "job-1", "--evidence", str(evidence_path)],
                                 capture_output=True, text=True, timeout=10)
        self.assertEqual(0, process.returncode, process.stderr)
        self.assertFalse(json.loads(process.stdout)["writeResultUnknown"])
        state = self.state()
        self.assertEqual("BLOCKED", state["stage"])
        self.assertEqual("WRITE", state["failedStage"])
        self.assertEqual(original_error, state["error"])
        self.assertEqual(hashlib.sha256(evidence_path.read_bytes()).hexdigest(), state["reconciliation"]["evidenceSHA256"])
        self.assertIn("resolvedAt", state["reconciliation"])
        self.run_once()
        self.assertEqual("BLOCKED", self.state()["stage"])
        self.assertEqual(1, self.calls().count("WRITE"))
        replacement = copy.deepcopy(self.job)
        replacement["jobId"] = "job-2"
        self.enqueue(replacement)
        self.assertEqual("NEW", self.state("job-2")["stage"])

    def test_reconciliation_rejects_wrong_target_determination_or_empty_proof(self):
        evidence_path, evidence = self.reconciliation_fixture()
        mutations = [dict(evidence, target={"canvasId": "canvas-1", "nodeId": "different"}),
                     dict(evidence, determination="probably_safe"), dict(evidence, artifacts=[])]
        for value in mutations:
            with self.subTest(value=value):
                write_json(evidence_path, value)
                with self.assertRaises(ValueError):
                    controller.Controller(self.config_path).reconcile("job-1", evidence_path)
                self.assertTrue(self.state()["writeResultUnknown"])
                self.assertNotIn("reconciliation", self.state())

    def test_reconciliation_rejects_changed_or_duplicate_evidence_artifacts(self):
        evidence_path, evidence = self.reconciliation_fixture()
        broken = copy.deepcopy(evidence)
        broken["artifacts"][0]["sha256"] = "0" * 64
        duplicate = copy.deepcopy(evidence)
        duplicate["artifacts"][1] = copy.deepcopy(duplicate["artifacts"][0])
        for value in (broken, duplicate):
            write_json(evidence_path, value)
            with self.assertRaises(ValueError):
                controller.Controller(self.config_path).reconcile("job-1", evidence_path)
        self.assertTrue(self.state()["writeResultUnknown"])

    def test_reconciliation_rejects_mutated_queue_and_non_write_state(self):
        evidence_path, evidence = self.reconciliation_fixture()
        queue_path = self.root / "queue" / "job-1.json"
        original_queue = queue_path.read_bytes()
        queued = json.loads(original_queue)
        queued["revision"] = "changed"
        write_json(queue_path, queued)
        with self.assertRaises(ValueError):
            controller.Controller(self.config_path).reconcile("job-1", evidence_path)
        queue_path.write_bytes(original_queue)
        state = self.state()
        state["failedStage"] = "PREPARE"
        write_json(self.root / "state" / "jobs" / "job-1.json", state)
        with self.assertRaises(ValueError):
            controller.Controller(self.config_path).reconcile("job-1", evidence_path)
        self.assertTrue(self.state()["writeResultUnknown"])

    def test_fail_receipt_cannot_masquerade_as_waiting(self):
        self.project["resultFailStage"] = "WAIT_REVIEW"
        write_json(self.project_path, self.project)
        self.enqueue()
        self.advance_to("WAIT_REVIEW")
        self.run_once()
        self.assertEqual("NEEDS_REPAIR", self.state()["stage"])
        self.assertNotIn("WRITE", self.calls())

    def test_config_change_blocks_even_when_new_adapter_path_is_valid(self):
        self.enqueue()
        self.config["pollSeconds"] = 0.04
        write_json(self.config_path, self.config)
        self.run_once()
        self.assertEqual("BLOCKED", self.state()["stage"])
        self.assertEqual([], self.calls())

    def test_prebuilt_request_change_is_not_adopted(self):
        self.enqueue()
        write_json(self.request, {"schemaVersion": 1, "changed": True})
        self.run_once()
        self.assertEqual("BLOCKED", self.state()["stage"])
        self.assertEqual([], self.calls())

    def test_author_runs_once_then_output_is_bound_before_prepare(self):
        task = self.root / "author-task.json"
        write_json(task, {"fixture": True})
        self.job.pop("requestPath")
        self.job["authorTask"] = str(task)
        self.enqueue()
        original = controller.Controller._child
        author_outputs = []
        def author_boundary(instance, stage, job, project, workdir):
            if stage != "AUTHOR":
                return original(instance, stage, job, project, workdir)
            output = workdir / "draft.json"
            write_json(output, {"storyboard": "draft", "shots": []})
            author_outputs.append(output)
            return {"eligible": True, "outputPath": str(output), "usage": {"input_tokens": 10}}
        with patch.object(controller.Controller, "_child", author_boundary):
            self.advance_to("PREPARE")
            self.assertEqual(1, len(author_outputs))
            self.assertEqual(str(author_outputs[0]), self.state()["artifacts"]["authorOutputPath"])
            write_json(author_outputs[0], {"storyboard": "changed draft", "shots": []})
            self.run_once()
        self.assertEqual("BLOCKED", self.state()["stage"])
        self.assertEqual([], self.calls())

    def test_large_author_output_stays_in_artifact_and_raw_result_not_state_or_next_job(self):
        task = self.root / "author-task.json"
        write_json(task, {"fixture": True})
        self.job.pop("requestPath")
        self.job["authorTask"] = str(task)
        self.enqueue()
        original = controller.Controller._child
        payload = "X" * 500_000
        usage = {"input_tokens": 20, "output_tokens": 10, "reasoning_output_tokens": 3}
        def author_boundary(instance, stage, job, project, workdir):
            if stage != "AUTHOR":
                return original(instance, stage, job, project, workdir)
            output = workdir / "draft.json"
            write_json(output, {"storyboard": payload, "shots": []})
            return {"eligible": True, "outputPath": str(output), "output": {"storyboard": payload, "shots": []},
                    "usage": usage, "sessionId": "actual-session-fixture", "generateVideo": False}
        with patch.object(controller.Controller, "_child", author_boundary):
            self.advance_to("PREPARE")
            self.run_once()
        state = self.state()
        state_path = self.root / "state" / "jobs" / "job-1.json"
        self.assertLess(state_path.stat().st_size, 20_000)
        self.assertNotIn("output", state["artifacts"])
        self.assertNotIn("output", state["artifacts"]["author"])
        next_job = Path(state["lastRunDirectory"]) / "job.json"
        self.assertLess(next_job.stat().st_size, 20_000)
        output = Path(state["artifacts"]["outputPath"])
        self.assertEqual(payload, json.loads(output.read_text(encoding="utf-8"))["storyboard"])
        self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(), state["artifacts"]["outputSHA256"])
        self.assertEqual(output.stat().st_size, state["artifacts"]["outputBytes"])
        self.assertEqual(usage, state["artifacts"]["author"]["usage"])
        self.assertEqual("actual-session-fixture", state["artifacts"]["author"]["sessionId"])
        raw = json.loads(Path(state["artifacts"]["authorResultPath"]).read_text(encoding="utf-8"))
        self.assertEqual(payload, raw["output"]["storyboard"])

    def test_failed_author_large_output_is_preserved_without_bloating_error_state(self):
        task = self.root / "author-task.json"
        write_json(task, {"fixture": True})
        self.job.pop("requestPath")
        self.job["authorTask"] = str(task)
        self.enqueue()
        def failed_author(instance, stage, job, project, workdir):
            self.assertEqual("AUTHOR", stage)
            return {"eligible": False, "output": "X" * 500_000, "errors": ["actual upstream failure"]}
        with patch.object(controller.Controller, "_child", failed_author):
            self.advance_to("AUTHOR")
            self.run_once()
        state = self.state()
        self.assertEqual("NEEDS_REPAIR", state["stage"])
        self.assertLess((self.root / "state" / "jobs" / "job-1.json").stat().st_size, 20_000)
        raw = json.loads(Path(state["error"]["details"]["authorResultPath"]).read_text(encoding="utf-8"))
        self.assertEqual(500_000, len(raw["output"]))

    def test_author_step_child_passes_integer_timeout_to_worker(self):
        task = self.root / "author-task.json"
        write_json(task, {"fixture": True})
        self.job["authorTask"] = str(task)
        write_json(self.job_path, self.job)
        instance = controller.Controller(self.config_path)
        workdir = self.root / "author-child"
        workdir.mkdir()
        result_path = workdir / "result.json"
        def author_boundary(task_path, run_dir, codex_executable, timeout_seconds=900):
            # The actual worker rejects float timeouts before doing any work.
            if type(timeout_seconds) is not int:
                raise ValueError("worker requires an integer timeout")
            self.assertEqual(task, task_path)
            self.assertEqual(900, timeout_seconds)
            return {"eligible": True, "timeoutType": "int", "timeoutSeconds": timeout_seconds}
        arguments = ["_author-step", "--stage", "AUTHOR", "--job", str(self.job_path),
                     "--project", str(self.project_path), "--workdir", str(workdir),
                     "--result", str(result_path), "--adapter", str(self.adapter),
                     "--codex", sys.executable, "--author-timeout", str(instance.author_timeout)]
        with patch("codex_worker.run_author", author_boundary):
            exit_code = controller._child_main(arguments)
        envelope = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual(0, exit_code, envelope)
        self.assertTrue(envelope["ok"])
        self.assertEqual("int", envelope["result"]["timeoutType"])

    def test_fractional_author_timeout_is_rejected_before_enqueue(self):
        self.config["authorTimeoutSeconds"] = 10.5
        write_json(self.config_path, self.config)
        with self.assertRaises(ValueError):
            controller.Controller(self.config_path)

    def test_service_uses_process_lock_and_observes_graceful_stop(self):
        entry = str(Path(controller.__file__))
        options = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
        process = subprocess.Popen([sys.executable, entry, "--config", str(self.config_path), "run"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
        self.addCleanup(lambda: process.kill() if process.poll() is None else None)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if controller.Controller(self.config_path).status()["running"]:
                break
            time.sleep(0.02)
        self.assertTrue(controller.Controller(self.config_path).status()["running"])
        competitor = subprocess.run([sys.executable, entry, "--config", str(self.config_path), "run", "--once"],
                                    capture_output=True, text=True, timeout=5, **options)
        self.assertEqual(2, competitor.returncode)
        controller.Controller(self.config_path).stop()
        self.assertEqual(0, process.wait(timeout=5))
        status = controller.Controller(self.config_path).status()
        self.assertFalse(status["running"])
        self.assertTrue(status["stopRequested"])
        self.assertEqual([], self.calls())

    def test_persisted_inflight_write_is_blocked_after_process_restart(self):
        self.enqueue()
        self.advance_to("WRITE")
        path = self.root / "state" / "jobs" / "job-1.json"
        state = self.state()
        state["inFlight"] = {"stage": "WRITE", "attemptId": "crashed-process"}
        write_json(path, state)
        self.run_once()
        self.assertEqual("BLOCKED", self.state()["stage"])
        self.assertTrue(self.state()["writeResultUnknown"])
        self.assertNotIn("WRITE", self.calls())

    def test_stage_timeout_is_bounded_and_terminal(self):
        self.project["sleepStage"] = "PREPARE"
        write_json(self.project_path, self.project)
        self.config["stageTimeoutSeconds"] = 0.15
        write_json(self.config_path, self.config)
        self.enqueue()
        self.advance_to("PREPARE")
        self.run_once()
        self.assertEqual("NEEDS_REPAIR", self.state()["stage"])
        self.assertIn("timeout", json.dumps(self.state()["error"]).lower())

    def test_completed_job_does_not_rerun_and_new_target_job_can_enqueue(self):
        self.enqueue()
        self.advance_to("DONE")
        before = self.calls()
        self.assertEqual(["PREPARE", "LOCAL_CHECK", "SUBMIT", "WAIT_REVIEW", "ADMISSION", "GATE", "WRITE", "READBACK"], before)
        for _ in range(3):
            self.run_once()
        self.assertEqual(before, self.calls())
        next_job = copy.deepcopy(self.job)
        next_job["jobId"] = "job-2"
        self.enqueue(next_job)
        self.assertEqual("NEW", self.state("job-2")["stage"])

    def test_another_worker_cannot_claim_jobs_while_worker_lock_held(self):
        self.enqueue()
        with controller.WorkerLock(self.root / "state" / "worker.lock"):
            with self.assertRaises(controller.WorkerBusyError):
                self.run_once()
        self.assertEqual("NEW", self.state()["stage"])

    def test_cli_status_and_stop_are_json_and_do_not_execute_adapter(self):
        self.enqueue()
        entry = str(Path(controller.__file__))
        for action in ["status", "stop"]:
            result = subprocess.run([sys.executable, entry, "--config", str(self.config_path), action],
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(0, result.returncode, result.stderr)
            value = json.loads(result.stdout)
            self.assertTrue(isinstance(value, dict))
        self.assertTrue(controller.Controller(self.config_path).status()["stopRequested"])
        self.assertEqual([], self.calls())


if __name__ == "__main__":
    unittest.main()
