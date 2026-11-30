"""Run the Burbot monitoring Firefox integration against a fresh Docker stack."""

import argparse
import json
import os
import secrets
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import uuid4

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SUBMODULE = "packages/monitoring-agent"


def run(args, *, check=True, **kwargs):
    return subprocess.run(args, check=check, text=True, **kwargs)


def git(path, *args):
    return run(["git", "-C", str(path), *args], capture_output=True).stdout.strip()


def pin(repo):
    mode, commit, stage, _ = git(repo, "ls-files", "--stage", SUBMODULE).split()
    assert mode == "160000" and stage == "0", "Expected a pinned Monitoring Agent submodule"
    assert git(repo / SUBMODULE, "rev-parse", "HEAD") == commit
    return commit


def certificates(directory):
    def openssl(*args):
        run(["openssl", *args], cwd=directory, capture_output=True)

    openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "2",
        "-subj",
        "/CN=Burbot disposable browser test CA",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-keyout",
        "ca-key.pem",
        "-out",
        "ca.pem",
    )
    openssl(
        "req",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-subj",
        "/CN=example.org",
        "-keyout",
        "fixture-key.pem",
        "-out",
        "fixture.csr",
    )
    (directory / "fixture.ext").write_text(
        "basicConstraints=critical,CA:FALSE\nextendedKeyUsage=serverAuth\n"
        "subjectAltName=DNS:example.org,DNS:denied.example.org,DNS:burbot-api.test,"
        "DNS:burbot-storage.test\n"
    )
    openssl(
        "x509",
        "-req",
        "-in",
        "fixture.csr",
        "-CA",
        "ca.pem",
        "-CAkey",
        "ca-key.pem",
        "-CAcreateserial",
        "-days",
        "2",
        "-out",
        "fixture.pem",
        "-extfile",
        "fixture.ext",
    )
    (directory / "ca.pem").chmod(0o644)


def eventually(read, label, seconds=100):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = read()
        if value:
            return value
        time.sleep(1)
    raise AssertionError(f"Timed out waiting for {label}")


class Compose:
    def __init__(self, directory):
        project = "burbot-browser-" + uuid4().hex[:10]
        password = secrets.token_hex(16)
        self.args = [
            "docker",
            "compose",
            "--project-name",
            project,
            "--profile",
            "monitoring-agent",
            "-f",
            str(ROOT / "docker-compose.yml"),
            "-f",
            str(HERE / "compose.yml"),
        ]
        self.env = {
            **os.environ,
            "BURBOT_TEST_DIR": str(directory),
            "BURBOT_TEST_USER": f"{os.getuid()}:{os.getgid()}",
            "POSTGRES_USER": "burbot",
            "POSTGRES_PASSWORD": password,
            "POSTGRES_DB": "burbot_browser_fixture",
            "DCKR_DATABASE_URL": f"postgresql+asyncpg://burbot:{password}@db/burbot_browser_fixture",
            "MINIO_ROOT_USER": "burbot-fixture",
            "MINIO_ROOT_PASSWORD": secrets.token_hex(16),
            "MONITORING_S3_BUCKET": "browser-test",
            "MONITORING_ADMIN_TOKEN": secrets.token_urlsafe(32),
            "MONITORING_ONBOARDING_CONFIG": "",
            "MONITORING_S3_PUBLIC_URL": "https://burbot-storage.test",
            "BURBOT_API_ORIGIN": "https://burbot-api.test",
            "BURBOT_STORAGE_ORIGIN": "https://burbot-storage.test",
            "BURBOT_MONITORING_ENABLED": "true",
            "BURBOT_MONITORING_AGENT_MODE": "strict",
            "BURBOT_MONITORING_ALLOWED_ORIGINS": "https://example.org",
            "BURBOT_MONITORING_SNAPSHOT_MODE": "minimal",
            "BURBOT_MONITORING_AGENT_TOKEN": "",
        }

    def call(self, *args, **kwargs):
        return run(self.args + list(args), cwd=ROOT, env=self.env, **kwargs)

    def backend(self, *args, body=None):
        output = self.call(
            "exec",
            "-T",
            "bot",
            "python",
            "/test/backend.py",
            *args,
            input=json.dumps(body),
            stdout=subprocess.PIPE,
        ).stdout
        return json.loads(output)

    def api(self, method, path, body=None):
        return self.backend("request", method, "/monitoring/" + path, body=body)

    def enqueue(self, source):
        return self.api("POST", f"sources/{source}/jobs")["jobId"]

    def wait_state(self, job, status, error=None):
        def read():
            value = self.backend("state", job)
            if value["status"] == status and (error is None or value["error"] == error):
                return value
            assert value["status"] not in {"failed", "cancelled"}, value
            if value["status"] == "retry_pending" and status in {"capturing", "uploaded"}:
                assert value["error"] == "LEASE_EXPIRED", value
            return None

        return eventually(read, f"job {job} to be {status}")

    def capture(self, job, mode):
        self.wait_state(job, "uploaded")
        return self.backend("finish", job, mode)

    def start_agent(self):
        self.call("up", "-d", "--no-build", "--no-deps", "monitoring-agent")

    def wait_api(self):
        return eventually(
            lambda: (
                self.call(
                    "exec",
                    "-T",
                    "bot",
                    "python",
                    "-c",
                    "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/openapi.json')",
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                ).returncode
                == 0
            ),
            "Burbot API",
        )


