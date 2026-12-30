#!/usr/bin/env python3
"""Check Pitchboard's five scheduled jobs. Only --apply repairs local state and cron."""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from pbdata import timeutil
from pbdata.collect import egress
from pbdata.handoff import status

MANIFEST_VERSION = 1
SCRIPTS = "/workspace/pitchboard-data-main/scripts"
DEFAULT_STATE = Path.home() / ".local/state/pitchboard-llm-shadow"
DEFAULT_BACKUP = Path("/workspace/pitchboard/backup")
BACKUP_TTL = dt.timedelta(days=7)
CRON_ENV = {"PATH": os.defpath, "LC_ALL": "C"}  # stable "no crontab" diagnostic
WRAPPER = f"""#!/usr/bin/env bash
set -eu
umask 077
export PB_SHADOW_OPS="$(dirname -- "$0")"
exec bash {SCRIPTS}/llm_extract_shadow_daily.sh
""".encode()


def manifest(state_dir):
    """KST on the box. Keep the legacy script and tag names for the DeepSeek bot."""
    if state_dir == DEFAULT_STATE:
        lock = '"$HOME/.local/state/pitchboard-llm-shadow/cron.lock"'
        wrapper = '"$HOME/.local/state/pitchboard-llm-shadow/run_daily.sh"'
    else:
        if any(c in str(state_dir) for c in "\r\n%\0"):
            raise ValueError("invalid cron path")
        lock = shlex.quote(str(state_dir.absolute() / "cron.lock"))
        wrapper = shlex.quote(str(state_dir.absolute() / "run_daily.sh"))
    prefix = "PATH=/usr/local/bin:/usr/bin:/bin"
    commands = {
        "pitchboard-daily": f"20 4 * * * {prefix} {SCRIPTS}/daily.sh",
        "pitchboard-daemon": f"30 5 * * * {prefix} {SCRIPTS}/daemon_daily.sh",
        "pitchboard-llm-shadow": f"15 6 * * * flock -n {lock} bash {wrapper}",
        "pb-qwen-bot": f"0 11,18 * * * {prefix} {SCRIPTS}/qwen_bot.sh --provider deepseek",
        "pb-handoff-daemon": f"0 13 * * * {prefix} {SCRIPTS}/handoff_daemon.sh --no-deploy --alerts-dry-run",
    }
    return {key: f"{line} # {key}" for key, line in commands.items()}


# Earlier collector entries may predate the tags. Match only a direct invocation
# of a known absolute path, never comments, arbitrary paths or embedded strings.
LEGACY = re.compile(
    r"(?:[\d*,/-]+\s+){5}(?:PATH=\S+\s+)?(?:bash\s+)?" + re.escape(SCRIPTS) +
    r"/(daily|daemon_daily|qwen_bot|handoff_daemon)\.sh(?:\s+--provider (?:qwen|deepseek|codex))?(?:\s+#.*)?$")
TAGS = {"daily": "pitchboard-daily", "daemon_daily": "pitchboard-daemon",
        "qwen_bot": "pb-qwen-bot", "handoff_daemon": "pb-handoff-daemon"}


def reconcile(current, expected):
    """Keep all unmanaged bytes and replace managed entries in place."""
    result, seen, drift, duplicates = [], set(), set(), set()
    for line in current.decode("utf-8", "surrogateescape").splitlines(keepends=True):
        stripped = line.strip()
        # Comments and environment assignments can also contain a managed tag.
        if not stripped or stripped.startswith("#") or re.match(r"\w+\s*=", stripped):
            result.append(line)
            continue
        marker = re.search(r"\s+#\s*([\w-]+)$", stripped)
        tag = marker[1] if marker else None
        if tag not in expected:
            match = LEGACY.fullmatch(stripped)
            if not match:
                result.append(line)
                continue
            tag = TAGS[match[1]]
        if tag in seen:
            duplicates.add(tag)
            continue
        seen.add(tag)
        wanted = expected[tag] + "\n"
        if line != wanted:
            drift.add(tag)
        result.append(wanted)
    missing = [key for key in expected if key not in seen]
    if missing and result and not result[-1].endswith("\n"):
        result.append("\n")
    result.extend(expected[key] + "\n" for key in missing)
    updated = "".join(result).encode("utf-8", "surrogateescape")
    return updated, dict(ok=current == updated, missing=missing, changed=sorted(drift),
                         duplicates=sorted(duplicates))


def cron_read(path):
    if path is not None:
        if path.is_symlink():
            raise OSError("unsafe crontab")
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return b""
    proc = subprocess.run(["crontab", "-l"], capture_output=True, timeout=10, env=CRON_ENV)
    if proc.returncode == 0:
        return proc.stdout
    if proc.returncode == 1 and proc.stderr.strip().startswith(b"no crontab for ") and not proc.stdout:
        return b""
    raise OSError("cannot read crontab")


def cron_write(path, data):
    if path is not None:
        status.atomic_write(path, data)
    else:
        subprocess.run(["crontab", "-"], input=data, capture_output=True, check=True, timeout=10, env=CRON_ENV)


def owned(path, directory):
    info = path.lstat()
    correct_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not correct_type or info.st_uid != os.getuid():
        raise OSError("unsafe file type or owner")
    return info


