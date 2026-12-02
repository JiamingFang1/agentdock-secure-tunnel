"""Offline Linux lifecycle and watchdog tests. No live service is registered."""
import importlib.util
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch, call

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(platform.system() == "Linux", "Linux systemd integration")
class LinuxServiceTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("linux_service", ROOT / "scripts/linux-service.py")
        self.service = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.service)
        temp = tempfile.TemporaryDirectory(prefix="agentdock service ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runtime = self.root / ".runtime"
        self.runtime.mkdir()
        self.unit = self.root / "units" / self.service.UNIT
        self.service.RUNTIME = self.runtime
        self.service.UNIT_FILE = self.unit

    def test_real_unit_contains_nonroot_supervisor_and_boot_target(self):
        s = self.service.unit_text()
        self.assertIn("WantedBy=default.target", s)
        self.assertIn("Restart=on-failure", s)
        self.assertIn("KillMode=control-group", s)
        self.assertIn(" watch", s)
        self.assertIn(" shutdown", s)
        self.assertNotIn("User=root", s)
        self.assertNotIn("Runtime API Key", s)
        self.assertEqual(self.service.quote('/tmp/a b%$'), '"/tmp/a b%%$$"')

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze unavailable")
    def test_systemd_parses_generated_unit(self):
        self.unit.parent.mkdir()
        self.unit.write_text(self.service.unit_text())
        result = subprocess.run(["systemd-analyze", "verify", str(self.unit)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_default_install_enables_and_starts(self):
        s = self.service
        with patch.object(s, "host_supported", return_value=True), \
             patch.object(s, "require_stopped_legacy"), \
             patch.object(s, "ensure_linger"), \
             patch.object(s, "bootstrap") as boot, \
             patch.object(s, "shell") as shell, \
             patch.object(s, "register") as register, \
             patch.object(s, "health_wait") as health:
            self.assertEqual(s.main(["install"]), 0)
            boot.assert_called_once()
            shell.assert_called_once_with("install")
            register.assert_called_once()
            health.assert_called_once()

    def test_registration_enables_user_unit_and_refuses_running_legacy(self):
        s = self.service
        (self.runtime / "deployment.txt").write_text("docker")
        with patch.object(s, "host_supported", return_value=True), \
             patch.object(s, "shell", return_value=subprocess.CompletedProcess([], 0)), \
             patch.object(s, "ensure_linger") as linger, \
             patch.object(s, "systemctl") as ctl:
            with self.assertRaises(s.ServiceError):
                s.register()
            linger.assert_not_called()
            ctl.assert_not_called()
        with patch.object(s, "host_supported", return_value=True), \
             patch.object(s, "shell", return_value=subprocess.CompletedProcess([], 1)), \
             patch.object(s, "ensure_linger"), \
             patch.object(s, "systemctl") as ctl:
            s.register()
            self.assertTrue(self.unit.is_file())
            self.assertEqual(self.unit.stat().st_mode & 0o777, 0o600)
            self.assertEqual(ctl.call_args_list, [call("daemon-reload"), call("enable", "--now", s.UNIT)])

    def test_unsupported_host_or_opt_out_keeps_manual_install(self):
        for supported, args in [(False, ["install"]), (True, ["install", "--no-autostart"])]:
            with self.subTest(supported=supported):
                s = self.service
                with patch.object(s, "host_supported", return_value=supported), \
                     patch.object(s, "bootstrap"), \
                     patch.object(s, "shell") as shell, \
                     patch.object(s, "register") as register:
                    self.assertEqual(s.main(args), 0)
                    shell.assert_called_once_with("install")
                    register.assert_not_called()

    def test_stop_disable_and_apply_do_not_bootstrap(self):
        s = self.service
        self.unit.parent.mkdir()
        self.unit.touch()
        with patch.object(s, "systemctl") as ctl, \
             patch.object(s, "shell", return_value=subprocess.CompletedProcess([], 1)), \
             patch.object(s, "bootstrap") as boot, \
             patch.object(s, "health_wait"), patch.object(s, "command"):
            s.main(["disable"])
            s.main(["stop"])
            s.main(["apply"])
            self.assertEqual(ctl.call_args_list, [
                call("disable", s.UNIT), call("stop", s.UNIT),
                call("stop", s.UNIT), call("start", s.UNIT)])
            boot.assert_not_called()

    def test_upgrade_directory_and_advisory_lock_block_supervisor(self):
        s = self.service
        (self.runtime / "upgrade.lock").mkdir()
        with self.assertRaises(s.ServiceError):
            with s.lifecycle_lock():
                self.fail("upgrade journal must prevent mutation")
        (self.runtime / "upgrade.lock").rmdir()
        with s.lifecycle_lock():
            with self.assertRaises(s.ServiceError):
                with s.lifecycle_lock():
                    self.fail("concurrent lifecycle mutation")
        with s.lifecycle_lock():
            pass

    def test_stale_poll_is_rate_limited_and_unverified_is_not_disconnected(self):
        s = self.service
        now = 1000
        self.assertEqual(s.connection_state(950, now), "CONNECTED")
        self.assertEqual(s.connection_state(None, now), "UNVERIFIED")
        self.assertEqual(s.connection_state(800, now), "UNVERIFIED")
        self.assertFalse(s.should_recover_tunnel(None, now, 0))
        self.assertFalse(s.should_recover_tunnel(900, now, 0))
        self.assertFalse(s.should_recover_tunnel(800, now, 900))
        self.assertTrue(s.should_recover_tunnel(800, now, 500))

    def test_watch_does_not_run_recovery_during_upgrade(self):
        s = self.service
        (self.runtime / "upgrade.lock").mkdir()
        def stop(_):
            (self.runtime / "service-stopping").touch()
        with patch.object(s, "host_supported", return_value=True), \
             patch.object(s, "shell") as shell, \
             patch.object(s.time, "sleep", side_effect=stop):
            s.watch()
            shell.assert_not_called()

    def test_watch_runs_initialization_once_and_recovers_stale_tunnel(self):
        s = self.service
        def stop(_):
            (self.runtime / "service-stopping").touch()
        with patch.object(s, "host_supported", return_value=True), \
             patch.object(s, "shell") as shell, \
             patch.object(s, "poll_timestamp", return_value=100), \
             patch.object(s.time, "time", return_value=1000), \
             patch.object(s.time, "sleep", side_effect=stop):
            s.watch()
            self.assertEqual(shell.call_args_list, [
                call("service-prepare", timeout=240),
                call("service-tick", timeout=240),
                call("service-tunnel-recover", timeout=30)])

    def test_shutdown_marks_stop_and_preserves_upgrade(self):
        s = self.service
        (self.runtime / "upgrade.lock").mkdir()
        with patch.object(s, "shell") as shell:
            s.shutdown()
            self.assertTrue((self.runtime / "service-stopping").exists())
            shell.assert_not_called()
        (self.runtime / "upgrade.lock").rmdir()
        with patch.object(s, "shell") as shell:
            s.shutdown()
            shell.assert_called_once_with("service-stop", timeout=75)


@unittest.skipUnless(platform.system() == "Linux", "Linux procfs and Bash")
class ShellWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runtime = Path(self.temp.name)
        self.source = (ROOT / "scripts/agentdock.sh").read_text().rsplit('case "' + chr(36) + '{1:-help}" in', 1)[0]

    def run_shell(self, body):
        return subprocess.run(["bash", "-c", self.source + "\n" + body],
                              env=dict(os.environ, TEST_RUNTIME=str(self.runtime)),
                              capture_output=True, text=True, timeout=20)

    def test_pid_file_cannot_identify_an_unrelated_process(self):
        (self.runtime / "bin").mkdir()
        shutil.copyfile(shutil.which("sleep"), self.runtime / "bin/tunnel-client")
        (self.runtime / "bin/tunnel-client").chmod(0o700)
        p = subprocess.Popen([str(self.runtime / "bin/tunnel-client"), "60"])
        self.addCleanup(lambda: (p.terminate(), p.wait()) if p.poll() is None else None)
        (self.runtime / "tunnel-client.pid").write_text(str(p.pid))
        r = self.run_shell('''
BIN_DIR="$TEST_RUNTIME/bin"; TUNNEL_PID="$TEST_RUNTIME/tunnel-client.pid"
pid_alive "$TUNNEL_PID"
printf '%s\\n' "$$" > "$TUNNEL_PID"
if pid_alive "$TUNNEL_PID"; then exit 99; fi
terminate_pid "$TUNNEL_PID"
test ! -e "$TUNNEL_PID"
''')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(p.poll())

    def test_recover_tunnel_without_recreating_running_docker_core(self):
        (self.runtime / "deployment.txt").write_text("docker")
        for running, tunnel, expected in [
                ("true", False, ["tunnel-start"]),
                ("false", True, ["compose:up -d --pull never"]),
                ("true", True, [])]:
            with self.subTest(running=running, tunnel=tunnel):
                body = '''
RUNTIME="$TEST_RUNTIME"; MODE_FILE="$RUNTIME/deployment.txt"
load_config() { PORT=18765; }
install_tunnel_client() { :; }
get_token() { echo fake; }
docker_ready() { return 0; }
docker() { echo %s; }
compose_cmd() { echo "compose:$*"; }
pid_alive() { return %s; }
curl() { return 0; }
start_tunnel() { echo tunnel-start; }
service_tick
''' % (running, 0 if tunnel else 1)
                result = self.run_shell(body)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), expected)

    def test_native_failure_recovery_keeps_live_tunnel(self):
        (self.runtime / "deployment.txt").write_text("native")
        result = self.run_shell('''
RUNTIME="$TEST_RUNTIME"; MODE_FILE="$RUNTIME/deployment.txt"
load_config() { PORT=18765; }
install_tunnel_client() { :; }
get_token() { echo fake; }
pid_alive() { [ "$1" = "$TUNNEL_PID" ]; }
start_native() { echo native-start; }
start_tunnel() { echo tunnel-start; }
service_tick
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["native-start"])


if __name__ == "__main__":
    unittest.main()
