"""Offline transaction failure injection; never touches installed runtime."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("safe_upgrade", ROOT / "scripts/safe-upgrade.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class Transactions(unittest.TestCase):
    def test_success(self):
        b, new, old, journal = Mock(), Mock(), Mock(), Mock()
        m.transaction(b, new, old, journal)
        b.prepare.assert_called_once()
        b.switch.assert_called_once()
        b.commit.assert_called_once()
        b.rollback.assert_not_called()
        old.assert_not_called()
        self.assertEqual([c.args[0] for c in journal.call_args_list],
                         ["prepared", "switching", "committed"])

    def test_prepare_failure_leaves_service_alone(self):
        b = Mock()
        b.prepare.side_effect = m.UpgradeError("bad image")
        with self.assertRaises(m.UpgradeError):
            m.transaction(b, Mock(), Mock(), Mock())
        b.switch.assert_not_called()
        b.rollback.assert_not_called()

    def test_switch_health_or_commit_failure_restores_old(self):
        for failure in ("switch", "health", "commit"):
            with self.subTest(failure=failure):
                b, new, old, journal = Mock(), Mock(), Mock(), Mock()
                target = new if failure == "health" else getattr(b, failure)
                target.side_effect = m.UpgradeError("failure")
                with self.assertRaisesRegex(m.UpgradeError, "original version restored and verified"):
                    m.transaction(b, new, old, journal)
                b.rollback.assert_called_once()
                old.assert_called_once()
                self.assertEqual(journal.call_args_list[-1].args, ("rolled-back",))

    def test_failed_rollback_never_claims_success(self):
        b, new, old, journal = Mock(), Mock(), Mock(), Mock()
        new.side_effect = m.UpgradeError("new bad")
        old.side_effect = m.UpgradeError("old bad")
        with self.assertRaisesRegex(m.UpgradeError, "Rollback not verified"):
            m.transaction(b, new, old, journal)
        self.assertEqual(journal.call_args_list[-1].args, ("rollback-failed",))

    def test_journal_failure_does_not_prevent_rollback(self):
        b, new, old = Mock(), Mock(), Mock()
        new.side_effect = m.UpgradeError("bad new")
        def journal(state):
            if state == "rolling-back":
                raise OSError("disk full")
        with self.assertRaisesRegex(m.UpgradeError, "original version restored"):
            m.transaction(b, new, old, journal)
        b.rollback.assert_called_once()
        old.assert_called_once()

    def test_interrupt_rolls_back(self):
        b, old = Mock(), Mock()
        b.switch.side_effect = KeyboardInterrupt
        with self.assertRaisesRegex(m.UpgradeError, "restored"):
            m.transaction(b, Mock(), old, Mock())
        b.rollback.assert_called_once()
        old.assert_called_once()


class DockerRollback(unittest.TestCase):
    def backend(self, backup):
        b = m.Docker.__new__(m.Docker)
        b.backup = backup
        b.mutated = True
        b.recreated = True
        b.snapshot_ready = True
        b.volumes = ["rootvol", "homevol"]
        b.old_tag = "agentdock-secure-tunnel-backup:unit"
        b.new_image = m.REPO + "@sha256:" + "a" * 64
        b.d = Mock(return_value="container-id")
        b.volume = Mock()
        b.start_image = Mock()
        b.pin_image = Mock()
        for i in range(2):
            p = backup / ("volume-%d.tar" % i)
            p.write_bytes(b"test snapshot")
            p.with_suffix(".sha256").write_text(m.file_digest(p))
        return b

    def test_rollback_restores_both_snapshots_and_pins_old_image(self):
        with tempfile.TemporaryDirectory() as d:
            b = self.backend(Path(d))
            b.rollback()
            self.assertEqual([c.args for c in b.volume.call_args_list],
                             [("rootvol", 0), ("homevol", 1)])
            self.assertTrue(all(c.kwargs == {"restore": True} for c in b.volume.call_args_list))
            b.start_image.assert_called_once_with(b.old_tag)
            b.pin_image.assert_called_once_with(b.old_tag)

    def test_corrupt_snapshot_refuses_any_destructive_restore(self):
        with tempfile.TemporaryDirectory() as d:
            b = self.backend(Path(d))
            (b.backup / "volume-1.tar").write_bytes(b"corrupt")
            with self.assertRaisesRegex(m.UpgradeError, "checksum mismatch"):
                b.rollback()
            b.volume.assert_not_called()
            b.start_image.assert_not_called()

    def test_backup_failure_restarts_original_without_recreation(self):
        with tempfile.TemporaryDirectory() as d:
            b = self.backend(Path(d))
            b.recreated = False
            b.rollback()
            b.d.assert_called_once_with("start", m.CONTAINER)
            b.volume.assert_not_called()
            b.start_image.assert_not_called()

    def test_shared_volume_prevents_stop(self):
        with tempfile.TemporaryDirectory() as d:
            b = self.backend(Path(d))
            b.mutated = False
            b.d.return_value = m.CONTAINER + "\nother-container"
            with self.assertRaisesRegex(m.UpgradeError, "unexpected active users"):
                b.switch()
            self.assertFalse(b.mutated)
            self.assertNotIn("stop", [c.args[0] for c in b.d.call_args_list])

    def test_resolved_config_keeps_literal_dollars(self):
        with tempfile.TemporaryDirectory() as d:
            b = self.backend(Path(d))
            b.active = b.backup / "active.json"
            b.base = {"services": {"agentdock": {"environment": {"SECRET": "a$b"},
                      "image": "original"}}}
            b.compose, b.host_path = Mock(), str
            # Call real method, not the Mock assigned by fixture.
            m.Docker.start_image(b, b.new_image)
            cfg = json.loads(b.active.read_text())
            self.assertEqual(cfg["services"]["agentdock"]["environment"]["SECRET"], "a$$b")
            self.assertEqual(cfg["services"]["agentdock"]["pull_policy"], "never")
            self.assertIn("--no-deps", b.compose.call_args.args)


class NativeRollback(unittest.TestCase):
    def test_restore_snapshot_and_binary(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            b = m.Native.__new__(m.Native)
            b.backup = root / "backup"
            b.backup.mkdir()
            b.home = root / "state"
            b.home.mkdir()
            (b.home / "data").write_text("new")
            (b.backup / "home").mkdir()
            (b.backup / "home" / "data").write_text("old")
            b.exe = root / "agentdock"
            b.exe.write_text("new exe")
            b.old = b.backup / "old-agentdock"
            b.old.write_text("old exe")
            b.pidfile = root / "missing.pid"
            b.mutated = b.replaced = b.snapshot_ready = True
            b.start = Mock()
            b.rollback()
            self.assertEqual((b.home / "data").read_text(), "old")
            self.assertEqual(b.exe.read_text(), "old exe")
            self.assertEqual((root / "agentdock-home.failed-backup" / "data").read_text(), "new")
            b.start.assert_called_once()

    def test_refuses_to_replace_ancestor_core(self):
        b = m.Native.__new__(m.Native)
        b.windows = False
        with patch.object(m.os, "getpid", return_value=300), patch.object(m, "run", return_value="200"):
            with self.assertRaisesRegex(m.UpgradeError, "independent host terminal"):
                b.assert_independent(200)

    def test_explicit_binary_checksum_must_match_before_smoke(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            b = m.Native.__new__(m.Native)
            b.exe, b.old, b.binary, b.staged = (root / n for n in ("current", "old", "input", "stage"))
            b.exe.write_text("old")
            b.binary.write_text("new")
            b.sha256 = "0" * 64
            with patch.object(m, "smoke_native") as smoke:
                with self.assertRaisesRegex(m.UpgradeError, "SHA-256 mismatch"):
                    b.prepare()
                smoke.assert_not_called()
            self.assertEqual(b.exe.read_text(), "old")


class WindowsDockerMountTests(unittest.TestCase):
    def test_docker_desktop_bind_paths_match_compose_drive_paths(self):
        self.assertEqual(
            m.windows_docker_source_key("D:/work/chatgpt-workspace"),
            m.windows_docker_source_key("/run/desktop/mnt/host/d/work/chatgpt-workspace"),
        )
        self.assertEqual(
            m.windows_docker_source_key(r"D:\Project\AgentDock"),
            m.windows_docker_source_key("/run/desktop/mnt/host/D/project/agentdock"),
        )

    def test_trailing_separator_and_windows_case_are_equivalent(self):
        self.assertEqual(m.windows_docker_source_key("D:/Project/"),
                         m.windows_docker_source_key("d:\\project"))

    def test_different_drive_or_path_does_not_match(self):
        expected = m.windows_docker_source_key("D:/project")
        self.assertNotEqual(expected, m.windows_docker_source_key("C:/project"))
        self.assertNotEqual(expected, m.windows_docker_source_key("D:/projects"))
        self.assertNotEqual(expected, m.windows_docker_source_key("D:/project-other"))

    def test_rejects_traversal_and_dot_components(self):
        for source in ("D:/project/../secrets", "D:/./project",
                       "/run/desktop/mnt/host/d/project/../secrets",
                       "/run/desktop/mnt/host/d/./project"):
            with self.subTest(source=source), self.assertRaises(m.UpgradeError):
                m.windows_docker_source_key(source)

    def test_rejects_unc_and_unsupported_paths(self):
        for source in (r"\\server\share\project", "//server/share/project",
                       "/mnt/d/project", "/run/desktop/mnt/host/d/projectX/../project",
                       "D:project", "relative/project", "\\?\D:\\project"):
            with self.subTest(source=source), self.assertRaises(m.UpgradeError):
                m.windows_docker_source_key(source)

    def test_docker_desktop_prefix_is_exact_not_prefix_matched(self):
        self.assertNotEqual(
            m.windows_docker_source_key("D:/project"),
            m.windows_docker_source_key("/run/desktop/mnt/host/d/project-extra"),
        )

    def test_matches_home_win_reported_four_mount_configuration(self):
        expected = {
            "/home/agentdock/.agentdock": ("volume", "runtime_agentdock_home", True),
            "/home/agentdock/AgentDock": ("volume", "runtime_agentdock_root", True),
            "/home/agentdock/AgentDock/workspaces/chatgpt-workspace":
                ("bind", "D:/work/chatgpt-workspace", True),
            "/home/agentdock/AgentDock/workspaces/project": ("bind", "D:/project", True),
        }
        actual = {
            "/home/agentdock/.agentdock": ("volume", "runtime_agentdock_home", True),
            "/home/agentdock/AgentDock": ("volume", "runtime_agentdock_root", True),
            "/home/agentdock/AgentDock/workspaces/chatgpt-workspace":
                ("bind", "/run/desktop/mnt/host/d/work/chatgpt-workspace", True),
            "/home/agentdock/AgentDock/workspaces/project":
                ("bind", "/run/desktop/mnt/host/d/project", True),
        }
        self.assertTrue(m.mounts_match(expected, actual, "docker-windows"))

    def test_only_docker_windows_mode_normalizes_bind_sources(self):
        expected = {"/workspace": ("bind", "D:/project", True)}
        actual = {"/workspace": ("bind", "/run/desktop/mnt/host/d/project", True)}
        self.assertTrue(m.mounts_match(expected, actual, "docker-windows"))
        self.assertFalse(m.mounts_match(expected, actual, "docker"))
        self.assertFalse(m.mounts_match(expected, actual, "docker-wsl"))

    def test_mount_target_type_readonly_and_volume_identity_remain_strict(self):
        expected = {
            "/state": ("volume", "runtime_agentdock_home", True),
            "/workspace": ("bind", "D:/project", True),
        }
        actual = {
            "/state": ("volume", "runtime_agentdock_home", True),
            "/workspace": ("bind", "/run/desktop/mnt/host/d/project", True),
        }
        self.assertTrue(m.mounts_match(expected, actual, "docker-windows"))
        for key, changed in (
            ("volume-name", {"/state": ("volume", "other_volume", True),
                              "/workspace": actual["/workspace"]}),
            ("readonly", {"/state": actual["/state"],
                           "/workspace": ("bind", actual["/workspace"][1], False)}),
            ("target", {"/state": actual["/state"],
                         "/different": actual["/workspace"]}),
            ("type", {"/state": actual["/state"],
                      "/workspace": ("volume", "runtime_project", True)}),
        ):
            with self.subTest(change=key):
                self.assertFalse(m.mounts_match(expected, changed, "docker-windows"))


class GuardTests(unittest.TestCase):
    def test_version_exact(self):
        self.assertTrue(m.version_matches("agentdock v1.2.0", "v1.2.0"))
        for value in ["v1.2.01", "v11.2.0", "v1.2.0-beta", "v1.2.0.1"]:
            self.assertFalse(m.version_matches(value, "v1.2.0"))

    def test_old_poll_is_not_success(self):
        with patch.object(m, "mcp_version", return_value="v1.2.0"), \
             patch.object(m, "poll_stamp", return_value=1), \
             patch.object(m.time, "monotonic", side_effect=[0, 0, 100]), \
             patch.object(m.time, "sleep"):
            with self.assertRaises(m.UpgradeError):
                m.wait_ready(8765, "token", "v1.2.0", 50, 90)

    def test_no_tunnel_bootstrap_for_upgrade(self):
        launcher = (ROOT / "agentdock").read_text()
        self.assertLess(launcher.index("safe-upgrade.py"), launcher.index("bootstrap-tunnel.sh"))
        ps = (ROOT / "scripts/windows-entry.ps1").read_text()
        self.assertLess(ps.index("safe-upgrade.py"), ps.index("Configure-TunnelProxy"))

    def test_pin_is_used_after_restart(self):
        self.assertIn("agentdock-upgrade.override.json", (ROOT / "scripts/agentdock.sh").read_text())
        self.assertIn("agentdock-upgrade.override.json", (ROOT / "scripts/windows.ps1").read_text())


if __name__ == "__main__":
    unittest.main()
