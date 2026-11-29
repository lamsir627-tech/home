"""Contract tests: replace only the external Codex process with a local fake."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


MODULE = Path(__file__).with_name("codex_worker.py")
FAKE = r'''
import json, pathlib, sys, time
args = sys.argv[1:]
required = ["exec", "--json", "--ephemeral", "--skip-git-repo-check", "--no-daemon", "read-only"]
if not all(x in args for x in required) or "resume" in args or "fork" in args:
    sys.exit(42)
payload = sys.stdin.read()
if "Do not call tools" not in payload or "COMPLETE HARD RULE" not in payload:
    sys.exit(43)
mode = pathlib.Path(__file__).with_suffix(".mode").read_text()
print(json.dumps({"type":"thread.started","thread_id":"fresh-session-123"}), flush=True)
if mode == "timeout":
    time.sleep(20)
if mode == "tool":
    print(json.dumps({"type":"item.completed","item":{"type":"command_execution","command":"bad"}}))
if mode == "startup-error":
    print(json.dumps({"type":"item.completed","item":{"type":"error","message":"real startup diagnostic"}}))
if mode == "failed":
    print(json.dumps({"type":"turn.failed","error":{"message":"real upstream error"}}))
    print("real stderr", file=sys.stderr)
    sys.exit(7)
if mode == "malformed":
    print("not-json")
if mode == "changed":
    pathlib.Path(__file__).with_suffix(".source").write_text("changed")
if mode != "no-completion":
    print(json.dumps({"type":"turn.completed","usage":{"input_tokens":12,"cached_input_tokens":3,"output_tokens":5}}))
    print(json.dumps({"type":"turn.completed","usage":{"input_tokens":7,"cached_input_tokens":2,"output_tokens":4}}))
if mode == "extended-usage":
    print(json.dumps({"type":"turn.completed","usage":{"input_tokens":1,"cached_input_tokens":0,"output_tokens":2,"reasoning_output_tokens":1,"cache_write_input_tokens":4}}))
final = pathlib.Path(args[args.index("-o")+1])
if mode != "no-final":
    final.write_text(json.dumps({"text":9 if mode == "bad-schema" else "ok"}), encoding="utf-8")
'''


class CodexWorkerTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(MODULE.exists(), "worker implementation is missing")
        spec = importlib.util.spec_from_file_location("codex_worker", MODULE)
        self.worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.worker)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "fake.source"
        self.source.write_text("original source", encoding="utf-8")
        self.rules = self.root / "rules.txt"
        self.rules.write_text("COMPLETE HARD RULE", encoding="utf-8")
        self.fake = self.root / "fake.py"
        self.fake.write_text(FAKE, encoding="utf-8")
        self.fake.with_suffix(".mode").write_text("ok")
        self.proof = self.root / "proof.json"
        self.proof.write_text(json.dumps({"readings":[
            {"path":str(p), "sha256":self.sha(p), "readCompletely":True}
            for p in (self.source, self.rules)
        ]}), encoding="utf-8")
        self.task = {
            "schemaVersion":1,
            "prompt":"Return a tiny local draft.",
            "files":[{"path":str(p), "sha256":self.sha(p), "role":role}
                     for p, role in [(self.source,"source"),(self.rules,"rules")]],
            "firstReadingProof":{"path":str(self.proof),"sha256":self.sha(self.proof)},
            "outputSchema":{"type":"object","properties":{"text":{"type":"string"}},
                            "required":["text"],"additionalProperties":False},
        }
        self.task_path = self.root / "task.json"
        self.run_dir = self.root / "run"
        self.real_popen = subprocess.Popen

    def sha(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def save_task(self):
        self.task_path.write_text(json.dumps(self.task), encoding="utf-8")

    def run_worker(self, mode="ok", timeout=5):
        self.save_task()
        self.fake.with_suffix(".mode").write_text(mode)
        def fake_popen(command, **kwargs):
            return self.real_popen([sys.executable, str(self.fake), *command[1:]], **kwargs)
        with patch.object(self.worker.subprocess, "Popen", side_effect=fake_popen):
            return self.worker.run_author(self.task_path, self.run_dir, Path(sys.executable), timeout)

    def test_bad_hash_rejects_before_process_or_run_directory(self):
        # Removing hash verification would send tampered source to the author.
        self.task["files"][0]["sha256"] = "0" * 64
        self.save_task()
        with patch.object(self.worker.subprocess, "Popen", side_effect=AssertionError("must not launch")):
            with self.assertRaisesRegex(ValueError, "hash"):
                self.worker.run_author(self.task_path, self.run_dir, Path(sys.executable))
        self.assertFalse(self.run_dir.exists())

    def test_missing_complete_source_proof_rejects(self):
        self.proof.write_text('{"readings": []}', encoding="utf-8")
        self.task["firstReadingProof"]["sha256"] = self.sha(self.proof)
        self.save_task()
        with self.assertRaisesRegex(ValueError, "reading"):
            self.worker.run_author(self.task_path, self.run_dir, Path(sys.executable))

    def test_relative_paths_resolve_against_package(self):
        for item in self.task["files"]:
            item["path"] = Path(item["path"]).name
        self.task["firstReadingProof"]["path"] = "proof.json"
        result = self.run_worker()
        self.assertEqual(result["status"], "succeeded")

    def test_duplicate_input_paths_reject(self):
        self.task["files"].append(self.task["files"][0].copy())
        self.save_task()
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.worker.run_author(self.task_path, self.run_dir, Path(sys.executable))

    def test_reused_run_directory_rejects(self):
        self.run_dir.mkdir()
        self.save_task()
        with self.assertRaisesRegex(ValueError, "run"):
            self.worker.run_author(self.task_path, self.run_dir, Path(sys.executable))

    def test_external_schema_reference_rejects(self):
        self.task["outputSchema"] = {"$ref":"https://example.com/evil"}
        self.save_task()
        with self.assertRaisesRegex(ValueError, "schema|Schema|reference"):
            self.worker.run_author(self.task_path, self.run_dir, Path(sys.executable))

    def test_success_records_real_usage_session_and_output_hash(self):
        result = self.run_worker()
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["exitCode"], 0)
        self.assertEqual(result["sessionId"], "fresh-session-123")
        self.assertEqual(result["usage"], {"input_tokens":19,"cached_input_tokens":5,"output_tokens":9})
        self.assertEqual(result["output"]["sha256"], self.sha(Path(result["output"]["path"])))
        self.assertEqual(json.loads((self.run_dir/"result.json").read_text()), result)
        self.assertTrue((self.run_dir/"events.jsonl").is_file())
        self.assertTrue((self.run_dir/"usage.json").is_file())

    def test_nonzero_exit_keeps_actual_error_and_stderr(self):
        result = self.run_worker("failed")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exitCode"], 7)
        self.assertIn("real upstream error", json.dumps(result))
        self.assertIn("real stderr", (self.run_dir/"stderr.log").read_text())

    def test_tool_event_is_failure_even_when_final_is_valid(self):
        result = self.run_worker("tool")
        self.assertEqual(result["status"], "failed")
        self.assertIn("tool", json.dumps(result).lower())

    def test_startup_error_is_preserved_without_claiming_a_tool_call(self):
        result = self.run_worker("startup-error")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["toolEventCount"], 0)
        self.assertIn("real startup diagnostic", json.dumps(result["errors"]))

    def test_additional_actual_usage_fields_are_not_discarded(self):
        result = self.run_worker("extended-usage")
        self.assertEqual(result["usage"], {"input_tokens":20,"cached_input_tokens":5,"output_tokens":11,
                                         "reasoning_output_tokens":1,"cache_write_input_tokens":4})

    def test_malformed_events_fail_without_synthetic_success(self):
        self.assertEqual(self.run_worker("malformed")["status"], "failed")

    def test_missing_completion_or_final_does_not_pass(self):
        for mode in ("no-completion", "no-final"):
            with self.subTest(mode=mode):
                self.run_dir = self.root / mode
                self.assertEqual(self.run_worker(mode)["status"], "failed")

    def test_schema_violation_fails(self):
        self.assertEqual(self.run_worker("bad-schema")["status"], "failed")

    def test_source_mutation_invalidates_author_result(self):
        result = self.run_worker("changed")
        self.assertEqual(result["status"], "failed")
        self.assertIn("changed", json.dumps(result).lower())

    def test_timeout_terminates_process_and_preserves_partial_events(self):
        result = self.run_worker("timeout", timeout=1)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["timedOut"])
        self.assertIn("fresh-session-123", (self.run_dir/"events.jsonl").read_text())

    def test_oversized_input_fails_before_run_directory(self):
        self.source.write_bytes(b"x" * (self.worker.MAX_INPUT_BYTES + 1))
        self.task["files"][0]["sha256"] = self.sha(self.source)
        self.save_task()
        with self.assertRaisesRegex(ValueError, "size|bytes|limit"):
            self.worker.run_author(self.task_path, self.run_dir, Path(sys.executable))
        self.assertFalse(self.run_dir.exists())

    def test_mcp_controls_keep_valid_transport_in_installed_cli(self):
        # Quoted dotted overrides create a second malformed MCP entry in this CLI.
        codex = Path('C:/Program Files/WindowsApps/OpenAI.Codex_26.1120.5083.0_x64__2p2nqsd0c76g0/app/resources/codex.exe')
        if not codex.is_file():
            self.skipTest('installed CLI unavailable')
        home = self.root/'config-home'
        home.mkdir()
        (home/'config.toml').write_text('[mcp_servers.test-server]\ncommand="not-started"\n', encoding='utf-8')
        with patch.dict(os.environ, {'CODEX_HOME':str(home)}):
            controls = self.worker._tool_controls()
            process = subprocess.run([str(codex), *controls, 'features', 'list'],
                                     capture_output=True, timeout=10,
                                     creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        self.assertEqual(process.returncode, 0, process.stderr.decode('utf-8', errors='replace'))


if __name__ == "__main__":
    unittest.main()
