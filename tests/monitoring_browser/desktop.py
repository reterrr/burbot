"""Exercise the interactive extension in desktop Firefox against the fixture stack."""

import base64
import contextlib
import http.client
import io
import json
import os
import select
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import zipfile
from urllib.error import URLError
from urllib.request import urlopen
from uuid import uuid4

from run import eventually, run


def stop(process, *, group=False):
    if process.poll() is None:
        if group:
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class FixtureTunnel(socketserver.StreamRequestHandler):
    """Tunnel browser TLS only to the isolated Docker fixture."""

    def handle(self):
        request = self.rfile.readline(8192).split()
        if (
            len(request) != 3
            or request[0] != b"CONNECT"
            or request[1]
            not in {
                b"example.org:443",
                b"burbot-api.test:443",
                b"burbot-storage.test:443",
            }
        ):
            return
        while self.rfile.readline(8192).strip():
            pass
        try:
            with socket.create_connection(("127.0.0.1", self.server.fixture_port)) as upstream:
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                sockets = {self.connection: upstream, upstream: self.connection}
                while True:
                    ready, _, _ = select.select(sockets, [], [], 30)
                    if not ready:
                        return
                    for source in ready:
                        data = source.recv(65_536)
                        if not data:
                            return
                        sockets[source].sendall(data)
        except OSError:
            pass


