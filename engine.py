"""One disposable Linux container per GPT sample. There is no rollout executor."""

import hashlib
import json
import math
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
from functools import lru_cache
from pathlib import Path
from threading import RLock

from monitor import ROOT, ProbeError, StopMonitoring
from passive import passive

MODELTRACE_COMMIT = "9dfc8ae9e6a162b5a7f27e088bf7db7e2ecca6ab"
CLI_VERSION = "codex-cli 0.177.3"
IMAGE = "modeltrace-gpt:0.2.0"


def profile_root():
    # MT_HOME selects the history database, never the authentication identity.
    root = Path.home() / ".modeltrace-monitor"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if (
        root.is_symlink()
        or getattr(root, "is_junction", lambda: False)()
        or (os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & 0o022))
    ):
        raise StopMonitoring("Unsafe Monitor profile directory")
    return root


def user_identity():
    return os.getlogin() if os.name == "nt" else str(os.geteuid())


def login_volume(*, create=False):
    """Resolve under the per-user lock. Only an explicit login can initialize it."""
    root = profile_root()
    path = root / "login-id-v2"
    try:
        if create:
            try:
                with os.fdopen(
                    os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
                ) as stream:
                    stream.write(secrets.token_hex(16).encode("ascii"))
            except FileExistsError:
                pass
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size != 32
            or (
                os.name != "nt"
                and (info.st_uid != os.geteuid() or info.st_mode & 0o077)
            )
        ):
            raise StopMonitoring("Invalid or shared Monitor login ID")
        token = path.read_bytes()
    except FileNotFoundError:
        raise StopMonitoring(
            "No private Monitor login. Run modeltrace login."
        ) from None
    except OSError:
        raise StopMonitoring("Cannot access private Monitor login ID") from None
    if not re.fullmatch(rb"[0-9a-f]{32}", token):
        raise StopMonitoring("Invalid Monitor login ID")
    user = user_identity()
    scope = json.dumps([user, os.path.normcase(str(root.resolve()))]).encode()
    return "modeltrace-gpt-v2-" + hashlib.sha256(scope + token).hexdigest()[:32]


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], **kwargs)


def build():
    # Never send the project tree or local test records to the Docker daemon.
    docker("build", "-t", IMAGE, str(ROOT / "probe"), check=True)


def image_id():
    result = docker(
        "image",
        "inspect",
        "--format",
        "{{.Id}}",
        IMAGE,
        capture_output=True,
        timeout=20,
    )
    ref = result.stdout.decode().strip()
    if result.returncode or not re.fullmatch(r"sha256:[0-9a-f]{64}", ref):
        raise StopMonitoring("Monitor image missing. Run the build command first.")
    return ref


