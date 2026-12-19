import datetime as dt
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from pbdata import timeutil
from scripts import ops_bootstrap as ops


class BootstrapTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cron = self.root / "crontab"
        self.state = self.root / "private ops"
        self.backups = self.root / "backup"
        self.paths = self.cron, self.state, self.backups
        self.args = ["--state-dir", str(self.state), "--backup-dir", str(self.backups),
                     "--crontab-file", str(self.cron), "--no-proxy-check"]
        guard = patch.object(ops.subprocess, "run", side_effect=AssertionError("live crontab"))
        guard.start()
        self.addCleanup(guard.stop)

    def invoke(self, code, *flags):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(code, ops.main([*self.args, *flags]))
        self.assertNotIn("unrelated", out.getvalue())
        return json.loads(out.getvalue())

    def test_read_only_then_reset_repair_and_idempotency(self):
        self.assertEqual(5, len(self.invoke(1)["cron"]["missing"]))
        self.assertEqual([], list(self.root.iterdir()))
        original = (b"# unrelated # pb-qwen-bot\r\nMAILTO=\"\"\nLABEL=unrelated # pb-qwen-bot\n\n0 1 * * * /srv/unrelated/daily.sh\n"
                    b"@reboot /opt/unrelated # pb-handoff-daemon-extra\n")
        self.cron.write_bytes(original)
        self.assertTrue(self.invoke(0, "--apply")["cron_changed"])
        installed = self.cron.read_bytes()
        self.assertTrue(installed.startswith(original))
        self.assertEqual(5, len(installed[len(original):].splitlines()))
        self.assertIn(b"--provider deepseek", installed)
        self.assertIn(b"--no-deploy --alerts-dry-run", installed)
        self.assertNotIn(b"--send-alerts", installed)
        for name in (".", "tmp", "pycache", "run_daily.sh"):
            self.assertEqual(0o700, stat.S_IMODE((self.state / name).stat().st_mode))
        self.assertEqual(ops.WRAPPER, (self.state / "run_daily.sh").read_bytes())
        for phase, data in (("before", original), ("after", installed)):
            path, = self.backups.glob("*_" + phase + ".txt")
            self.assertEqual(data, ops.verify_backup(path))
        for path in self.backups.iterdir():
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*")}
        self.assertTrue(self.invoke(0, "--check")["backup"]["fresh"])
        self.assertFalse(self.invoke(0, "--apply")["cron_changed"])
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.root.rglob("*")})

        self.cron.unlink()
        (self.state / "tmp").rmdir()
        (self.state / "run_daily.sh").unlink()
        self.state.chmod(0o755)
        self.assertFalse(self.invoke(1)["state"]["ok"])
        self.assertTrue(self.invoke(0, "--apply")["cron_changed"])
        self.assertEqual(installed[len(original):], self.cron.read_bytes())

    def test_repair_only_managed_duplicates_and_drift(self):
        expected = ops.manifest(self.state)
        lines = [
            "20 4 * * * bash /workspace/pitchboard-data-main/scripts/daily.sh",
            "20 4 * * * /srv/unrelated/daily.sh",
            expected["pb-qwen-bot"].replace("deepseek", "qwen"),
            expected["pb-qwen-bot"],
            expected["pb-handoff-daemon"].replace("--no-deploy", "--deploy"),
            "15 6 * * * /srv/unrelated # pitchboard-llm-shadow-extra",
        ]
        self.cron.write_text("\n".join(lines))
        drift = self.invoke(1)["cron"]
        self.assertEqual(["pb-qwen-bot"], drift["duplicates"])
        self.assertIn("pb-handoff-daemon", drift["changed"])
        self.invoke(0, "--apply")
        self.assertCountEqual([lines[1], lines[5], *expected.values()], self.cron.read_text().splitlines())

    def test_backup_failures_stop_or_roll_back_changes(self):
        self.cron.write_bytes(b"@reboot unrelated\n")
        write_backup = ops.backup
        for phase in ("before", "after"):
            def fail(directory, when, data):
                if phase == when:
                    raise OSError("unrelated private message")
                return write_backup(directory, when, data)

            with patch.object(ops, "backup", side_effect=fail):
                self.assertEqual("apply_failed", self.invoke(2, "--apply")["error"])
            self.assertEqual(b"@reboot unrelated\n", self.cron.read_bytes())

    def test_changed_cron_during_backup_is_preserved(self):
        def edit(*args):
            self.cron.write_bytes(b"@reboot unrelated\n")

        with patch.object(ops, "backup", side_effect=edit):
            self.invoke(2, "--apply")
        self.assertEqual(b"@reboot unrelated\n", self.cron.read_bytes())

    def test_stale_or_corrupt_backup_is_reported(self):
        self.invoke(0, "--apply")
        backup, = self.backups.glob("*_after.txt")
        old = (timeutil.utcnow() - dt.timedelta(days=8)).timestamp()
        os.utime(backup, (old, old))
        self.assertFalse(self.invoke(1)["backup"]["fresh"])
        self.assertFalse(self.invoke(0, "--apply")["cron_changed"])
        current = max(self.backups.glob("*_after.txt"))
        current.write_bytes(b"corrupted")
        self.assertEqual("invalid", self.invoke(1)["backup"]["reason"])

    def test_refuse_symlink_or_unexpected_wrapper(self):
        self.state.mkdir(mode=0o700)
        other = self.root / "unrelated"
        other.write_text("custom")
        wrapper = self.state / "run_daily.sh"
        wrapper.symlink_to(other)
        self.invoke(2, "--apply")
        wrapper.unlink()
        wrapper.write_text("custom")
        self.invoke(2, "--apply")
        self.assertEqual("custom", other.read_text())
        self.assertEqual("custom", wrapper.read_text())
        self.assertFalse(self.cron.exists())

    def test_proxy_unavailable_is_bounded_and_does_not_prevent_other_checks(self):
        with patch.object(ops.egress, "preflight", side_effect=OSError("offline")) as probe:
            self.invoke(1)
            probe.assert_not_called()
            result = ops.check(*self.paths)
            probe.assert_called_once_with(timeout=2.0, loopback_port=1080)
        self.assertFalse(result["proxy"]["ok"])
        self.assertEqual(5, len(result["cron"]["missing"]))
        with patch.object(ops.egress.socket, "create_connection", side_effect=OSError) as connect:
            self.assertFalse(ops.proxy_health(True)["ok"])
            connect.assert_called_once_with(("127.0.0.1", 1080), 2.0)

    def test_command_errors_are_not_mistaken_for_an_empty_crontab(self):
        result = subprocess.CompletedProcess([], 1, b"", b"permission denied")
        with patch.object(ops.subprocess, "run", return_value=result) as run:
            with self.assertRaises(OSError):
                ops.apply(None, self.state, self.backups)
            result.stderr = b"no crontab for tester"
            self.assertEqual(b"", ops.cron_read(None))
            for call in run.call_args_list:
                self.assertEqual(["crontab", "-l"], call.args[0])