class WebDriver:
    def __init__(self, port):
        self.port = port
        self.session = None

    def wire(self, path, body=None, method=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.request(
                method or ("GET" if body is None else "POST"),
                path,
                body=None if body is None else json.dumps(body),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            value = json.loads(response.read())["value"]
            if response.status >= 400:
                raise RuntimeError(f"Firefox WebDriver {path}: {value.get('message', '')}")
            return value
        finally:
            connection.close()

    def ready(self):
        try:
            return self.wire("/status")["ready"]
        except OSError:
            return False

    def command(self, path, body=None, method=None):
        return self.wire(f"/session/{self.session}" + path, body, method)

    def script(self, code, *args):
        result = self.command(
            "/execute/async",
            {
                "script": """
              const done = arguments[arguments.length - 1];
              (async () => { """
                + code
                + """ })().then(
                value => done({value}), error => done({error: String(error)}));
            """,
                "args": args,
            },
        )
        if "error" in result:
            raise RuntimeError(result["error"])
        return result.get("value")


@contextlib.contextmanager
def open_firefox(directory, extension, fixture_port, agents):
    firefox = os.getenv("BURBOT_TEST_FIREFOX_BIN") or shutil.which("firefox")
    geckodriver = os.getenv("BURBOT_TEST_GECKODRIVER_BIN") or shutil.which("geckodriver")
    assert firefox and geckodriver, "Supply Firefox and geckodriver for the desktop test"
    assert (extension / "dist/manifest.json").is_file(), "Build the interactive extension first"
    profile = directory / "desktop-profile"
    profile.mkdir()
    run(["certutil", "-N", "--empty-password", "-d", f"sql:{profile}"])
    run(
        [
            "certutil",
            "-A",
            "-d",
            f"sql:{profile}",
            "-t",
            "C,,",
            "-n",
            "Burbot fixture CA",
            "-a",
            "-i",
            str(directory / "ca.pem"),
        ]
    )
    profile_archive = io.BytesIO()
    with zipfile.ZipFile(profile_archive, "w") as archive:
        for file in profile.iterdir():
            archive.write(file, file.name)
    with contextlib.ExitStack() as stack:
        env = os.environ.copy()
        env.pop("MOZ_HEADLESS", None)
        env["XDG_CACHE_HOME"] = str(directory / "cache")
        env["XDG_CONFIG_HOME"] = str(directory / "config")
        env["XDG_DATA_HOME"] = str(directory / "data")
        headless = env.get("BURBOT_TEST_DESKTOP_HEADLESS") == "1"
        if not headless and not env.get("DISPLAY"):
            xvfb = os.getenv("BURBOT_TEST_XVFB_BIN") or shutil.which("Xvfb")
            assert xvfb, "Run desktop verification under a display or install Xvfb"
            display = subprocess.Popen(
                [xvfb, "-displayfd", "1", "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
                stdout=subprocess.PIPE,
                text=True,
            )
            stack.callback(stop, display)
            assert select.select([display.stdout], [], [], 15)[0], "Xvfb did not start"
            number = display.stdout.readline().strip()
            assert number.isdigit(), "Xvfb failed to create a display"
            env["DISPLAY"] = ":" + number
            env["MOZ_ENABLE_WAYLAND"] = "0"

        tunnel = stack.enter_context(
            socketserver.ThreadingTCPServer(
                ("127.0.0.1", 0),
                FixtureTunnel,
            )
        )
        tunnel.daemon_threads = True
        tunnel.fixture_port = fixture_port
        threading.Thread(target=tunnel.serve_forever, daemon=True).start()
        stack.callback(tunnel.shutdown)
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            port = server.getsockname()[1]
        driver = subprocess.Popen(
            [geckodriver, "--allow-system-access", "--host", "127.0.0.1", "--port", str(port)],
            env=env,
            start_new_session=True,
        )
        stack.callback(stop, driver, group=True)
        browser = WebDriver(port)
        eventually(browser.ready, "geckodriver", seconds=15)
        session = browser.wire(
            "/session",
            {
                "capabilities": {
                    "alwaysMatch": {
                        "moz:firefoxOptions": {
                            "binary": firefox,
                            "args": ["-headless"] if headless else [],
                            "profile": base64.b64encode(profile_archive.getvalue()).decode(),
                            "prefs": {
                                "privacy.userContext.enabled": True,
                                "network.proxy.type": 1,
                                "network.proxy.ssl": "127.0.0.1",
                                "network.proxy.ssl_port": tunnel.server_address[1],
                                "network.proxy.no_proxies_on": "127.0.0.1,localhost",
                            },
                        },
                    }
                }
            },
        )
        browser.session = session["sessionId"]
        stack.callback(browser.command, "", method="DELETE")
        assert session["capabilities"]["moz:headless"] is headless
        addon = browser.command(
            "/moz/addon/install",
            {
                "path": str(extension / "dist"),
                "temporary": True,
            },
        )
        browser.command("/moz/context", {"context": "chrome"})
        hostname = browser.script(
            "return WebExtensionPolicy.getByID(arguments[0]).mozExtensionHostname;",
            addon,
        )
        browser.command("/moz/context", {"context": "content"})
        browser.command("/url", {"url": f"moz-extension://{hostname}/options.html"})
        eventually(
            lambda: browser.script("return document.body.textContent.includes('Snapshot Viewer');"),
            "desktop Snapshot Viewer Options",
            seconds=15,
        )
        browser.script(
            "await browser.storage.local.set(arguments[0]);",
            {
                "burbotSnapshotViewerSettings": {
                    "enabled": True,
                    "apiOrigin": "https://burbot-api.test",
                    "viewerToken": agents["desktop"]["agentToken"],
                },
                # Simulate upgrading a desktop profile that previously ran jobs.
                "burbotMonitoringSettings": {
                    "enabled": True,
                    "apiOrigin": "https://burbot-api.test",
                    "storageOrigin": "https://burbot-storage.test",
                    "allowedOrigins": ["https://example.org"],
                    "agentToken": agents["headless"]["agentToken"],
                },
            },
        )
        yield browser


@contextlib.contextmanager
def open_studio(stack, directory, studio):
    api = stack.call("port", "bot", "8000", stdout=subprocess.PIPE).stdout.strip()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    with (directory / "studio.log").open("w+") as log:
        process = subprocess.Popen(
            ["npm", "run", "dev", "--", "--port", str(port), "--strictPort"],
            cwd=studio,
            env={
                **os.environ,
                "BURBOT_API_TARGET": "http://" + api,
                "MONITORING_ADMIN_TOKEN": stack.env["MONITORING_ADMIN_TOKEN"],
            },
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        origin = f"http://127.0.0.1:{port}"

        def ready():
            if process.poll() is not None:
                log.seek(0)
                raise RuntimeError(log.read())
            try:
                with urlopen(origin, timeout=1) as response:
                    return response.status == 200
            except URLError:
                return False

        try:
            eventually(ready, "Studio Vite server", seconds=20)
            yield origin
        except Exception:
            log.seek(0)
            print(
                log.read().replace(stack.env["MONITORING_ADMIN_TOKEN"], "<operator token>"),
                file=sys.stderr,
            )
            raise
        finally:
            stop(process, group=True)


def click_studio_snapshot(browser, url, snapshot_id):
    def click():
        return browser.script(
            """
            const button = [...document.querySelectorAll('button')].find(
              item => item.getAttribute('aria-label') === 'Open snapshot #' + arguments[0]);
            if (!button || button.disabled) return false;
            button.click();
            return true;
            """,
            snapshot_id,
        )

    browser.command("/url", {"url": url})
    try:
        eventually(click, "Studio Open Snapshot button", seconds=20)
    except AssertionError:
        # A cold Vite optimizer can invalidate a dependency while loading a lazy route.
        # Reload before any click so a retry cannot queue a duplicate command.
        browser.command("/refresh", {})
        try:
            eventually(click, "Studio Open Snapshot button after reload", seconds=20)
        except AssertionError:
            failures = browser.script("""
              return performance.getEntriesByType('resource')
                .filter(item => item.responseStatus >= 400 &&
                  item.name.startsWith(location.origin + '/'))
                .map(item => [new URL(item.name).pathname, item.responseStatus]);
            """)
            print(f"Studio resource errors: {failures}", file=sys.stderr)
            raise


def check_desktop(stack, directory, extension, studio, agents, source_id, full_job, full):
    port = int(
        stack.call("port", "fixture", "443", stdout=subprocess.PIPE).stdout.rsplit(":", 1)[1]
    )
    viewer_id = agents["desktop"]["agentId"]
    with (
        contextlib.ExitStack() as context,
        open_firefox(directory, extension, port, agents) as browser,
    ):
        eventually(
            lambda: (
                [
                    choice["agentId"]
                    for choice in stack.api("GET", f"sources/{source_id}/snapshot-agents")
                ]
                == [viewer_id]
            ),
            "desktop-only viewer presence",
        )
        assert not browser.script(
            "return (await browser.alarms.getAll()).some(a => a.name === 'burbot-monitoring');"
        )
        if studio:
            origin = context.enter_context(open_studio(stack, directory, studio))
            click_studio_snapshot(
                browser, f"{origin}/#/monitoring/sources/{source_id}", full["snapshotId"]
            )
            eventually(
                lambda: browser.script(
                    "return document.body.textContent.includes('Opened in Firefox');"
                ),
                "Studio acknowledgement",
            )
        else:
            command = stack.api(
                "POST",
                "snapshots/open-commands",
                {
                    "requestId": str(uuid4()),
                    "sourceId": source_id,
                    "snapshotId": full["snapshotId"],
                    "checkId": full_job,
                    "targetAgentId": viewer_id,
                },
            )
            command_path = f"snapshots/open-commands/{command['commandId']}"

            def opened():
                state = stack.api("GET", command_path)
                assert state["state"] not in {"failed", "expired"}, state
                return state["state"] == "opened"

            eventually(opened, "desktop snapshot command acknowledgment")

        def replay():
            for handle in browser.command("/window/handles"):
                browser.command("/window", {"handle": handle})
                if not browser.command("/url").startswith("blob:null/"):
                    continue
                return browser.script("""
                  await document.fonts.ready;
                  const notice = document.querySelector("#notice");
                  return {
                    text: notice?.textContent,
                    color: notice && getComputedStyle(notice).color,
                    png: document.querySelector("#pixel")?.naturalWidth,
                    svg: document.querySelector("#vector")?.naturalWidth,
                    fonts: [...document.fonts].map(font => font.status),
                    scripts: document.scripts.length,
                  };
                """)
            return None

        result = eventually(replay, "isolated snapshot archive tab")
        assert result == {
            "text": "Rendered by Firefox",
            "color": "rgb(18, 52, 86)",
            "png": 1,
            "svg": 8,
            "fonts": ["loaded"],
            "scripts": 0,
        }, result
        print(
            "Desktop Firefox replayed MinIO's headless archive in an isolated native tab",
            flush=True,
        )
        worker_job = stack.enqueue(source_id)
        stack.wait_state(worker_job, "uploaded")
        assert stack.backend("state", worker_job)["agentId"] == agents["headless"]["agentId"]
        stack.capture(worker_job, "full")
        logs = stack.call("logs", "bot", stdout=subprocess.PIPE).stdout
        assert not any(
            "/monitoring/" in line and "401 Unauthorized" in line for line in logs.splitlines()
        )