class Probe:
    def __init__(self, image, effort):
        self.image = image
        self.effort = effort
        self.control = None
        self._vault = None

    def preflight(self, names):
        result = self.container("metadata", self.effort, *names).strip()
        if result != "ready":
            allowed = {
                "login_required",
                "model_unavailable",
                "priority_default",
                "effort_unavailable",
                "rate_limit",
                "quota_unknown",
            }
            raise StopMonitoring(
                result if result in allowed else "metadata_unavailable"
            )

    def _interrupt(self, cid, finished):
        # Only remove this invocation's container, identified by Docker's private cidfile.
        while not finished.wait(0.1):
            if self.control.stop.is_set():
                try:
                    own = cid.read_text().strip()
                    if re.fullmatch("[a-f0-9]{64}", own):
                        if (
                            docker(
                                "rm", "-f", own, capture_output=True, timeout=10
                            ).returncode
                            == 0
                        ):
                            return
                except (OSError, subprocess.SubprocessError):
                    pass
                finished.wait(0.25)

    def container(self, operation, *args, prompt=None):
        interactive = operation == "login"
        if self._vault is None:
            self._vault = login_volume(create=interactive)
        with tempfile.TemporaryDirectory() as tmp:
            cid = Path(tmp) / "cid"
            cmd = [
                "run",
                "--rm",
                "--pull=never",
                "--cidfile",
                str(cid),
                "-i",
                "--read-only",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev,size=192m,mode=1777",
                "--tmpfs",
                "/home/node:rw,nosuid,nodev,size=96m,mode=0700,uid=1000,gid=1000",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--cpus=1",
                "--memory=768m",
                "--pids-limit=160",
                "--mount",
                f"type=volume,src={self._vault},dst=/vault",
                "--label",
                "org.modeltrace.role=probe",
                self.image,
                operation,
                *args,
            ]
            if operation == "metadata":
                # Reuse the pinned image. No user config or data directory is mounted.
                cmd = cmd[: -len(args) - 2] + [
                    "--entrypoint",
                    "/usr/local/bin/node",
                    self.image,
                    "-e",
                    (ROOT / "probe/preflight.js").read_text(encoding="utf-8"),
                    *args,
                ]
            finished = threading.Event()
            if self.control:
                self.control.refresh()
                self.control.check()
                thread = threading.Thread(
                    target=self._interrupt, args=(cid, finished), daemon=True
                )
                thread.start()
            try:
                r = docker(
                    *cmd,
                    input=prompt.encode() if prompt is not None else None,
                    capture_output=not interactive,
                    timeout=600
                    if interactive
                    else 60
                    if operation == "metadata"
                    else 300,
                )
            except BaseException as exc:
                if cid.is_file():
                    own = cid.read_text().strip()
                    if re.fullmatch("[a-f0-9]{64}", own):
                        docker("rm", "-f", own, capture_output=True, timeout=20)
                if isinstance(exc, (OSError, subprocess.SubprocessError)):
                    raise StopMonitoring(
                        "Probe process unavailable or timed out"
                    ) from None
                raise
            finally:
                finished.set()
                if self.control:
                    thread.join(timeout=11)
                    self.control.check()
            if r.returncode == 41:
                raise StopMonitoring("ChatGPT login required. Run the login command.")
            if r.returncode:
                # Never surface provider messages, credential details or raw CLI output.
                if re.search(
                    rb"\b429\b|rate.limit|usage.limit",
                    (r.stderr or b"") + (r.stdout or b""),
                    re.I,
                ):
                    raise StopMonitoring("rate_limit")
                raise StopMonitoring("Docker or Codex failed (exit %d)" % r.returncode)
            return (r.stdout or b"").decode("utf-8", errors="replace")

    def ask(self, model, prompt, result):
        sample = {"started": time.time()}
        result.setdefault("samples", []).append(sample)
        try:
            raw = self.container("sample", model, self.effort, prompt=prompt)
            # Parse process output locally. Do not persist prompts or credentials.
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "events.jsonl"
                path.write_text(raw, encoding="utf-8")
                stats = passive(path)
            sample.update(stats)
            totals = result.setdefault("usage", {})
            for k, v in (stats.get("usage") or {}).items():
                if type(v) is int:
                    totals[k] = totals.get(k, 0) + v
            if stats.get("observed_effort") not in (None, self.effort) or stats.get(
                "tier"
            ) in ("priority", "fast"):
                raise StopMonitoring("unexpected_configuration")
            if stats.get("rate_limit"):
                raise StopMonitoring("rate_limit")
            if stats.get("observed_model") not in (None, model):
                raise StopMonitoring("unexpected_model")
            if stats["errors"]:
                raise StopMonitoring("error_event")
            if stats["tools"]:
                raise ProbeError("tool_or_error_event")
            answer = None
            completed = False
            for line in raw.splitlines():
                event = json.loads(line)
                item = event.get("item") or {}
                if (
                    event.get("type") == "item.completed"
                    and item.get("type") == "agent_message"
                ):
                    answer = item["text"].strip()
                if event.get("type") == "turn.completed":
                    completed = True
            if not completed or not answer:
                raise ProbeError("missing_response")
            sample["answer"] = answer
            return answer
        finally:
            sample["duration_s"] = time.time() - sample["started"]

    def __call__(self, model, kind, result, stopped):
        if kind != "fingerprint":
            raise ValueError("Unknown probe")
        fp, _, metadata = reference("current")
        result.update(metadata)
        outputs = []
        for ch in fp.generate_challenges():
            if stopped():
                raise ProbeError("rollout_ended")
            reply = self.ask(model, ch["prompt"], result)
            result["samples"][-1]["expected_count"] = ch["expected_count"]
            if len(fp.parse_numbers(reply)) < max(
                80, math.ceil(0.55 * ch["expected_count"])
            ):
                raise ProbeError("short_sample")
            outputs.append(dict(ch, text=reply))
        result.update(classify(model, outputs, "current"))


_score_lock = RLock()
BANKS = {
    "current": (
        "unified_bank.json",
        MODELTRACE_COMMIT,
        "8d5484b9e67df606d9bf00e59525be43c03386760176a13c42d92d37f723334a",
    ),
    "previous": (
        "legacy.json",
        "09a0ae5009d943aa6cb5dd3c914b83b7e70826ac",
        "77e3a4b469ffdd8de4a546cc790cf71b72caf6e3de777ccb82e2ce9d39b697f7",
    ),
}


@lru_cache(maxsize=2)
def reference(version):
    with _score_lock:
        sys.path.insert(0, str(ROOT / "vendor"))
        try:
            import fingerprint as fp
        finally:
            sys.path.pop(0)
        filename, commit, digest = BANKS[version]
        raw = (ROOT / "vendor/data" / filename).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise StopMonitoring("reference_checksum_failed")
        return fp, json.loads(raw), dict(modeltrace_commit=commit, bank_sha256=digest)


def classify(model, outputs, version):
    with _score_lock:
        fp, bank, metadata = reference(version)
        result = dict(metadata)
        r = fp.analyze_global_outputs(outputs, bank)
        accepted = r["accepted_model"]
        verdict = (
            "unlisted"
            if model not in {x["id"] for x in bank["models"]}
            else "unknown"
            if not accepted
            else "match"
            if accepted == model
            else "mismatch"
        )
        result.update(
            verdict=verdict,
            accepted=accepted,
            top=r["prediction"],
            probability=r["probability"],
            unknown=r["unknown_probability"],
            decision_checks=r["decision_checks"],
            thresholds=r["thresholds"],
            reject_reason=r["reject_reason"],
            runner_up=r["runner_up_candidate"],
            runner_up_probability=r["runner_up_probability"],
        )

        result["parsed"] = [item["parsed_numbers"] for item in r["diagnostics"]]
        return result


@lru_cache(maxsize=128)
def replay(model, answers, version):
    if len(answers) != 3:
        return None
    outputs = [dict(text=answer, expected_count=target) for answer, target in answers]
    return classify(model, outputs, version)