def state_health(directory, repair=False):
    if directory.resolve() != directory.absolute():
        raise OSError("unsafe state directory")
    issues = []
    for name in (".", "tmp", "pycache", "run_daily.sh"):
        path = directory / name
        folder = name != "run_daily.sh"
        if repair and folder:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            info = owned(path, folder)
        except FileNotFoundError:
            if repair and not folder:
                status.atomic_write(path, WRAPPER)
                info = owned(path, False)
            else:
                issues.append(name + ":missing")
                continue
        if not folder and path.read_bytes() != WRAPPER:
            issues.append(name + ":unexpected")
        elif stat.S_IMODE(info.st_mode) != 0o700:
            if repair:
                path.chmod(0o700)
            else:
                issues.append(name + ":permissions")
    return dict(ok=not issues, issues=issues)


def verify_backup(path):
    checksum = path.with_suffix(".sha256")
    for item in (path, checksum):
        if stat.S_IMODE(owned(item, False).st_mode) != 0o600:
            raise OSError("unsafe backup permissions")
    data = path.read_bytes()
    if checksum.read_bytes() != (hashlib.sha256(data).hexdigest() + "\n").encode():
        raise OSError("backup checksum mismatch")
    return data


def backup(directory, phase, data):
    stamp = timeutil.utcnow().strftime("%Y%m%dT%H%M%SZ")
    # Exclusive creation avoids losing a backup even across multiple resets in one second.
    for suffix in range(1000):
        path = directory / f"crontab_{stamp}_{suffix:03d}_{phase}.txt"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
        except FileExistsError:
            continue
        status.atomic_write(path.with_suffix(".sha256"), (hashlib.sha256(data).hexdigest() + "\n").encode())
        if verify_backup(path) != data:
            raise OSError("backup verification failed")
        return path
    raise OSError("backup name unavailable")


def backup_health(directory, current, now):
    pattern = re.compile(r"crontab_\d{8}T\d{6}Z_\d{3}_after\.txt")
    latest = max((p for p in directory.glob("crontab_*_after.txt") if pattern.fullmatch(p.name)), default=None)
    if latest is None:
        return dict(ok=False, reason="missing")
    saved = verify_backup(latest)
    age = now - dt.datetime.fromtimestamp(latest.stat().st_mtime, timeutil.UTC)
    fresh = -dt.timedelta(seconds=1) <= age <= BACKUP_TTL
    return dict(ok=fresh and saved == current, file=latest.name, fresh=fresh,
                age_seconds=int(age.total_seconds()), matches_cron=saved == current)


def proxy_health(enabled):
    if not enabled:
        return dict(ok=None, status="skipped")
    try:
        egress.preflight(timeout=2.0, loopback_port=1080)
    except OSError:
        return dict(ok=False, status="unavailable")
    return dict(ok=True, status="ready")


CHECK_ERRORS = (OSError, subprocess.SubprocessError, RuntimeError, ValueError)


def check(crontab_file, state_dir, backup_dir, proxy=True, now=None):
    """Report independent checks without returning any raw cron lines or stderr."""
    now = now or timeutil.utcnow()
    try:
        current = cron_read(crontab_file)
        _, cron = reconcile(current, manifest(state_dir))
    except CHECK_ERRORS:
        current = None
        cron = dict(ok=False, reason="unavailable")
    try:
        state = state_health(state_dir)
    except CHECK_ERRORS:
        state = dict(ok=False, reason="unsafe_or_unreadable")
    try:
        saved = backup_health(backup_dir, current, now)
    except CHECK_ERRORS:
        saved = dict(ok=False, reason="invalid")
    checks = dict(cron=cron, state=state, backup=saved, proxy=proxy_health(proxy))
    return dict(manifest_version=MANIFEST_VERSION, ok=all(c["ok"] is not False for c in checks.values()), **checks)


def apply(crontab_file, state_dir, backup_dir):
    expected = manifest(state_dir)
    if not state_health(state_dir, repair=True)["ok"]:
        raise OSError("unexpected wrapper")
    if backup_dir.resolve() != backup_dir.absolute():
        raise OSError("unsafe backup directory")
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if stat.S_IMODE(owned(backup_dir, True).st_mode) & 0o022:
        raise OSError("untrusted backup directory")
    fd = os.open(backup_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = cron_read(crontab_file)
        updated, cron = reconcile(current, expected)
        if cron["ok"]:
            if not backup_health(backup_dir, current, timeutil.utcnow())["ok"]:
                backup(backup_dir, "after", current)
            return False
        backup(backup_dir, "before", current)
        if cron_read(crontab_file) != current:
            raise OSError("concurrent crontab change")
        try:
            cron_write(crontab_file, updated)
            if cron_read(crontab_file) != updated:
                raise OSError("installation mismatch")
            backup(backup_dir, "after", updated)
        except CHECK_ERRORS:
            # Never clobber an intervening edit, even to roll back.
            if cron_read(crontab_file) == updated:
                cron_write(crontab_file, current)
                if cron_read(crontab_file) != current:
                    raise OSError("rollback failed")
            raise
        return True
    finally:
        os.close(fd)


def add_check_args(parser):
    parser.add_argument("--crontab-file", type=Path, help="use a local file instead of the crontab command")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP)
    parser.add_argument("--no-proxy-check", action="store_true")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="read-only (default)")
    mode.add_argument("--apply", action="store_true")
    add_check_args(parser)
    args = parser.parse_args(argv)
    paths = args.crontab_file, args.state_dir, args.backup_dir
    changed = False
    if args.apply:
        try:
            changed = apply(*paths)
        except CHECK_ERRORS as exc:
            print(json.dumps({"ok": False, "error": "apply_failed", "category": type(exc).__name__}))
            return 2
    result = check(*paths, proxy=not args.no_proxy_check)
    print(json.dumps(dict(result, cron_changed=changed), sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
