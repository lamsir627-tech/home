"""Single-worker, fail-closed durable controller. No model or platform polling loops.

Only an administrator configured adapter can perform external stages. A stage is
marked in flight before its child starts; an interrupted/unknown result is never
retried automatically. New/repaired inputs require a new immutable job ID.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import uuid

TERMINAL = {"DONE", "BLOCKED", "NEEDS_REPAIR"}
STAGES = ("NEW", "AUTHOR", "PREPARE", "LOCAL_CHECK", "SUBMIT", "WAIT_REVIEW",
          "ADMISSION", "GATE", "WRITE", "READBACK", "DONE")
REPAIR_STAGES = {"AUTHOR", "PREPARE", "LOCAL_CHECK", "WAIT_REVIEW"}


class WorkerBusyError(RuntimeError):
    pass


class StageFailure(RuntimeError):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}


def _utc():
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _sha(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key: " + key)
        result[key] = value
    return result


def _load(path):
    with Path(path).open("r", encoding="utf-8-sig") as stream:
        result = json.load(stream, object_pairs_hook=_unique_pairs)
    if not isinstance(result, dict):
        raise ValueError("JSON object required: " + str(path))
    return result


def _atomic_json(path, value, exclusive=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            # All enqueue writers hold enqueue.lock. Windows rename also refuses
            # replacement; the explicit check gives the same contract on POSIX.
            if path.exists():
                raise FileExistsError(str(path))
            os.rename(temporary, path)
        else:
            os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            Path(temporary).unlink()


def _safe(value):
    """Keep events/status concise; detailed errors remain in the job/run files."""
    if isinstance(value, dict):
        return {key: "[redacted]" if re.search(r"token|password|secret|credential|api.?key", key, re.I)
                else _safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_safe(item) for item in value[:30]]
    if isinstance(value, str):
        value = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[redacted]", value)
        value = re.sub(r"(?i)((?:token|password|secret|api[_-]?key)\s*[=:]\s*)\S+", r"\1[redacted]", value)
        return value[:1200] + ("...[truncated]" if len(value) > 1200 else "")
    return value


class WorkerLock:
    """OS lock ownership expires with the process, not with a stale PID file."""
    def __init__(self, path):
        self.path = Path(path)
        self.stream = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open("a+b")
        try:
            self.stream.seek(0)
            if not self.stream.read(1):
                self.stream.write(b"0")
                self.stream.flush()
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, IOError) as exc:
            self.stream.close()
            self.stream = None
            raise WorkerBusyError("another controller owns " + str(self.path)) from exc
        return self

    def __exit__(self, *_):
        if self.stream:
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
            self.stream.close()
            self.stream = None


def _identity(value, name):
    if (not isinstance(value, str) or not 1 <= len(value) <= 128
            or value in {".", ".."} or not re.fullmatch(r"[\w][\w.\-]*", value, re.UNICODE)):
        raise ValueError("unsafe " + name)
    return value


def _absolute(value, name):
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError(name + " must be an absolute path")
    return Path(value).resolve()


def _positive(value, name, maximum=3600):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= maximum:
        raise ValueError("invalid " + name)
    return float(value)


def _validate_job(job):
    if job.get("schemaVersion") != 1:
        raise ValueError("unsupported job schemaVersion")
    if "adapterPath" in job:
        raise ValueError("adapterPath belongs to trusted project configuration; job overrides are forbidden")
    for name in ("jobId", "project", "group"):
        _identity(job.get(name), name)
    revision = job.get("revision")
    if isinstance(revision, int) and not isinstance(revision, bool):
        if revision < 1:
            raise ValueError("revision must be positive")
    else:
        _identity(revision, "revision")
    auth = job.get("authorization")
    if (job.get("generateVideo") is not False or not isinstance(auth, dict)
            or auth.get("generateVideo") is not False or auth.get("writeVideoPrompt") is not True):
        raise ValueError("explicit prompt-write authorization and generateVideo:false required")
    if not job.get("requestPath") and not job.get("authorTask"):
        raise ValueError("requestPath or authorTask required")
    for name in ("requestPath", "authorTask"):
        if name in job:
            _absolute(job[name], name)
    dependencies = job.get("dependencies")
    if not isinstance(dependencies, list):
        raise ValueError("dependencies must be a list")
    seen = set()
    for item in dependencies:
        if not isinstance(item, dict):
            raise ValueError("invalid dependency")
        path = _absolute(item.get("path"), "dependency.path")
        if not re.fullmatch(r"[0-9a-f]{64}", str(item.get("sha256", ""))):
            raise ValueError("dependency requires a lowercase SHA-256")
        if str(path).casefold() in seen:
            raise ValueError("duplicate dependency path")
        seen.add(str(path).casefold())
    target = job.get("target")
    if target is not None:
        if not isinstance(target, dict):
            raise ValueError("invalid target")
        for key in ("canvasId", "nodeId"):
            _identity(target.get(key), "target." + key)
    if any(key.startswith("_") for key in job):
        raise ValueError("reserved job keys are not permitted")


def _target_key(target):
    return (str(target["canvasId"]), str(target["nodeId"])) if target else None


class Controller:
    def __init__(self, config_path):
        self.config_path = Path(config_path).resolve()
        self.config = _load(self.config_path)
        if self.config.get("schemaVersion") != 1:
            raise ValueError("unsupported config schemaVersion")
        self.paths = {name: _absolute(self.config.get(name), name) for name in (
            "stateDir", "queueDir", "projectsDir", "toolchainManifest", "adapterPath", "pythonExecutable")}
        if not isinstance(self.config.get("codexExecutable"), str) or not self.config["codexExecutable"]:
            raise ValueError("codexExecutable required")
        self.poll_seconds = _positive(self.config.get("pollSeconds", 3), "pollSeconds", 60)
        self.stage_timeout = _positive(self.config.get("stageTimeoutSeconds", 900), "stageTimeoutSeconds")
        author_timeout = _positive(self.config.get("authorTimeoutSeconds", 900), "authorTimeoutSeconds")
        if not author_timeout.is_integer():
            raise ValueError("authorTimeoutSeconds must be an integer number of seconds")
        self.author_timeout = int(author_timeout)
        self.review_timeout = _positive(self.config.get("reviewTimeoutSeconds", min(30, self.stage_timeout)), "reviewTimeoutSeconds")
        self.review_poll_seconds = _positive(self.config.get("reviewPollSeconds", 30), "reviewPollSeconds")
        self.state_dir = self.paths["stateDir"]
        self.jobs_dir = self.state_dir / "jobs"
        self.runs_dir = self.state_dir / "runs"
        self.stop_path = self.state_dir / "STOP"
        self.lock_path = self.state_dir / "worker.lock"
        self.heartbeat_path = self.state_dir / "heartbeat.json"
        for directory in (self.state_dir, self.jobs_dir, self.runs_dir, self.paths["queueDir"]):
            directory.mkdir(parents=True, exist_ok=True)

    def _project(self, job):
        path = self.paths["projectsDir"] / (job["project"] + ".json")
        project = _load(path)
        if project.get("project") != job["project"]:
            raise ValueError("project identity mismatch")
        self._adapter_path(project)
        return path, project

    def _adapter_path(self, project):
        configured = project["adapterPath"] if "adapterPath" in project else str(self.paths["adapterPath"])
        adapter = _absolute(configured, "project.adapterPath")
        if not adapter.is_file():
            raise ValueError("trusted project adapter is missing or not a file: " + str(adapter))
        return adapter

    def _toolchain(self, project=None):
        import toolchain
        result = toolchain.verify(self.paths["toolchainManifest"])
        if not isinstance(result, dict) or result.get("eligible") is not True:
            raise StageFailure("frozen toolchain verification failed", result)
        manifest = _load(self.paths["toolchainManifest"])
        frozen_paths = {str(Path(item["path"]).resolve()).casefold() for item in manifest.get("files", [])}
        adapter = self._adapter_path(project if project is not None else {})
        if str(adapter).casefold() not in frozen_paths:
            raise StageFailure("configured adapter is absent from frozen toolchain")
        return result

    def _state_path(self, job_id):
        return self.jobs_dir / (job_id + ".json")

    def _save(self, state):
        state["updatedAt"] = _utc()
        _atomic_json(self._state_path(state["jobId"]), state)

    def _event(self, name, state=None, **extra):
        value = {"at": _utc(), "event": name, **extra}
        if state:
            value.update({"jobId": state["jobId"], "stage": state["stage"]})
        line = (json.dumps(_safe(value), ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        descriptor = os.open(self.state_dir / "events.jsonl", os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        try:
            os.write(descriptor, line)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _snapshot(self, path, role):
        path = Path(path).resolve()
        return {"path": str(path), "sha256": _sha(path), "role": role}

    def enqueue(self, job_path):
        job = _load(Path(job_path).resolve())
        _validate_job(job)
        project_path, project = self._project(job)
        self._toolchain(project)
        snapshots = [self._snapshot(self.config_path, "config"), self._snapshot(project_path, "project"),
                     self._snapshot(self.paths["toolchainManifest"], "toolchain manifest")]
        for name in ("requestPath", "authorTask"):
            if job.get(name):
                snapshots.append(self._snapshot(job[name], name))
        for item in job["dependencies"]:
            actual = self._snapshot(item["path"], "dependency")
            if actual["sha256"] != item["sha256"]:
                raise ValueError("dependency SHA-256 mismatch: " + item["path"])
            snapshots.append(actual)
        queue_path = self.paths["queueDir"] / (job["jobId"] + ".json")
        state_path = self._state_path(job["jobId"])
        with WorkerLock(self.state_dir / "enqueue.lock"):
            if queue_path.exists() or state_path.exists():
                raise ValueError("jobId is immutable and already exists")
            target = _target_key(job.get("target"))
            if target:
                for path in self.jobs_dir.glob("*.json"):
                    previous = _load(path)
                    reserved = previous.get("stage") not in TERMINAL or previous.get("writeResultUnknown") is True
                    if reserved and _target_key(previous.get("target")) == target:
                        raise ValueError("duplicate active target: " + str(target))
            state = {"schemaVersion": 1, "jobId": job["jobId"], "project": job["project"],
                     "group": job["group"], "revision": job["revision"], "target": job.get("target"),
                     "stage": "NEW", "createdAt": _utc(), "updatedAt": _utc(), "artifacts": {},
                     "snapshots": snapshots, "queuePath": str(queue_path), "inFlight": None,
                     "configPath": str(self.config_path), "attempts": 0}
            # Persist the manifest bytes first under a private temporary filename;
            # publish state and queue only after all validation has succeeded.
            descriptor, temporary = tempfile.mkstemp(prefix=".enqueue-", suffix=".tmp", dir=self.paths["queueDir"])
            os.close(descriptor)
            temporary = Path(temporary)
            try:
                _atomic_json(temporary, job)
                state["jobSHA256"] = _sha(temporary)
                _atomic_json(state_path, state, exclusive=True)
                os.rename(temporary, queue_path)
            except BaseException:
                if not queue_path.exists():
                    with contextlib.suppress(FileNotFoundError):
                        state_path.unlink()
                raise
            finally:
                with contextlib.suppress(FileNotFoundError):
                    temporary.unlink()
            self._event("enqueued", state)
        return {"jobId": job["jobId"], "stage": "NEW", "queuePath": str(queue_path), "jobSHA256": state["jobSHA256"]}

    def _bound_inputs(self, state):
        queue_path = Path(state["queuePath"])
        expected = self.paths["queueDir"] / (state["jobId"] + ".json")
        if queue_path.resolve() != expected.resolve() or _sha(queue_path) != state["jobSHA256"]:
            raise StageFailure("immutable queued job changed")
        job = _load(queue_path)
        _validate_job(job)
        if str(self.config_path) != state["configPath"]:
            raise StageFailure("bound config path changed")
        for item in state["snapshots"]:
            if _sha(item["path"]) != item["sha256"]:
                raise StageFailure(item["role"] + " changed: " + item["path"])
        project_path, project = self._project(job)
        if not any(item["role"] == "project" and Path(item["path"]) == project_path.resolve()
                   for item in state["snapshots"]):
            raise StageFailure("project path changed")
        self._toolchain(project)
        return job, project

    def _fail(self, state, stage, exc, *, uncertain=False, force_block=False):
        state["failedStage"] = stage
        state["stage"] = "BLOCKED" if force_block or stage not in REPAIR_STAGES else "NEEDS_REPAIR"
        state["error"] = {"type": type(exc).__name__, "message": str(exc),
                          "details": getattr(exc, "details", {}), "at": _utc()}
        if uncertain or stage == "WRITE":
            state["writeResultUnknown"] = True
        state["inFlight"] = None
        self._save(state)
        self._event("failed", state, failedStage=stage, error=state["error"])

    def _heartbeat(self, running):
        _atomic_json(self.heartbeat_path, {"schemaVersion": 1, "pid": os.getpid(),
                     "running": running, "updatedAt": _utc(), "configPath": str(self.config_path)})

    def _kill_tree(self, process):
        if os.name == "nt":
            with contextlib.suppress(Exception):
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)

    def _child(self, stage, job, project, workdir):
        job_path, project_path, result_path = (workdir / name for name in ("job.json", "project.json", "result.json"))
        _atomic_json(job_path, job)
        _atomic_json(project_path, project)
        command = [str(self.paths["pythonExecutable"]), "-X", "utf8", "-B", str(Path(__file__).resolve()),
                   "_author-step" if stage == "AUTHOR" else "_adapter-step", "--stage", stage,
                   "--job", str(job_path), "--project", str(project_path), "--workdir", str(workdir),
                   "--result", str(result_path), "--adapter", str(self._adapter_path(project))]
        if stage == "AUTHOR":
            command += ["--codex", self.config["codexExecutable"], "--author-timeout", str(self.author_timeout)]
        timeout = self.author_timeout + 20 if stage == "AUTHOR" else (self.review_timeout if stage == "WAIT_REVIEW" else self.stage_timeout)
        options = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)} if os.name == "nt" else {"start_new_session": True}
        with (workdir / "stdout.txt").open("wb") as stdout, (workdir / "stderr.txt").open("wb") as stderr:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                       shell=False, cwd=Path(__file__).parent, **options)
            try:
                return_code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self._kill_tree(process)
                raise StageFailure("stage timeout", {"stage": stage, "timeoutSeconds": timeout,
                                                       "runDirectory": str(workdir)})
        if not result_path.exists():
            raise StageFailure("stage exited without durable result", {"returnCode": return_code, "runDirectory": str(workdir)})
        envelope = _load(result_path)
        if return_code or envelope.get("ok") is not True:
            raise StageFailure("stage failed: " + str(envelope.get("error", {}).get("message", return_code)), envelope)
        result = envelope.get("result")
        if not isinstance(result, dict):
            raise StageFailure("adapter result must be an object", envelope)
        return result

    def _process(self, state):
        stage = state.get("stage")
        if stage in TERMINAL:
            return
        if state.get("inFlight"):
            interrupted = state["inFlight"].get("stage", stage)
            self._fail(state, interrupted, StageFailure("interrupted stage has an unknown result; manual reconciliation required",
                       state["inFlight"]), uncertain=interrupted == "WRITE", force_block=True)
            return
        try:
            if stage not in STAGES:
                raise StageFailure("unknown persistent stage")
            if stage == "WAIT_REVIEW" and state.get("nextPollAt"):
                due = dt.datetime.fromisoformat(state["nextPollAt"].replace("Z", "+00:00"))
                if dt.datetime.now(dt.timezone.utc) < due:
                    return
            job, project = self._bound_inputs(state)
        except Exception as exc:
            self._fail(state, stage or "UNKNOWN", exc, force_block=True)
            return
        if stage == "NEW":
            state["stage"] = "AUTHOR" if job.get("authorTask") else "PREPARE"
            self._save(state)
            self._event("advanced", state, previousStage="NEW")
            return
        workdir = self.runs_dir / state["jobId"] / (f"{state['attempts'] + 1:04d}-{stage}-{uuid.uuid4().hex}")
        workdir.mkdir(parents=True, exist_ok=False)
        state["attempts"] += 1
        state["inFlight"] = {"stage": stage, "attemptId": workdir.name, "runDirectory": str(workdir), "startedAt": _utc()}
        self._save(state)
        if stage != "WAIT_REVIEW" or not state.get("waitingFingerprint"):
            self._event("stage_started", state, runDirectory=str(workdir))
        try:
            enriched = dict(job, _artifacts=state["artifacts"])
            result = self._child(stage, enriched, project, workdir)
            if stage == "AUTHOR":
                # Preserve the complete response before either success or failure
                # stores metadata. A draft body belongs in these files only.
                author_result_path = workdir / "author-result.json"
                _atomic_json(author_result_path, result, exclusive=True)
                result = {key: value for key, value in result.items() if key != "output"}
                result["authorResultPath"] = str(author_result_path)
            if result.get("generateVideo") is True:
                raise StageFailure("adapter attempted to enable video generation", result)
            if stage == "WAIT_REVIEW" and str(result.get("reviewStatus", "")).upper() in {
                    "FAIL", "MISSING_EVIDENCE", "NEEDS_EVIDENCE", "ERROR", "REJECTED"}:
                raise StageFailure("review is not eligible", result)
            if stage == "AUTHOR":
                if result.get("eligible") is not True or not result.get("outputPath"):
                    raise StageFailure("author output is ineligible", result)
                output = self._snapshot(result["outputPath"], "author output")
                state["snapshots"].append(output)
                metadata = dict(result)
                metadata.update({"outputSHA256": output["sha256"],
                                 "outputBytes": Path(result["outputPath"]).stat().st_size})
                state["artifacts"]["author"] = metadata
                state["artifacts"]["authorOutputPath"] = result["outputPath"]
                result = dict(metadata, complete=True)
            waiting = stage == "WAIT_REVIEW" and result.get("complete") is False and result.get("waiting") is True
            if not waiting and (result.get("complete") is not True or result.get("eligible") is False):
                raise StageFailure("stage did not complete", result)
            state["artifacts"].update({key: value for key, value in result.items() if key not in {"complete", "waiting"}})
            state["lastRunDirectory"] = str(workdir)
            state["inFlight"] = None
            changed_wait = False
            if waiting:
                state["waitingSince"] = state.get("waitingSince", _utc())
                state["lastPollAt"] = _utc()
                state["nextPollAt"] = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(
                    seconds=self.review_poll_seconds)).isoformat().replace("+00:00", "Z")
                fingerprint = hashlib.sha256(json.dumps(result, sort_keys=True, ensure_ascii=False,
                    allow_nan=False).encode("utf-8")).hexdigest()
                changed_wait = state.get("waitingFingerprint") != fingerprint
                state["waitingFingerprint"] = fingerprint
            else:
                state.pop("waitingSince", None)
                state.pop("nextPollAt", None)
                state.pop("waitingFingerprint", None)
                state["stage"] = STAGES[STAGES.index(stage) + 1]
                if state["stage"] == "DONE":
                    state["completedAt"] = _utc()
            self._save(state)
            if not waiting or changed_wait:
                self._event("waiting" if waiting else "advanced", state, previousStage=stage)
        except Exception as exc:
            self._fail(state, stage, exc)

    def _tick(self):
        self._heartbeat(True)
        for path in sorted(self.jobs_dir.glob("*.json")):
            if self.stop_path.exists():
                break
            state = _load(path)
            self._process(state)
            self._heartbeat(True)

    def run_once(self):
        with WorkerLock(self.lock_path):
            self.stop_path.unlink(missing_ok=True)
            try:
                self._tick()
            finally:
                self._heartbeat(False)
        return self.status()

    def run(self):
        with WorkerLock(self.lock_path):
            self.stop_path.unlink(missing_ok=True)
            try:
                while not self.stop_path.exists():
                    self._tick()
                    # Sleep in small pieces so a stop request is observed promptly.
                    deadline = time.monotonic() + self.poll_seconds
                    while not self.stop_path.exists() and time.monotonic() < deadline:
                        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
            except KeyboardInterrupt:
                self.stop()
            finally:
                self._heartbeat(False)
        return self.status()

    def stop(self):
        _atomic_json(self.stop_path, {"requestedAt": _utc()})
        return {"stopRequested": True, "marker": str(self.stop_path)}

    def reconcile(self, job_id, evidence_path):
        """Release an unknown-write reservation from explicit operator evidence.

        This never resumes a failed stage, changes its outcome, or creates an
        approval. The terminal job remains blocked with its original error.
        Old-job toolchain/config snapshots may differ after a deployment; only
        the original queued job and the specific reconciliation proof bind this
        administrative action.
        """
        _identity(job_id, "jobId")
        evidence_path = _absolute(str(evidence_path), "evidence")
        with WorkerLock(self.state_dir / "enqueue.lock"):
            state = _load(self._state_path(job_id))
            if (state.get("jobId") != job_id or state.get("stage") != "BLOCKED"
                    or state.get("failedStage") != "WRITE" or state.get("writeResultUnknown") is not True
                    or state.get("inFlight")):
                raise ValueError("reconciliation requires a blocked WRITE with an unresolved unknown result")
            queue_path = self.paths["queueDir"] / (job_id + ".json")
            if (Path(state["queuePath"]).resolve() != queue_path.resolve()
                    or _sha(queue_path) != state["jobSHA256"]):
                raise ValueError("immutable queued job changed; reservation remains unresolved")
            queued = _load(queue_path)
            _validate_job(queued)
            if queued["jobId"] != job_id or queued.get("target") != state.get("target"):
                raise ValueError("queued identity or target differs from blocked state")
            evidence_sha = _sha(evidence_path)
            evidence = _load(evidence_path)
            if (evidence.get("schemaVersion") != 1 or evidence.get("jobId") != job_id
                    or evidence.get("jobSHA256") != state["jobSHA256"]
                    or not state.get("target") or evidence.get("target") != state["target"]):
                raise ValueError("reconciliation evidence does not bind this exact queued job and target")
            if evidence.get("determination") != "no_new_write_dispatched":
                raise ValueError("only explicit no_new_write_dispatched reconciliation is supported")
            if (evidence.get("operator") != "Codex" or not isinstance(evidence.get("reason"), str)
                    or not evidence["reason"].strip()):
                raise ValueError("explicit Codex operator and nonempty reason required")
            artifacts = evidence.get("artifacts")
            if not isinstance(artifacts, list) or len(artifacts) < 2:
                raise ValueError("at least two independently identified evidence files required")
            seen = set()
            for artifact in artifacts:
                if not isinstance(artifact, dict):
                    raise ValueError("invalid evidence artifact")
                path = _absolute(artifact.get("path"), "evidence artifact path")
                identity = str(path).casefold()
                digest = artifact.get("sha256")
                if identity in seen:
                    raise ValueError("duplicate evidence artifact")
                seen.add(identity)
                if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                        or _sha(path) != digest):
                    raise ValueError("evidence artifact missing, changed, or incorrectly hashed: " + str(path))
            if _sha(evidence_path) != evidence_sha or _sha(queue_path) != state["jobSHA256"]:
                raise ValueError("job or evidence changed during reconciliation")
            state["reconciliation"] = {"evidencePath": str(evidence_path), "evidenceSHA256": evidence_sha,
                "determination": evidence["determination"], "operator": evidence["operator"], "resolvedAt": _utc()}
            state["writeResultUnknown"] = False
            self._save(state)
            self._event("reconciled", state, reconciliation=state["reconciliation"])
            return {"jobId": job_id, "stage": state["stage"], "writeResultUnknown": False,
                    "reconciliation": state["reconciliation"]}

    def status(self):
        running = False
        try:
            with WorkerLock(self.lock_path):
                pass
        except WorkerBusyError:
            running = True
        heartbeat = _load(self.heartbeat_path) if self.heartbeat_path.exists() else None
        jobs = []
        for path in sorted(self.jobs_dir.glob("*.json")):
            try:
                value = _load(path)
                jobs.append(_safe({key: value[key] for key in ("jobId", "project", "group", "revision", "stage",
                    "failedStage", "error", "inFlight", "updatedAt", "completedAt", "writeResultUnknown",
                    "nextPollAt", "lastPollAt", "reconciliation") if key in value}))
            except Exception as exc:
                jobs.append({"statePath": str(path), "stage": "BLOCKED", "error": _safe(str(exc))})
        return {"schemaVersion": 1, "running": running, "heartbeat": heartbeat,
                "stopRequested": self.stop_path.exists(), "jobs": jobs}


def _child_main(arguments):
    parser = argparse.ArgumentParser()
    for name in ("stage", "job", "project", "workdir", "result", "adapter"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--codex")
    parser.add_argument("--author-timeout", type=int, default=900)
    args = parser.parse_args(arguments[1:])
    try:
        job, project, workdir = _load(args.job), _load(args.project), Path(args.workdir)
        if arguments[0] == "_author-step":
            import codex_worker
            result = codex_worker.run_author(Path(job["authorTask"]), workdir / "author", args.codex,
                                             timeout_seconds=args.author_timeout)
        else:
            spec = importlib.util.spec_from_file_location("pipeline_project_adapter", args.adapter)
            if spec is None or spec.loader is None:
                raise RuntimeError("cannot load trusted adapter")
            sys.path.insert(0, str(Path(args.adapter).parent))
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            result = module.step(args.stage, job, project, workdir)
        _atomic_json(args.result, {"ok": True, "result": result})
        return 0
    except BaseException as exc:
        error = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()}
        _atomic_json(args.result, {"ok": False, "error": error})
        return 1


def main(arguments=None):
    arguments = list(sys.argv[1:] if arguments is None else arguments)
    if arguments and arguments[0] in {"_adapter-step", "_author-step"}:
        return _child_main(arguments)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    enqueue = commands.add_parser("enqueue")
    enqueue.add_argument("--job", required=True)
    run = commands.add_parser("run")
    run.add_argument("--once", action="store_true")
    commands.add_parser("status")
    commands.add_parser("stop")
    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("--job-id", required=True)
    reconcile.add_argument("--evidence", required=True)
    args = parser.parse_args(arguments)
    try:
        controller = Controller(args.config)
        if args.command == "enqueue":
            result = controller.enqueue(args.job)
        elif args.command == "run":
            result = controller.run_once() if args.once else controller.run()
        elif args.command == "reconcile":
            result = controller.reconcile(args.job_id, args.evidence)
        else:
            result = getattr(controller, args.command)()
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    except Exception as exc:
        print(json.dumps({"eligible": False, "error": _safe({"type": type(exc).__name__, "message": str(exc),
                          "details": getattr(exc, "details", {})})}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
