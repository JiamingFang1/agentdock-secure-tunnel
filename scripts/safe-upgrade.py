#!/usr/bin/env python3
"""Host-side transactional AgentDock upgrade; never run inside AgentDock's container."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import socket
import importlib.util
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / ".runtime"
REPO = "ghcr.io/uvwt/agentdock"
PIN = "agentdock-upgrade.override.json"
CONTAINER = "agentdock-secure-tunnel"
VOL_TARGETS = {"/home/agentdock/.agentdock", "/home/agentdock/AgentDock"}
TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class UpgradeError(Exception):
    pass


def log(msg):
    print(msg, flush=True)


def run(args, *, timeout=120, stdin=None, stdout=None, env=None):
    # Never print command output/arguments on failure: Compose may contain secrets.
    try:
        p = subprocess.run(args, stdin=stdin, stdout=stdout or subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired):
        raise UpgradeError("Command unavailable or timed out: " + str(args[0])) from None
    if p.returncode:
        raise UpgradeError("Command failed (exit %d): %s" % (p.returncode, args[0]))
    return p.stdout.decode("utf-8", errors="replace").strip() if stdout is None else ""


def atomic_json(path, data):
    fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=".upgrade-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def version_matches(text, version):
    return re.search(r"(?<![0-9.])v?" + re.escape(version.lstrip("v")) + r"(?![0-9.\w-])", text) is not None


def windows_docker_source_key(source):
    """Canonical identity for a Windows bind source reported by Compose or Docker Desktop.

    Accepted forms are an absolute drive path (D:/project or D:\\project) and
    Docker Desktop's exact /run/desktop/mnt/host/<drive>/... translation.
    UNC, traversal, ambiguous POSIX paths and malformed paths fail closed.
    """
    if not isinstance(source, str) or not source or any(ord(c) < 32 for c in source):
        raise UpgradeError("Invalid Windows bind source.")
    value = source.replace("\\", "/")
    if value.startswith("//"):
        raise UpgradeError("UNC bind sources are not supported for Docker Desktop normalization.")

    desktop = re.fullmatch(r"/run/desktop/mnt/host/([A-Za-z])(?:/(.*))?", value)
    if desktop:
        drive, tail = desktop.group(1), desktop.group(2) or ""
    else:
        native = re.fullmatch(r"([A-Za-z]):/(.*)", value)
        if not native:
            raise UpgradeError("Unsupported Windows bind source format.")
        drive, tail = native.group(1), native.group(2)

    # A trailing separator is insignificant on Windows; interior empty, dot,
    # parent, alternate-stream and wildcard components are not accepted.
    tail = tail.rstrip("/")
    parts = tail.split("/") if tail else []
    if any(part in ("", ".", "..") for part in parts):
        raise UpgradeError("Unsafe Windows bind source path component.")
    if any(any(ch in part for ch in ':*?<>|"') for part in parts):
        raise UpgradeError("Unsupported character in Windows bind source.")
    return drive.lower() + ":/" + "/".join(part.casefold() for part in parts)


def mounts_match(expected, actual, mode):
    """Compare complete mount maps; normalize bind sources only for Windows Docker Desktop."""
    if set(expected) != set(actual):
        return False
    for target, (expected_type, expected_source, expected_rw) in expected.items():
        actual_type, actual_source, actual_rw = actual[target]
        if expected_type != actual_type or expected_rw != actual_rw:
            return False
        if expected_type == "volume":
            if expected_source != actual_source:
                return False
        elif expected_type == "bind":
            if mode == "docker-windows":
                if windows_docker_source_key(expected_source) != windows_docker_source_key(actual_source):
                    return False
            elif expected_source != actual_source:
                return False
        else:
            return False
    return True


def port_from_profile():
    profile = (RUNTIME / "tunnel-profile.yaml").read_text(encoding="utf-8")
    matches = re.findall(r"url:\s*http://127\.0\.0\.1:(\d+)/mcp\b", profile)
    if len(matches) != 1 or not 1 <= int(matches[0]) <= 65535:
        raise UpgradeError("Cannot determine the active MCP port from the tunnel profile.")
    return int(matches[0])


def http(port, path, payload=None, token=None, session=None, protocol=None):
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if session:
        headers["Mcp-Session-Id"] = session
    if protocol:
        headers["MCP-Protocol-Version"] = protocol
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode()
    request = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), body, headers)
    with OPENER.open(request, timeout=5) as response:
        if payload is None:
            return response.read(1024 * 1024).decode("utf-8"), response.headers
        if "text/event-stream" in response.headers.get("Content-Type", ""):
            # Read one JSON-RPC response without waiting for an SSE connection to close.
            for line in response:
                if line.startswith(b"data:"):
                    value = json.loads(line[5:])
                    if value.get("id") == payload.get("id"):
                        return value, response.headers
            raise UpgradeError("MCP SSE response missing")
        raw = response.read(1024 * 1024)
        return json.loads(raw) if raw else {}, response.headers


def mcp_version(port, token):
    http(port, "/healthz")
    def rpc(method, ident=None, params=None, **kwargs):
        payload = {"jsonrpc": "2.0", "method": method}
        if ident is not None:
            payload["id"] = ident
        if params is not None:
            payload["params"] = params
        result, headers = http(port, "/mcp", payload, token, **kwargs)
        if "error" in result:
            raise UpgradeError("MCP request failed: " + method)
        return result.get("result", {}), headers
    init, headers = rpc("initialize", 1, {"protocolVersion": "2025-03-26",
                        "capabilities": {}, "clientInfo": {"name": "safe-upgrade", "version": "1"}})
    opts = {"session": headers.get("Mcp-Session-Id"), "protocol": init.get("protocolVersion")}
    rpc("notifications/initialized", **opts)
    result, _ = rpc("tools/call", 2, {"name": "agentdock_context", "arguments": {}}, **opts)
    if result.get("isError"):
        raise UpgradeError("agentdock_context failed")
    candidates = [result.get("structuredContent"), result]
    for entry in result.get("content", []):
        if entry.get("type") == "text":
            try:
                candidates.append(json.loads(entry["text"]))
            except (ValueError, KeyError):
                pass
    for value in candidates:
        if isinstance(value, dict):
            v = value.get("runtime", {}).get("version")
            if isinstance(v, str) and TAG.fullmatch("v" + v.lstrip("v")):
                return "v" + v.lstrip("v")
    raise UpgradeError("Could not verify version from agentdock_context")


def poll_stamp():
    pid = int((RUNTIME / "tunnel-client.pid").read_text().strip())
    if pid <= 1:
        raise UpgradeError("Invalid tunnel PID.")
    if platform.system() == "Windows":
        script = ROOT / "scripts/windows-runtime-checks.ps1"
        # Existing Windows verifier checks executable identity, listener and timestamp.
        expr = ". '%s'; if (-not (Test-ControlPlaneConnected -RuntimeDir '%s')) { exit 1 }" % (
            str(script).replace("'", "''"), str(RUNTIME).replace("'", "''"))
        run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", expr])
    else:
        exe = RUNTIME / "bin" / "tunnel-client"
        if platform.system() == "Linux":
            valid = Path("/proc/%d/exe" % pid).resolve(strict=True) == exe.resolve(strict=True)
        else:
            valid = run(["ps", "-p", str(pid), "-o", "comm="]) == str(exe)
        if not valid:
            raise UpgradeError("Tunnel PID does not identify the installed executable.")
        owners = set(run(["lsof", "-n", "-iTCP:8080", "-sTCP:LISTEN", "-t"]).splitlines())
        if owners != {str(pid)}:
            raise UpgradeError("Cannot attribute metrics to this tunnel.")
    text, _ = http(8080, "/metrics")
    matches = re.findall(r"^commands_poll_last_successful_timestamp_seconds(?:\{[^}]*\})?\s+([0-9.eE+-]+)\s*$", text, re.M)
    return max([float(x) for x in matches], default=0)


def wait_ready(port, token, version, since, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if mcp_version(port, token) == version and since <= poll_stamp() <= time.time() + 5:
                return
        except Exception:
            pass
        time.sleep(2)
    raise UpgradeError("Authenticated MCP version or fresh tunnel control-plane poll not verified.")


def stage_macos(version, destination):
    # Official new releases ship the Core in a signed DMG, not a tarball.
    spec = importlib.util.spec_from_file_location("release_download", ROOT / "scripts/download-release.py")
    dl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dl)
    with tempfile.TemporaryDirectory(prefix="macos-release-", dir=str(destination.parent)) as tmp:
        temp = Path(tmp)
        metadata = temp / "release.json"
        dl.fetch(dl.release_url("uvwt/agentdock", version), metadata)
        release = dl.parse_release(metadata)
        if release["tag_name"] != version:
            raise UpgradeError("Unexpected release version.")
        assets = [a for a in release["assets"] if a.get("name") == "AgentDock-macos-universal.dmg"]
        if len(assets) != 1:
            run([sys.executable, str(ROOT / "scripts/download-release.py"), "agentdock",
                 str(destination), "--force"], env=dict(os.environ, AGENTDOCK_VERSION=version), timeout=1500)
            return
        asset = assets[0]
        dmg = temp / asset["name"]
        checksum = dl.expected_digest(release, asset, "uvwt/agentdock", temp)
        dl.fetch(dl.asset_url(asset, "uvwt/agentdock"), dmg, archive=True)
        dl.verify_digest(dmg, checksum)
        mount = temp / "mounted"
        mount.mkdir()
        run(["hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", str(mount), str(dmg)])
        try:
            app = mount / "AgentDock.app"
            if not app.is_dir() or app.is_symlink():
                raise UpgradeError("Expected AgentDock.app missing from verified disk image.")
            run(["codesign", "--verify", "--deep", "--strict", str(app)])
            # Official release workflow explicitly validates Contents/Helpers/agentdock.
            # Avoid the similarly named GUI executable on case-insensitive macOS volumes.
            core = app / "Contents/Helpers/agentdock"
            if not core.is_file() or core.is_symlink() or not os.access(core, os.X_OK):
                raise UpgradeError("Official standalone Core is missing from disk image.")
            run(["codesign", "--verify", "--strict", str(core)])
            shutil.copy2(core, destination)
        finally:
            run(["hdiutil", "detach", str(mount)])


def smoke_native(exe, version):
    # Isolated local process: never supply production state, workspace or token.
    with tempfile.TemporaryDirectory(prefix="agentdock-smoke-") as tmp:
        home = Path(tmp)
        state, workspace = home / "state", home / "workspace"
        state.mkdir()
        workspace.mkdir()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        token = uuid.uuid4().hex + uuid.uuid4().hex
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTDOCK_")}
        env.update(HOME=tmp, USERPROFILE=tmp, AGENTDOCK_HOME=str(state),
                   AGENTDOCK_DEFAULT_DIR=str(workspace), AGENTDOCK_HOST="127.0.0.1",
                   AGENTDOCK_PORT=str(port), AGENTDOCK_AUTH_TOKEN=token,
                   AGENTDOCK_OAUTH_ENABLED="false")
        with (home / "smoke.log").open("wb") as output:
            proc = subprocess.Popen([str(exe)], cwd=workspace, env=env, stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=output)
            try:
                deadline = time.monotonic() + 30
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        if mcp_version(port, token) == version:
                            return
                    except Exception:
                        pass
                    time.sleep(.5)
                raise UpgradeError("Isolated native Core failed authenticated MCP smoke test.")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)


def file_digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


class Docker:
    def __init__(self, mode, backup, version):
        self.mode, self.backup, self.version = mode, backup, version
        self.prefix = ["wsl.exe", "-u", "root", "--exec", "docker"] if mode == "docker-wsl" else ["docker"]
        info = json.loads(self.d("inspect", CONTAINER))[0]
        if not info["State"]["Running"]:
            raise UpgradeError("Existing container is not running.")
        self.old_id = info["Image"]
        labels = info["Config"]["Labels"]
        self.project = labels.get("com.docker.compose.project")
        files = labels.get("com.docker.compose.project.config_files", "").split(",")
        if not self.project or not all(files):
            raise UpgradeError("Container was not created by identifiable Compose project.")
        # Only trust the installed project's known Compose files, not arbitrary paths.
        allowed = {self.host_path(RUNTIME / n) for n in
                   ("compose.yaml", "compose.local.yaml", "compose.effective.json", PIN,
                    "compose.upgrade.active.json")}
        if any(f not in allowed for f in files):
            raise UpgradeError("Active Compose files differ from this deployment; refusing to switch.")
        self.base = json.loads(self.compose(files, "config", "--format", "json"))
        if self.base["services"]["agentdock"].get("container_name") != CONTAINER:
            raise UpgradeError("Resolved Compose service does not match running container.")
        mounts = {}
        for mount in info["Mounts"]:
            target = mount["Destination"]
            if target in mounts:
                raise UpgradeError("Duplicate running mount target; refusing unsafe migration.")
            mounts[target] = mount
        self.volumes = []
        for target in sorted(VOL_TARGETS):
            m = mounts.get(target, {})
            if m.get("Type") != "volume" or not m.get("Name"):
                raise UpgradeError("Expected named state volumes missing; refusing unsafe migration.")
            self.volumes.append(m["Name"])
        if len(set(self.volumes)) != 2:
            raise UpgradeError("State volumes unexpectedly overlap.")
        # Refuse drift between running mounts and resolved config, including workspace bindings.
        declared = self.base["services"]["agentdock"].get("volumes", [])
        expected = {}
        for m in declared:
            if not isinstance(m, dict) or m.get("type") not in ("bind", "volume"):
                raise UpgradeError("Unsupported Compose mount.")
            src = m["source"]
            if m["type"] == "volume":
                src = self.base["volumes"][src].get("name", self.project + "_" + src)
            target = m["target"]
            if target in expected:
                raise UpgradeError("Duplicate resolved Compose mount target.")
            expected[target] = (m["type"], src, not m.get("read_only", False))
        actual = {k: (m["Type"], m.get("Name") if m["Type"] == "volume" else m["Source"], m["RW"])
                  for k, m in mounts.items()}
        # Docker Desktop translates Windows drive paths into /run/desktop/mnt/host/<drive>.
        # Normalize only that exact pair of representations and retain all other checks.
        if not mounts_match(expected, actual, self.mode):
            raise UpgradeError("Running mounts differ from resolved Compose; apply/verify configuration first.")
        svc = self.base["services"]["agentdock"]
        running_env = dict(v.split("=", 1) for v in info["Config"]["Env"] if "=" in v)
        if any(running_env.get(k) != str(v) for k, v in svc.get("environment", {}).items()):
            raise UpgradeError("Running environment differs from Compose; apply/verify configuration first.")
        if str(svc.get("user", "")) != str(info["Config"].get("User", "")):
            raise UpgradeError("Running user differs from Compose.")
        image = svc["image"]
        if not image.startswith(REPO + ":") and not image.startswith(REPO + "@"):
            # Subsequent upgrades can run an immutable local rollback tag.
            if not image.startswith("agentdock-secure-tunnel-backup:"):
                raise UpgradeError("Custom image; cannot infer a compatible official image.")
        flavor = image.split(":")[-1]
        # Preserve variant on repeated digest-pinned upgrades using original tag metadata.
        previous = RUNTIME / PIN
        if previous.exists():
            flavor = json.loads(previous.read_text(encoding="utf-8")).get("x-agentdock-flavor", flavor)
        self.flavor = next((f for f in ("dev-", "browser-") if flavor.startswith(f)), "")
        self.target = REPO + ":" + self.flavor + version
        self.old_tag = "agentdock-secure-tunnel-backup:" + backup.name
        self.active = RUNTIME / "compose.upgrade.active.json"
        self.pin = RUNTIME / PIN
        self.mutated = False
        self.snapshot_ready = False
        self.recreated = False
        if any(m["Type"] == "volume" and k not in VOL_TARGETS for k, m in mounts.items()):
            raise UpgradeError("Additional named volumes require a dedicated backup policy.")

    def host_path(self, path):
        if self.mode == "docker-wsl":
            return run(["wsl.exe", "-u", "root", "--exec", "wslpath", "-a", str(path)])
        return str(path)

    def d(self, *args, **kw):
        return run(self.prefix + list(args), **kw)

    def compose(self, files, *args):
        options = ["compose", "-p", self.project]
        for f in files:
            options.extend(["-f", f])
        return self.d(*options, *args, timeout=300)

    def prepare(self):
        self.d("tag", self.old_id, self.old_tag)
        self.d("pull", self.target, timeout=1800)
        info = json.loads(self.d("image", "inspect", self.target))[0]
        digests = [x for x in info.get("RepoDigests", []) if x.startswith(REPO + "@sha256:")]
        if len(digests) != 1:
            raise UpgradeError("Could not lock pulled image to its registry digest.")
        self.new_image = digests[0]
        if not version_matches(self.d("run", "--rm", "--network", "none", "--entrypoint",
                                      "agentdock", self.new_image, "--version"), self.version):
            raise UpgradeError("Candidate image version mismatch.")
        atomic_json(self.backup / "compose.before.json", self.base)
        atomic_json(self.backup / "docker-recovery.json",
                    {"project": self.project, "old_image": self.old_tag, "volumes": self.volumes,
                     "new_image": self.new_image, "mode": self.mode})
        self.smoke()
        log("Candidate verified and rollback image retained.")

    def smoke(self):
        # Fresh anonymous state; no production volumes, token, or bind mounts.
        name = "agentdock-upgrade-check-" + self.backup.name
        token = uuid.uuid4().hex + uuid.uuid4().hex
        try:
            self.d("run", "-d", "--name", name, "-p", "127.0.0.1::8765",
                   "-e", "AGENTDOCK_AUTH_TOKEN=" + token,
                   "-e", "AGENTDOCK_OAUTH_ENABLED=false",
                   "-e", "AGENTDOCK_HOST=0.0.0.0", self.new_image)
            address = self.d("port", name, "8765/tcp")
            match = re.fullmatch(r"127\.0\.0\.1:(\d+)", address)
            if not match:
                raise UpgradeError("Candidate is not bound to an isolated loopback port.")
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                try:
                    if mcp_version(int(match[1]), token) == self.version:
                        return
                except Exception:
                    pass
                time.sleep(1)
            raise UpgradeError("Isolated candidate failed authenticated MCP smoke test.")
        finally:
            self.d("rm", "-f", "-v", name)


    def volume(self, name, index, restore=False):
        path = self.backup / ("volume-%d.tar" % index)
        if restore:
            checksum = path.with_suffix(".sha256").read_text().strip()
            if file_digest(path) != checksum:
                raise UpgradeError("Volume backup checksum mismatch; refusing restoration.")
            with path.open("rb") as f:
                self.d("run", "--rm", "-i", "--network", "none", "--user", "0:0",
                       "--mount", "type=volume,source=%s,target=/data" % name,
                       "--entrypoint", "/bin/sh", self.old_tag, "-ec",
                       "find /data -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +; tar -xpf - -C /data",
                       stdin=f, timeout=600)
        else:
            with path.open("wb") as f:
                self.d("run", "--rm", "--network", "none", "--user", "0:0",
                       "--mount", "type=volume,source=%s,target=/data,readonly" % name,
                       "--entrypoint", "tar", self.old_tag, "-cpf", "-", "-C", "/data", ".",
                       stdout=f, timeout=600)
                f.flush()
                os.fsync(f.fileno())
            # Ensure archive is readable before permitting any new process to migrate state.
            import tarfile
            with tarfile.open(path, "r:") as archive:
                for member in archive:
                    if member.isreg():
                        # Validate that tar can seek to the end of each regular file.
                        stream = archive.extractfile(member)
                        if member.size:
                            stream.seek(member.size - 1)
                            if len(stream.read(1)) != 1:
                                raise UpgradeError("Incomplete volume backup.")
                        stream.close()
            path.with_suffix(".sha256").write_text(file_digest(path))

    def start_image(self, image):
        # Use the exact pre-upgrade resolved service config, not a newly generated config.
        cfg = json.loads(json.dumps(self.base))
        svc = cfg["services"]["agentdock"]
        svc["image"], svc["pull_policy"] = image, "never"
        # Compose interpolates even JSON string values; preserve resolved literal dollars.
        def escape(value):
            if isinstance(value, str):
                return value.replace("$", "$$")
            if isinstance(value, list):
                return [escape(v) for v in value]
            if isinstance(value, dict):
                return {k: escape(v) for k, v in value.items()}
            return value
        atomic_json(self.active, escape(cfg))
        self.compose([self.host_path(self.active)], "up", "-d", "--no-deps",
                     "--force-recreate", "--pull", "never", "agentdock")

    def switch(self):
        for volume in self.volumes:
            owners = set(self.d("ps", "--filter", "volume=" + volume, "--format", "{{.Names}}").splitlines())
            if owners != {CONTAINER}:
                raise UpgradeError("State volume has unexpected active users.")
        self.mutated = True
        self.d("stop", "--time", "20", CONTAINER, timeout=45)
        for i, name in enumerate(self.volumes):
            self.volume(name, i)
        self.snapshot_ready = True
        atomic_json(self.backup / "snapshot.complete.json", {"volumes": self.volumes})
        self.recreated = True
        self.start_image(self.new_image)

    def pin_image(self, image):
        atomic_json(self.pin, {"services": {name: {"image": image, "pull_policy": "never"} for name in ("agentdock", "agentdock-init")},
                               "x-agentdock-flavor": self.flavor})
        # Active Compose config remains on disk because Docker records its path.

    def commit(self):
        self.pin_image(self.new_image)

    def rollback(self):
        if not self.mutated:
            return
        if not self.recreated:
            # No new code has run; original container and its state are intact.
            self.d("start", CONTAINER)
            return
        # A failed recreate may have already removed the old container.
        ids = self.d("ps", "-a", "--filter", "name=^/" + CONTAINER + "$", "--format", "{{.ID}}")
        if ids:
            self.d("stop", "--time", "20", CONTAINER, timeout=45)
        if not self.snapshot_ready:
            raise UpgradeError("No complete state backup; manual recovery required.")
        for i in range(len(self.volumes)):
            path = self.backup / ("volume-%d.tar" % i)
            if file_digest(path) != path.with_suffix(".sha256").read_text().strip():
                raise UpgradeError("Volume backup checksum mismatch; refusing restoration.")
        for i, name in enumerate(self.volumes):
            self.volume(name, i, restore=True)
        self.start_image(self.old_tag)
        self.pin_image(self.old_tag)


class Native:
    def __init__(self, backup, version, binary, sha256):
        self.backup, self.version, self.binary, self.sha256 = backup, version, binary, sha256
        self.windows = platform.system() == "Windows"
        self.exe = RUNTIME / "bin" / ("agentdock.exe" if self.windows else "agentdock")
        self.home = RUNTIME / "agentdock-home"
        self.pidfile = RUNTIME / "agentdock-native.pid"
        self.staged = backup / self.exe.name
        self.old = backup / ("old-" + self.exe.name)
        self.mutated = self.snapshot_ready = self.replaced = False
        if self.exe.is_symlink() or self.home.is_symlink() or not self.home.is_dir():
            raise UpgradeError("Unsupported native runtime layout.")
        live_pid = self.pid()
        self.assert_independent(live_pid)
        status = self.launch("status")
        if not re.search(r"Config Applied\s*:\s*YES\b", status):
            raise UpgradeError("Native config drift; apply and verify before upgrading.")

    def assert_independent(self, live_pid):
        # The worker must not be a descendant of the process it is replacing.
        # In particular, executing directly through AgentDock MCP is unsafe.
        pid = os.getpid()
        seen = set()
        while pid > 1 and pid not in seen:
            if pid == live_pid:
                raise UpgradeError("Upgrade must run in an independent host terminal, not through this Core.")
            seen.add(pid)
            if self.windows:
                parent = self.ps("(Get-CimInstance Win32_Process -Filter 'ProcessId=%d').ParentProcessId" % pid)
            else:
                parent = run(["ps", "-p", str(pid), "-o", "ppid="])
            if not parent.strip().isdigit():
                raise UpgradeError("Cannot establish independent host process ancestry.")
            pid = int(parent)

    def ps(self, expression):
        return run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", expression])

    def pid(self):
        p = int(self.pidfile.read_text().strip())
        if p <= 1:
            raise UpgradeError("Invalid native PID.")
        if self.windows:
            path = self.ps("(Get-Process -Id %d -ErrorAction Stop).Path" % p)
            valid = os.path.normcase(path) == os.path.normcase(str(self.exe))
        elif platform.system() == "Linux":
            valid = Path("/proc/%d/exe" % p).resolve(strict=True) == self.exe.resolve(strict=True)
        else:
            # Full executable path is the launcher's argv[0].
            path = run(["ps", "-p", str(p), "-o", "comm="])
            valid = path == str(self.exe)
        if not valid:
            raise UpgradeError("Native PID does not identify the installed executable.")
        return p

    def prepare(self):
        shutil.copy2(self.exe, self.old)
        if self.binary:
            if not self.sha256 or not re.fullmatch("[0-9a-fA-F]{64}", self.sha256):
                raise UpgradeError("Explicit binary requires a trusted SHA-256.")
            shutil.copy2(self.binary, self.staged)
            if file_digest(self.staged) != self.sha256.lower():
                raise UpgradeError("Candidate SHA-256 mismatch.")
        elif platform.system() == "Darwin":
            stage_macos(self.version, self.staged)
        elif platform.system() == "Linux":
            env = dict(os.environ, AGENTDOCK_VERSION=self.version)
            run([sys.executable, str(ROOT / "scripts/download-release.py"), "agentdock",
                 str(self.staged), "--force"], env=env, timeout=1500)
        else:
            raise UpgradeError("Desktop installer is not a standalone Core release. Supply verified --binary and --sha256; no live changes made.")
        if not self.windows:
            self.staged.chmod(0o700)
        if not version_matches(run([str(self.staged), "--version"], timeout=15), self.version):
            raise UpgradeError("Candidate executable version mismatch.")
        smoke_native(self.staged, self.version)
        log("Candidate verified and old executable retained.")

    def stop(self):
        p = self.pid()
        if self.windows:
            self.ps("Stop-Process -Id %d -Force -ErrorAction Stop; Wait-Process -Id %d -Timeout 15 -ErrorAction SilentlyContinue" % (p, p))
        else:
            os.kill(p, signal.SIGTERM)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    state = run(["ps", "-p", str(p), "-o", "stat="])
                    if state.startswith("Z"):
                        break
                except UpgradeError:
                    break
                time.sleep(.3)
            else:
                raise UpgradeError("Native process did not stop.")
        self.pidfile.unlink(missing_ok=True)

    def launch(self, command):
        env = dict(os.environ, AGENTDOCK_UPGRADE_INTERNAL="1")
        if self.windows:
            return run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                 str(ROOT / "scripts/windows.ps1"), command], timeout=90, env=env)
        return run(["bash", str(ROOT / "scripts/agentdock.sh"), command], timeout=90, env=env)

    def start(self):
        self.launch("upgrade-native-start")

    def replace(self, source):
        temp = self.exe.with_name(self.exe.name + ".upgrade")
        shutil.copy2(source, temp)
        os.replace(temp, self.exe)

    def switch(self):
        self.mutated = True
        self.stop()
        shutil.copytree(self.home, self.backup / "home", symlinks=True)
        self.snapshot_ready = True
        self.replaced = True
        self.replace(self.staged)
        self.start()

    def commit(self):
        pass

    def rollback(self):
        if not self.mutated:
            return
        if self.replaced:
            if self.pidfile.exists():
                p = int(self.pidfile.read_text().strip())
                try:
                    os.kill(p, 0) if not self.windows else self.ps("Get-Process -Id %d -ErrorAction Stop | Out-Null" % p)
                except (ProcessLookupError, UpgradeError):
                    self.pidfile.unlink()
                else:
                    self.stop()
            if not self.snapshot_ready:
                raise UpgradeError("No complete native state backup.")
            failed = self.home.with_name("agentdock-home.failed-" + self.backup.name)
            self.home.rename(failed)
            shutil.copytree(self.backup / "home", self.home, symlinks=True)
            self.replace(self.old)
        self.start()


def transaction(backend, verify_new, verify_old, journal):
    backend.prepare()
    journal("prepared")
    try:
        journal("switching")
        backend.switch()
        verify_new()
        backend.commit()
        journal("committed")
    except BaseException:
        # Disk/logging failure must not prevent an attempted service restoration.
        def best_effort(state):
            try:
                journal(state)
            except BaseException:
                log("WARNING: transaction journal could not be updated: " + state)
        best_effort("rolling-back")
        try:
            backend.rollback()
            verify_old()
        except BaseException:
            best_effort("rollback-failed")
            raise UpgradeError("Rollback not verified; use retained backup and host console.") from None
        best_effort("rolled-back")
        raise UpgradeError("Upgrade failed; original version restored and verified.") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="Explicit stable version, e.g. v1.2.0")
    parser.add_argument("--binary", type=Path, help="Trusted native Core executable, not installer")
    parser.add_argument("--sha256", help="Trusted SHA-256 of explicit native executable")
    args = parser.parse_args()
    if args.sha256 and not args.binary:
        parser.error("--sha256 requires --binary.")
    if not TAG.fullmatch(args.version):
        parser.error("Explicit vX.Y.Z required; mutable latest is not accepted.")
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        parser.error("Run on the host, not from inside the AgentDock container.")
    if os.name != "nt":
        os.umask(0o077)
    # Linux supervisor and upgrade share a non-inherited advisory file lock.
    lifecycle = None
    if platform.system() == "Linux":
        import fcntl
        try:
            lifecycle = (RUNTIME / "lifecycle.lock").open("a")
            fcntl.flock(lifecycle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            parser.error("Lifecycle operation in progress or runtime unavailable; retry from host.")
    lock = RUNTIME / "upgrade.lock"
    try:
        lock.mkdir()
    except FileExistsError:
        parser.error("Upgrade lock exists; inspect prior transaction before removing it.")
    except OSError:
        parser.error("Existing installation directory is unavailable; run from the deployed project.")
    keep_lock = False
    def interrupted(signum, frame):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, interrupted)
    try:
        port = port_from_profile()
        token = (RUNTIME / "agentdock.token").read_text().strip()
        if not token:
            raise UpgradeError("Existing authentication token missing.")
        old = mcp_version(port, token)
        stamp = poll_stamp()
        if not time.time() - 120 <= stamp <= time.time() + 5:
            raise UpgradeError("No recent tunnel control-plane poll; refusing to interrupt service.")
        if old == args.version:
            log("Already on requested version; no change.")
            return 0
        mode = (RUNTIME / "deployment.txt").read_text().strip()
        backup = RUNTIME / "upgrades" / uuid.uuid4().hex
        backup.mkdir(parents=True, mode=0o700)
        # All snapshots stay local and ignored by Git; may contain credentials.
        for name in ("agentdock.token", "tunnel-profile.yaml", "deployment.txt",
                     "compose.yaml", "compose.local.yaml", PIN):
            path = RUNTIME / name
            if path.is_file():
                shutil.copy2(path, backup / name)
        shutil.copy2(ROOT / "config.yaml", backup / "config.yaml")
        def journal(state):
            atomic_json(backup / "transaction.json", {"state": state, "old": old,
                        "target": args.version, "mode": mode})
            log("Upgrade state: " + state)
        if mode in ("docker", "docker-wsl", "docker-windows"):
            if args.binary or args.sha256:
                raise UpgradeError("Native executable options do not apply to Docker.")
            backend = Docker(mode, backup, args.version)
        elif mode == "native":
            backend = Native(backup, args.version, args.binary, args.sha256)
        else:
            raise UpgradeError("Unknown deployment mode.")
        log("Backup: " + str(backup))
        journal("preparing")
        transaction(backend,
                    lambda: wait_ready(port, token, args.version, time.time()),
                    lambda: wait_ready(port, token, old, time.time()), journal)
        log("Upgrade complete. Verify a fresh ChatGPT tool call; refresh connector schema if changed.")
        return 0
    except (Exception, KeyboardInterrupt) as e:
        keep_lock = isinstance(e, UpgradeError) and str(e).startswith("Rollback not verified")
        log("ERROR: " + (str(e) if isinstance(e, UpgradeError) else type(e).__name__))
        return 1
    finally:
        if not keep_lock:
            lock.rmdir()
        if lifecycle is not None:
            lifecycle.close()


if __name__ == "__main__":
    sys.exit(main())
