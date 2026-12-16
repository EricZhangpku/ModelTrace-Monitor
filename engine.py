import json, math, os, shutil, subprocess, sys, tempfile, threading, time
import monitor as m

sys.path.insert(0, str(m.ROOT / "vendor"))
import fingerprint as fp

bank = fp.load_bank(m.ROOT / "vendor/data/unified_bank.json")
quiz = [
    ("What is (137*29+17)%97?", str((137 * 29 + 17) % 97)),
    ("Python: what is sum(range(3,25,4))?", "78"),
    (
        "A precedes C. B follows C. D precedes A. Return the order as four uppercase letters without spaces.",
        "DACB",
    ),
]


def invoke(j, prompt, out):
    out.mkdir()
    with tempfile.TemporaryDirectory() as tmp:
        home = m.Path(tmp) / "home"
        work = m.Path(tmp) / "work"
        home.mkdir()
        work.mkdir()
        auth = m.Path(os.getenv("CODEX_HOME", m.Path.home() / ".codex")) / "auth.json"
        if auth.exists():
            shutil.copyfile(auth, home / "auth.json")
            (home / "auth.json").chmod(0o600)
        access = "write" if j["kind"] == "rollout" else "read"
        (home / "config.toml").write_text(f"""default_permissions="isolated"
approval_policy="never"
web_search="disabled"
[permissions.isolated.filesystem]
":minimal"="read"
":project_roots"="{access}"
[permissions.isolated.network]
enabled=false
[features]
memories=false
[agents]
enabled=false
[shell_environment_policy]
inherit="none"
""")
        answer = out / "answer.txt"
        cmd = [
            "codex",
            "exec",
            "--json",
            "--skip-git-repo-check",
            "-m",
            j["model"],
            "-c",
            f'model_reasoning_effort="{j["effort"]}"',
            "-o",
            str(answer),
            "-",
        ]
        env = {
            k: os.environ[k]
            for k in ("PATH", "HOME", "TMPDIR", "LANG", "USER")
            if k in os.environ
        }
        env["CODEX_HOME"] = str(home)
        (out / "prompt.txt").write_text(prompt)
        with (
            (out / "events.jsonl").open("w") as log,
            (out / "stderr.log").open("w") as err,
        ):
            proc = subprocess.run(
                cmd,
                input=prompt,
                text=True,
                cwd=work,
                env=env,
                stdout=log,
                stderr=err,
                timeout=3600,
            )
        if proc.returncode:
            detail = (out / "stderr.log").read_text() + (
                out / "events.jsonl"
            ).read_text()
            if m.re.search(r"\b429\b|rate.limit|usage.limit", detail, m.re.I):
                raise RuntimeError("rate_limit")
            raise RuntimeError("codex_failed")
        traces = list((home / "sessions").rglob("*.jsonl"))
        for t in traces:
            shutil.copyfile(t, out / t.name)
        stats = m.passive(out / traces[0].name if traces else out / "events.jsonl")
        if j["kind"] != "rollout" and stats["tools"]:
            raise RuntimeError("tool_assisted")
        if access == "write":
            shutil.move(work, out / "workspace")
        return answer.read_text().strip(), stats


def execute(j):
    folder = m.DATA / j["id"]
    folder.mkdir()

    def ask(i, p):
        return invoke(j, p, folder / str(i))

    if j["kind"] == "rollout":
        return ask(0, json.loads(j["payload"]))[1]
    if j["kind"] == "capability":
        hits = [
            ask(i, p + " Return only the answer. No tools.")[0] == a
            for i, (p, a) in enumerate(quiz)
        ]
        return dict(score=sum(hits), hits=hits)
    outputs = []
    for i, ch in enumerate(fp.generate_challenges()):
        s, _ = ask(i, ch["prompt"])
        if len(fp.parse_numbers(s)) < max(80, math.ceil(0.55 * ch["expected_count"])):
            raise RuntimeError("short_sample")
        outputs.append(dict(ch, text=s))
    r = fp.analyze_global_outputs(outputs, bank)
    (folder / "analysis.json").write_text(json.dumps(r, default=str))
    a = r["accepted_model"]
    v = (
        "unlisted"
        if j["model"] not in {x["id"] for x in bank["models"]}
        else "unknown"
        if not a
        else "match"
        if a == j["model"]
        else "mismatch"
    )
    return dict(
        verdict=v,
        accepted=a,
        top=r["prediction"],
        probability=r["probability"],
        unknown=r["unknown_probability"],
    )


def run(j):
    with m.pulse(j["id"]):
        try:
            m.finish(j["id"], execute(j))
        except Exception as e:
            reason = (
                str(e)
                if type(e) == RuntimeError
                and str(e)
                in ["rate_limit", "short_sample", "tool_assisted", "codex_failed"]
                else type(e).__name__
            )
            m.finish(
                j["id"], dict(error=reason, rate_limit=reason == "rate_limit"), True
            )


def loop():
    while True:
        j = m.claim()
        if j and j["kind"] != "external":
            threading.Thread(target=run, args=(j,), daemon=False).start()
        time.sleep(1)