def test_stack(stack, config, directory):
    if not config.no_build:
        stack.call("build", "bot", "monitoring-agent")
    stack.call("up", "-d", "--wait", "db", "minio", "fixture")
    stack.call("run", "--rm", "--no-deps", "-T", "initialize", timeout=180)
    stack.call("up", "-d", "--no-build", "--no-deps", "bot")
    stack.wait_api()
    seed = stack.backend("seed")
    ids, agents = seed["sources"], seed["agents"]
    assert stack.backend("roles", body=agents)
    agent = agents["headless"]
    stack.env["BURBOT_MONITORING_AGENT_TOKEN"] = agent["agentToken"]
    first_job = stack.enqueue(ids["fixture"])
    stack.start_agent()
    minimal = stack.capture(first_job, "minimal")
    assert stack.api("GET", f"agents/{agent['agentId']}")["connected"]
    version = stack.call(
        "exec",
        "-T",
        "monitoring-agent",
        "/opt/firefox/firefox",
        "--version",
        stdout=subprocess.PIPE,
    ).stdout.strip()
    print(f"{version} started and stored verified minimal evidence", flush=True)

    stack.env["BURBOT_MONITORING_SNAPSHOT_MODE"] = "full"
    stack.call("rm", "--stop", "--force", "bot")
    stack.call("up", "-d", "--no-build", "--no-deps", "bot")
    stack.wait_api()
    full_job = stack.enqueue(ids["fixture"])
    full = stack.capture(full_job, "full")
    assert minimal["capture"] == full["capture"], "The backend policy altered canonical evidence"
    print(
        "Verified the MinIO archive's CSS, fonts, PNG, SVG and missing resources",
        flush=True,
    )

    if config.extension:
        from desktop import check_desktop

        check_desktop(
            stack,
            directory,
            config.extension,
            config.studio,
            agents,
            ids["fixture"],
            full_job,
            full,
        )

    restart_job = stack.enqueue(ids["retry"])
    leased = stack.wait_state(restart_job, "capturing")
    eventually(
        lambda: (
            "example.org /retry"
            in stack.call(
                "logs",
                "fixture",
                stdout=subprocess.PIPE,
            ).stdout
        ),
        "browser to start the slow page",
    )
    container = stack.call("ps", "-q", "monitoring-agent", stdout=subprocess.PIPE).stdout.strip()

    def restarts():
        return int(
            run(
                ["docker", "inspect", "--format", "{{.RestartCount}}", container],
                capture_output=True,
            ).stdout
        )

    before = restarts()
    stack.call(
        "exec",
        "-T",
        "monitoring-agent",
        "sh",
        "-ec",
        r"""
        for f in /proc/[0-9]*/cmdline; do
          case "$(tr '\000' ' ' 2>/dev/null < "$f" || true)" in
            '/opt/firefox/firefox -headless '*|'/opt/firefox/firefox-bin -headless '*)
              p=${f#/proc/}; kill -KILL "${p%/cmdline}"; exit 0;;
          esac
        done
        exit 1
    """,
    )
    eventually(lambda: restarts() > before, "Compose to restart after Firefox exits")
    old_lease = stack.backend("expire", restart_job, first_job, body=agent["agentToken"])
    assert old_lease == leased["lease"]
    stack.call("exec", "-T", "fixture", "touch", "/tmp/resume-retry")
    retried = stack.capture(restart_job, "full")
    assert retried["attempts"] == 2 and stack.backend("state", restart_job)["lease"] != old_lease
    print(
        "Recovered an expired lease after Firefox exited and rejected stale requests",
        flush=True,
    )

    for label in ("denied", "redirect"):
        job = stack.enqueue(ids[label])
        failure = stack.wait_state(job, "retry_pending", "NAVIGATION_FAILED")
        assert not failure["hasEvidence"]
    logs = stack.call("logs", "fixture", stdout=subprocess.PIPE).stdout
    assert "example.org /blocked-redirect" in logs
    assert "denied.example.org /forbidden" not in logs
    assert "denied.example.org /redirect-target" not in logs
    print("Firefox denied the unapproved origin and unsafe redirect", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-build", action="store_true", help="use the two prebuilt local images")
    parser.add_argument(
        "--extension", type=Path, help="interactive extension checkout with a built dist"
    )
    parser.add_argument(
        "--studio", type=Path, help="optional Burbot Studio checkout with dependencies"
    )
    config = parser.parse_args()
    if config.studio:
        if not config.extension:
            parser.error("--studio requires --extension")
        config.studio = config.studio.resolve()
    if config.extension:
        config.extension = config.extension.resolve()
        assert pin(config.extension) == pin(ROOT), "Both Firefox builds need the same shared commit"
    else:
        pin(ROOT)
    with tempfile.TemporaryDirectory(prefix="burbot-browser-") as temp:
        directory = Path(temp)
        certificates(directory)
        stack = Compose(directory)
        try:
            test_stack(stack, config, directory)
        except Exception:
            stack.call("logs", "--tail", "35", "bot", "monitoring-agent", "fixture")
            raise
        finally:
            stack.call("down", "--volumes", "--remove-orphans")


if __name__ == "__main__":
    main()
