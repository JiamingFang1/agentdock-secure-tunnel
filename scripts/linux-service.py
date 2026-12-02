#!/usr/bin/env python3
"""Linux systemd user service; never run AgentDock as root."""
import contextlib
import hashlib
import importlib.util
import shutil
import signal
import os
from pathlib import Path
import platform
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ".runtime"
SCRIPT = ROOT / "scripts/agentdock.sh"
UNIT = "agentdock-secure-tunnel-" + hashlib.sha256(os.fsencode(ROOT)).hexdigest()[:12] + ".service"
UNIT_FILE = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "systemd/user" / UNIT


class ServiceError(Exception):
    pass


def host_supported():
    if platform.system() != "Linux" or os.getuid() == 0:
        return False
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return False
    if "microsoft" in platform.release().lower():
        return False
    try:
        return Path("/proc/1/comm").read_text().strip() == "systemd"
    except OSError:
        return False


def command(args, check=True, **kwargs):
    try:
        result = subprocess.run(args, **kwargs)
    except OSError:
        raise ServiceError("Required host command unavailable: " + args[0]) from None
    if check and result.returncode:
        raise ServiceError("Command failed: " + args[0] + " (exit %d)" % result.returncode)
    return result


def systemctl(*args, check=True, **kwargs):
    return command(["systemctl", "--user", *args], check=check, **kwargs)


def shell(*args, check=True, timeout=None, **kwargs):
    argv = ["bash", str(SCRIPT), *args]
    if timeout is None:
        return command(argv, check=check, cwd=ROOT, **kwargs)
    # Kill the whole command group on timeout, not just the shell. A timed-out
    # Compose command must not remain alive after the lifecycle lock is released.
    proc = subprocess.Popen(argv, cwd=ROOT, start_new_session=True, **kwargs)
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        raise
    if check and proc.returncode:
        raise ServiceError("Runtime action failed: " + args[0])
    return subprocess.CompletedProcess(argv, proc.returncode)


@contextlib.contextmanager
def lifecycle_lock():
    """Shared with the safe upgrade; subprocesses cannot inherit this fd."""
    import fcntl
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    with (RUNTIME / "lifecycle.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ServiceError("Lifecycle operation in progress; retry from host.") from None
        if (RUNTIME / "upgrade.lock").exists():
            raise ServiceError("Upgrade transaction in progress; inspect host journal.")
        yield


def quote(value):
    value = str(value)
    if any(ord(c) < 32 for c in value):
        raise ServiceError("Unsupported checkout path.")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def unit_text():
    python = quote(sys.executable)
    script = quote(Path(__file__).resolve())
    return f"""[Unit]
Description=AgentDock Secure Tunnel (user supervisor)
StartLimitIntervalSec=0

[Service]
Type=simple
ExecStart={python} {script} watch
ExecStop={python} {script} shutdown
Restart=on-failure
RestartSec=10
TimeoutStopSec=90
KillMode=control-group
UMask=0077

[Install]
WantedBy=default.target
"""


def linger_state():
    result = command(["loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value"],
                     check=False, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def ensure_linger():
    uid = str(os.getuid())
    if linger_state() != "yes":
        command(["loginctl", "enable-linger", uid], check=False)
    if linger_state() != "yes" and sys.stdin.isatty():
        command(["sudo", "loginctl", "enable-linger", uid], check=False)
    if linger_state() != "yes":
        raise ServiceError("Enable login-independent startup first: sudo loginctl enable-linger " + uid)
    systemctl("show-environment", stdout=subprocess.DEVNULL)


def bootstrap():
    command(["bash", str(ROOT / "scripts/bootstrap-tunnel.sh")], cwd=ROOT)


def require_stopped_legacy():
    if not UNIT_FILE.is_file() and shell("service-running", check=False).returncode == 0:
        raise ServiceError("Existing unmanaged runtime is running. From an independent host terminal, run ./agentdock stop first, then enable/install.")


def register():
    if not host_supported():
        raise ServiceError("Requires a non-root user on a real systemd Linux host (not WSL/container).")
    if not (RUNTIME / "deployment.txt").is_file():
        raise ServiceError("Run ./agentdock install first.")
    require_stopped_legacy()
    ensure_linger()
    UNIT_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = UNIT_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(unit_text(), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(UNIT_FILE)
    finally:
        tmp.unlink(missing_ok=True)
    systemctl("daemon-reload")
    systemctl("enable", "--now", UNIT)


def health_wait():
    # Type=simple confirms the supervisor, not Core/Tunnel readiness.
    for _ in range(45):
        if shell("service-ready", check=False, stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL).returncode == 0:
            status()
            return
        time.sleep(2)
    raise ServiceError("Local Core/Tunnel not ready; supervisor will keep retrying. See ./agentdock logs.")


def poll_timestamp():
    """Reuse the upgrade verifier: identity, listener owner, actual poll metric."""
    if not shutil.which("lsof"):
        return None
    try:
        spec = importlib.util.spec_from_file_location("upgrade_verifier", ROOT / "scripts/safe-upgrade.py")
        verifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verifier)
        stamp = verifier.poll_stamp()
        return stamp if 0 < stamp <= time.time() + 5 else None
    except Exception:
        return None


def connection_state(stamp, now):
    return "CONNECTED" if stamp is not None and now - 120 <= stamp <= now + 5 else "UNVERIFIED"


def should_recover_tunnel(stamp, now, last_recovery):
    # Only restart based on an attributable stale metric; absent metrics are
    # not proof of disconnection. The client handles normal network reconnect.
    return stamp is not None and now - stamp >= 180 and now - last_recovery >= 300


def watch():
    if not host_supported():
        raise ServiceError("Supervisor requires a real non-root systemd Linux host.")
    stop_marker = RUNTIME / "service-stopping"
    stop_marker.unlink(missing_ok=True)
    prepared = False
    last_recovery = 0.0
    next_poll = 0.0
    while not stop_marker.exists():
        try:
            with lifecycle_lock(), supervisor_lock():
                if stop_marker.exists():
                    return
                if not prepared:
                    shell("service-prepare", timeout=240)
                    prepared = True
                shell("service-tick", timeout=240)
                now = time.time()
                if now >= next_poll:
                    next_poll = now + 30
                    if should_recover_tunnel(poll_timestamp(), now, last_recovery):
                        last_recovery = now
                        shell("service-tunnel-recover", timeout=30)
        except (ServiceError, subprocess.TimeoutExpired):
            # Do not touch processes during upgrades; retry transient failures.
            pass
        time.sleep(10)


@contextlib.contextmanager
def supervisor_lock():
    import fcntl
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    with (RUNTIME / "supervisor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def shutdown():
    # Stop a pending watchdog tick before stopping the children. On normal
    # lifecycle commands the caller holds lifecycle.lock; no recursive lock.
    (RUNTIME / "service-stopping").touch()
    with supervisor_lock():
        if not (RUNTIME / "upgrade.lock").exists():
            shell("service-stop", timeout=75)


def status():
    result = shell("status", check=False)
    print("Control Plane : " + connection_state(poll_timestamp(), time.time()))
    if UNIT_FILE.is_file():
        for label, action in (("Autostart", "is-enabled"), ("Supervisor", "is-active")):
            r = systemctl(action, UNIT, check=False, capture_output=True, text=True)
            print(label + " : " + (r.stdout.strip() or "unknown"))
        print("Linger : " + linger_state())
    else:
        print("Autostart : not registered")
    return result.returncode


def main(argv):
    action = argv[0] if argv else "help"
    if action == "watch":
        watch()
    elif action == "shutdown":
        shutdown()
    elif action == "status":
        return status()
    elif action == "enable":
        if not host_supported():
            raise ServiceError("Requires a non-root user on a real systemd Linux host (not WSL/container).")
        with lifecycle_lock():
            register()
        health_wait()
    elif action == "logs" and UNIT_FILE.is_file():
        shell("logs")
        command(["journalctl", "--user", "-u", UNIT, "-n", "50", "--no-pager"], check=False)
    elif action == "disable":
        if UNIT_FILE.is_file():
            with lifecycle_lock():
                systemctl("disable", UNIT)
        print("Autostart disabled (running service unchanged).")
    elif action == "install":
        if argv[1:] not in ([], ["--no-autostart"]):
            raise ServiceError("Usage: ./agentdock install [--no-autostart]")
        auto = host_supported() and "--no-autostart" not in argv
        if UNIT_FILE.is_file() and not auto:
            raise ServiceError("Managed installation exists; use ./agentdock disable to disable boot startup.")
        with lifecycle_lock():
            if auto:
                require_stopped_legacy()
                if UNIT_FILE.is_file() and systemctl("is-active", UNIT, check=False, stdout=subprocess.DEVNULL).returncode == 0:
                    raise ServiceError("Managed runtime is active. Use upgrade for binary upgrades; stop before reinstalling.")
                ensure_linger()
            bootstrap()
            shell("install")
            if auto:
                register()
        if auto:
            health_wait()
        else:
            print("Autostart not registered; run ./agentdock start manually.")
    elif UNIT_FILE.is_file() and action in ("start", "stop", "restart", "apply"):
        with lifecycle_lock():
            if action in ("stop", "restart", "apply"):
                systemctl("stop", UNIT)
                # A previously inactive unit can leave a Docker restart-policy
                # container behind after unexpected power loss.
                if shell("service-running", check=False).returncode == 0:
                    shell("service-stop", timeout=75)
            if action != "stop":
                systemctl("start", UNIT)
        if action != "stop":
            health_wait()
            # The Web Manager stays outside the unit: stop must not kill its HTTP request.
            command([sys.executable, str(ROOT / "scripts/manage.py"), "--ensure-running"], check=False)
    elif action in ("start", "stop", "restart", "apply"):
        with lifecycle_lock():
            if action != "stop":
                bootstrap()
            return shell(*argv, check=False).returncode
    else:
        return shell(*argv, check=False).returncode
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ServiceError, OSError, subprocess.TimeoutExpired) as e:
        print("ERROR: " + (str(e) if isinstance(e, ServiceError) else type(e).__name__), file=sys.stderr)
        sys.exit(1)
