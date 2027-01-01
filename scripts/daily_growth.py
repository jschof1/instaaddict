#!/usr/bin/env python3
"""One bounded Instagram session per UK day, with an owned macOS emulator.

Private settings, queue, journals and logs live in accounts/<username>/growth.
This runner never retries a started day, clears a fault, or discovers new targets.
Android startup is retried inside one run, before any Instagram action or
reservation. A run that never got Android ready does not hold later days or
consume its target profiles.
"""
import argparse
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import public_comments

UK = ZoneInfo("Europe/London")
HANDLE = re.compile(r"[a-z0-9_][a-z0-9_.]{0,29}\Z")
STOP = re.compile(
    r"serius block detected|probably block dialog|seems that action is blocked|"
    r"action blocked overlay detected|challenge_required|captcha required|"
    r"we restrict certain activity|confirm you.re human|account has been compromised|"
    r"watchdog.*tier[\s-]*[123]|Traceback \(most recent call last\)|"
    r"App has crashed / has been closed|"
    r"Fail to like post\b|"
    r"Profile grid unavailable after failed post open|"
    r"Could not return from Peek Preview|Can't go back to the profile|"
    r"Multiple consecutive post open failures|Crash saved as", re.I
)
# A running bot is a Python interpreter executing run.py --config; shells that merely mention it are not.
BOT_PROCESS = re.compile(r"\S*python[\d.]*(\s+-\S+)*\s+(\S*/)?run\.py\s+--config\b")
GIB = 1024 ** 3
BOOT_ATTEMPTS = 3
BOOT_TIMEOUT = 240
BOOT_RETRY_PAUSE = 20
SHARED_ADB_PORT = "5037"
MAX_DAILY_FOLLOWS = 10
MAX_DAILY_LIKES = 20


def configured_limits(settings):
    """Validate the operator's daily caps; never infer a larger budget."""
    if (not isinstance(settings, dict)
            or set(settings) != {"dailyFollows", "dailyLikes", "timezone"}
            or settings["timezone"] != "Europe/London"):
        raise ValueError("Unexpected daily settings")
    limits = {"follows": settings["dailyFollows"], "likes": settings["dailyLikes"]}
    for key, maximum in (("follows", MAX_DAILY_FOLLOWS), ("likes", MAX_DAILY_LIKES)):
        if type(limits[key]) is not int or not 1 <= limits[key] <= maximum:
            raise ValueError("Invalid daily " + key + " limit")
    return limits


def read_json(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def write_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w") as out:
        os.chmod(temp, 0o600)
        json.dump(value, out, indent=2)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    os.replace(temp, path)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def now():
    return datetime.now(UK).isoformat()


AVD_CONFIG = Path.home() / ".android/avd/InstaAddict_UKTL.avd/config.ini"


def android_storage_missing():
    """The AVD lives on an external drive; report its path when that drive is not connected."""
    try:
        with AVD_CONFIG.open("rb") as handle:
            handle.read(1)
        return None
    except OSError:
        return str(AVD_CONFIG)


def lid_closed():
    """True only when macOS reports a closed MacBook lid; no lid or no reading does not block a run."""
    try:
        output = subprocess.run(["/usr/sbin/ioreg", "-r", "-k", "AppleClamshellState", "-d", "1"],
                                capture_output=True, text=True, timeout=10, check=True).stdout
    except (subprocess.SubprocessError, OSError):
        return False
    return re.search(r'"AppleClamshellState"\s*=\s*Yes\b', output) is not None


def notify(title, message):
    try:
        subprocess.run(["/usr/bin/osascript", "-e", "display notification " + json.dumps(message) + " with title " + json.dumps(title)],
                       capture_output=True, timeout=10, check=False)
    except (subprocess.SubprocessError, OSError):
        pass


def emulator_ports_in_use():
    """Check the console and transport even if another ADB server owns the device."""
    for port in (5554, 5555):
        with socket.socket() as listener:
            listener.settimeout(0.2)
            if listener.connect_ex(("127.0.0.1", port)) == 0:
                return True
    return False


def daily_totals(sessions, day):
    """Include manual sessions and sessions spanning midnight. Fail closed on bad data."""
    totals = {"follows": 0, "likes": 0}
    ids = set()
    for session in sessions:
        sid = session["id"]
        if sid in ids:
            raise ValueError("Duplicate session IDs require review")
        ids.add(sid)
        start = datetime.fromisoformat(session["start_time"])
        start = start.replace(tzinfo=UK) if start.tzinfo is None else start.astimezone(UK)
        finish_text = session.get("finish_time")
        if finish_text in (None, "None"):
            raise ValueError("Unfinished bot session requires review")
        finish = datetime.fromisoformat(finish_text)
        finish = finish.replace(tzinfo=UK) if finish.tzinfo is None else finish.astimezone(UK)
        if start.date().isoformat() <= day <= finish.date().isoformat():
            for name, field in (("follows", "total_followed"), ("likes", "total_likes")):
                count = session[field]
                if type(count) is not int or count < 0:
                    raise ValueError("Invalid session action counter")
                totals[name] += count
    return totals


def accounting_totals(sessions, day, journals):
    totals = daily_totals(sessions, day)
    by_id = {s["id"]: s for s in sessions}
    charged = set()
    configs, runs = set(), set()
    for journal in journals:
        if journal.get("day") != day:
            continue
        for key, seen in (("config", configs), ("startedAt", runs)):
            identity = journal.get(key)
            if identity is not None:
                if identity in seen:
                    raise ValueError("Duplicate daily journal run")
                seen.add(identity)
        ids = journal.get("sessionIds", [])
        if len(ids) != len(set(ids)) or any(sid in charged for sid in ids):
            raise ValueError("Duplicate daily journal session IDs")
        charged.update(ids)
        saved = [by_id[sid] for sid in ids if sid in by_id]
        for session in saved:
            stamps = [datetime.fromisoformat(session[key]) for key in ("start_time", "finish_time")]
            start, finish = [stamp.replace(tzinfo=UK) if stamp.tzinfo is None else stamp.astimezone(UK) for stamp in stamps]
            if not start.date().isoformat() <= day <= finish.date().isoformat():
                raise ValueError("Linked saved session does not belong to the journal day")
        observed = len(set(journal.get("observedFollowHandles", [])))
        recorded = sum(s["total_followed"] for s in saved)
        totals["follows"] += max(0, observed - recorded)
        reservation = journal.get("reservedLikeBudget", None if journal.get("config") else 0)
        if type(reservation) is not int or reservation < 0:
            raise ValueError("Missing or invalid like reservation requires review")
        if reservation and any(s.get("args", {}).get("config") != journal.get("config") for s in saved):
            raise ValueError("Like reservation requires matching saved sessions")
        totals["likes"] += max(0, reservation - sum(s["total_likes"] for s in saved))
    return totals


def select_targets(manifest, interacted, journals, username, count):
    consumed = {h for j in journals for h in j.get("targets", [])}
    selected = []
    for entry in manifest["targets"]:
        handle = entry["handle"]
        if not HANDLE.fullmatch(handle) or handle == username:
            raise ValueError("Invalid target handle")
        for field in ("sourceUrl", "instagramUrl", "trade", "serviceArea", "evidence"):
            if not entry.get(field):
                raise ValueError("Every target needs source evidence")
        if not entry["sourceUrl"].startswith("https://"):
            raise ValueError("Target source must use HTTPS")
        if entry["instagramUrl"].rstrip("/") != "https://www.instagram.com/" + handle:
            raise ValueError("Target URL does not match handle")
        # Never revisit a processed or previously interacted profile automatically.
        if handle not in consumed and handle not in interacted and handle not in selected:
            selected.append(handle)
    return selected[:count]


def bot_config(username, targets, follows, likes):
    if (not targets or not 1 <= follows <= MAX_DAILY_FOLLOWS
            or not 1 <= likes <= MAX_DAILY_LIKES):
        raise ValueError("No action budget")
    likes_each = min(2, likes // len(targets))
    if likes_each < 1 or len(targets) > follows:
        raise ValueError("Target batch exceeds action budget")
    return {
        "username": username, "device": "emulator-5554", "app-id": "com.instagram.android",
        "screen-sleep": False, "speed-multiplier": 1, "no-tui": True,
        "allow-untested-ig-version": True, "disable-block-detection": False,
        "close-apps": False, "screen-record": False, "total-sessions": 1,
        "total-crashes-limit": 1, "count-app-crashes": True,
        "blogger": targets, "truncate-sources": len(targets),
        "interactions-count": 1, "total-interactions-limit": len(targets),
        "total-successful-interactions-limit": len(targets),
        "likes-count": likes_each, "likes-percentage": 100, "follow-percentage": 100,
        "stories-count": 0, "stories-percentage": 0, "comment-percentage": 0,
        "pm-percentage": 0, "total-likes-limit": likes, "total-follows-limit": follows,
        "total-unfollows-limit": 0, "total-comments-limit": 0, "total-pm-limit": 0,
        "total-watches-limit": 0, "end-if-likes-limit-reached": True,
        "end-if-follows-limit-reached": True, "can-reinteract-after": 168,
        "watch-video-time": "15-30", "watch-photo-time": "2-3", "no-harvest-hashtags": True,
    }


def preflight(repo, config_path):
    sys.path.insert(0, str(repo))
    from InstaAddict.core.config import Config
    previous = sys.argv
    try:
        sys.argv = ["run.py", "--config", str(config_path)]
        c = Config(first_run=False)
        a = c.args
        if c.enabled != ["blogger"] or c.unknown_args or a.disable_block_detection:
            raise ValueError("Unexpected job or disabled restriction detection")
        if a.repeat or int(a.total_sessions) != 1 or a.telegram_inbox or a.telegram_reports:
            raise ValueError("Unexpected repeat or messaging integration")
        if not a.count_app_crashes or int(a.total_crashes_limit) != 1:
            raise ValueError("App crashes must stop the session")
        for key in ("comment_percentage", "pm_percentage", "total_comments_limit", "total_pm_limit", "total_unfollows_limit"):
            if int(getattr(a, key)) != 0:
                raise ValueError("Messaging/unfollowing must remain disabled")
    finally:
        sys.argv = previous


def stop_process(proc):
    if proc is None or proc.poll() is not None:
        return
    for sig, timeout in ((signal.SIGINT, 20), (signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
            proc.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            continue
        except ProcessLookupError:
            return


def saved_bot_job(account, growth, config_path, day):
    sessions = read_json(account / "sessions.json", [])
    daily_totals(sessions, day)
    previous = {s["id"] for s in read_json(growth / "sessions-before.json", [])}
    relevant = [s for s in sessions if s["id"] not in previous and s.get("args", {}).get("config") == str(config_path)]
    if len(relevant) != 1:
        raise ValueError("Expected one new matching saved bot job")
    for session in relevant:
        start = datetime.fromisoformat(session["start_time"])
        finish = datetime.fromisoformat(session["finish_time"])
        start = start.replace(tzinfo=UK) if start.tzinfo is None else start.astimezone(UK)
        finish = finish.replace(tzinfo=UK) if finish.tzinfo is None else finish.astimezone(UK)
        if start.date().isoformat() != day or finish < start:
            raise ValueError("Saved bot job does not belong to this UK day")
        if (session.get("total_crashes", 0) or session.get("total_watchdog_recoveries", 0)
                or session.get("job_metrics", {}).get("blogger", {}).get("status") != "completed"):
            raise ValueError("Bot job did not complete without recovery")
        if any(session.get(field, 0) for field in ("total_comments", "total_pm", "total_unfollowed", "total_uploads_success")):
            raise ValueError("Unexpected messaging, unfollow or publishing action")
    return relevant


def startup_only_fault(journal):
    """True only when Instagram never opened: nothing reserved, launched or observed."""
    return (isinstance(journal, dict) and journal.get("status") == "fault"
            and journal.get("faultScope") == "startup" and journal.get("blocksFutureDays") is False
            and journal.get("reservedLikeBudget") == 0 and not journal.get("sessionIds")
            and not journal.get("observedFollowHandles") and not journal.get("targets"))


class StartupFailure(RuntimeError):
    """Android never became ready, so no Instagram action or reservation happened."""


def run_comment_phase(repo, account, growth, day, env, vm, started, log):
    status, pending, _ = public_comments.plan(growth, day)
    if status["reviewRequired"]:
        raise ValueError("Uncertain comment intent requires review")
    if not status["enabled"] or not status["remaining"] or not pending:
        return status
    if account.name != public_comments.ACCOUNT:
        raise ValueError("Prepared comments support only uk.tradeleads")
    phase_started = time.monotonic()

    def check():
        if (growth / "paused.json").exists():
            raise RuntimeError("Paused by operator")
        if datetime.now(UK).date().isoformat() != day:
            raise RuntimeError("Comment phase reached the next UK day")
        if vm.poll() is not None:
            raise RuntimeError("Emulator exited during comments")
        if time.monotonic() - phase_started >= 180 or time.monotonic() - started >= 1440:
            raise RuntimeError("Comment phase time limit")
        if shutil.disk_usage(repo).free < 3 * GIB:
            raise RuntimeError("Disk reserve reached during comments")
        if log.tell() > 10 * 1024 * 1024:
            raise RuntimeError("Log size limit")

    check()
    helper = subprocess.Popen([sys.executable, "-u", str(repo / "scripts/public_comments.py"),
                               "--account", account.name, "--day", day, "--repo", str(repo)],
                              cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=log,
                              stderr=subprocess.STDOUT, start_new_session=True)
    try:
        while True:
            check()
            if helper.poll() is not None:
                break
            time.sleep(1)
        if helper.returncode != 0:
            fault = read_json(growth / "fault.json", {})
            if isinstance(fault, dict) and fault.get("source") == "public_comments" and fault.get("day") == day:
                reason = fault.get("reason")
                if isinstance(reason, str) and reason:
                    raise RuntimeError("Comment helper stopped: " + reason)
            raise RuntimeError("Comment helper exited unsuccessfully (exit " + str(helper.returncode) + ")")
    finally:
        stop_process(helper)
        public_comments.recover_reservations(growth)
    status = public_comments.plan(growth, day)[0]
    if status["reviewRequired"]:
        raise ValueError("Uncertain comment intent requires review")
    return status


def run_session(repo, account, growth, additional=False):
    import yaml
    day = datetime.now(UK).date().isoformat()
    journal_path = growth / "days" / (day + ".json")
    state_path = growth / "state.json"
    if (growth / "paused.json").exists():
        print("Paused. Read status before resuming.")
        return 0
    if (growth / "fault.json").exists():
        print("Safety fault held. Read status for the reason before reviewing it.")
        return 0
    journals = [read_json(p) for p in sorted((growth / "days").glob("*.json"))]
    if any(j.get("status") == "running" for j in journals):
        raise ValueError("An unfinished daily run requires review")
    if journal_path.exists() and additional:
        # Operator-requested extra run: the day's caps still apply across every journal.
        number = 2
        while (growth / "days" / (day + "-extra" + str(number) + ".json")).exists():
            number += 1
        journal_path = growth / "days" / (day + "-extra" + str(number) + ".json")
        print("Operator-requested additional run within today's remaining caps.")
    elif journal_path.exists():
        # One catch-up launch is allowed only after a startup-only fault.
        catchup_path = growth / "days" / (day + "-catchup.json")
        if catchup_path.exists() or not startup_only_fault(read_json(journal_path)):
            print("Today's session already started; no automatic retry.")
            return 0
        print("Earlier launch never opened Instagram; starting the catch-up run.")
        journal_path = catchup_path
    settings = read_json(growth / "settings.json")
    limits = configured_limits(settings)
    totals = accounting_totals(read_json(account / "sessions.json", []), day, journals)
    if any(totals[key] > limits[key] for key in limits):
        raise ValueError("Daily action limit already exceeded")
    follows = max(0, limits["follows"] - totals["follows"])
    likes = max(0, limits["likes"] - totals["likes"])
    targets = select_targets(read_json(growth / "queue.json", {"targets": []}), read_json(account / "interacted_users.json", {}), journals, account.name, min(follows, likes))
    public_comments.recover_reservations(growth)
    comments, pending_comments, _ = public_comments.plan(growth, day)
    if comments["reviewRequired"]:
        raise ValueError("Uncertain comment intent requires review")
    if comments["enabled"] and account.name != public_comments.ACCOUNT:
        raise ValueError("Prepared comments support only uk.tradeleads")
    if not targets and not (comments["enabled"] and comments["remaining"] and pending_comments):
        write_json(state_path, {"status": "queue_empty_or_budget_used", "checkedAt": now(), "totals": totals, "comments": comments})
        print("No fresh targets or daily budget remains. Refill the reviewed queue when empty.")
        return 0
    if lid_closed():
        # A brief wake can launch this job, then sleep mid-boot despite caffeinate. No journal: a later slot runs normally.
        write_json(state_path, {"status": "lid_closed_skipped", "checkedAt": now()})
        print("Skipped: the MacBook lid is closed.")
        return 0
    missing = android_storage_missing()
    if missing:
        # Not a started day: no journal, so a later slot runs normally once the drive is back.
        write_json(state_path, {"status": "android_storage_missing_skipped", "checkedAt": now(), "missing": missing})
        notify("InstaAddict could not start", "Connect the LLM drive: Android data is missing (" + missing + ").")
        print("Skipped: Android storage is not connected: " + missing)
        return 1
    free = shutil.disk_usage(repo).free
    if free < 8 * GIB:
        write_json(state_path, {"status": "low_disk_skipped", "checkedAt": now(), "freeGiB": round(free / GIB, 2)})
        print("Skipped: need 8 GiB free before starting Android.")
        return 0
    sdk = Path.home() / "Library/Android/sdk"
    env = dict(os.environ, ADB_USB="0", ANDROID_HOME=str(sdk), INSTAADDICT_NO_TELEGRAM_INBOX="1", PYTHONUNBUFFERED="1",
               INSTAADDICT_UI_CAPTURE_DIR=str(growth / "ui-captures"))
    env["PATH"] = str(sdk / "platform-tools") + ":" + str(sdk / "emulator") + ":/opt/homebrew/bin:" + env.get("PATH", "/usr/bin:/bin")
    adb = str(sdk / "platform-tools/adb")
    def adb_call(*args, timeout=10):
        return subprocess.run([adb, *args], env=env, capture_output=True, text=True, timeout=timeout, check=True).stdout
    emulator_busy = emulator_ports_in_use()
    if not emulator_busy:
        adb_call("start-server", timeout=20)
        emulator_busy = "emulator-5554" in adb_call("devices")
    if emulator_busy:
        write_json(state_path, {"status": "emulator_busy_skipped", "checkedAt": now()})
        print("Skipped: emulator is already in use.")
        return 0
    processes = subprocess.check_output(["/bin/ps", "-axo", "command="], text=True)
    if any(BOT_PROCESS.match(line.strip()) for line in processes.splitlines()):
        raise ValueError("Another bot process is running")
    filters = yaml.safe_load((account / "filters.yml").read_text())
    if any(value for key, value in filters.items() if key.startswith("comment_") or key == "pm_to_private_or_empty"):
        raise ValueError("Account filters allow comments or private messages")
    if any(filters.get(key) is not True for key in ("skip_if_private", "skip_following", "skip_follower")) or filters.get("follow_private_or_empty") is not False:
        raise ValueError("Account filters must skip private and existing connections")
    config_path = None
    if targets:
        conf = bot_config(account.name, targets, follows, likes)
        stamp = datetime.now(UK).strftime("%Y-%m-%d-%H%M%S")
        config_path = growth / (stamp + ".yml")
        suffix = 2
        while config_path.exists():
            config_path = growth / (stamp + "-" + str(suffix) + ".yml")
            suffix += 1
        # JSON arrays are also YAML flow arrays accepted by ConfigArgParse.
        config_path.write_text("\n".join(key + ": " + json.dumps(value) for key, value in conf.items()) + "\n")
        os.chmod(config_path, 0o600)
        preflight(repo, config_path)
    journal = {"day": day, "startedAt": now(), "status": "running", "targets": targets, "config": str(config_path) if config_path else None, "budgetBefore": totals, "limits": {"follows": follows, "likes": likes}, "dailyLimits": limits, "comments": comments, "reservedLikeBudget": 0}
    write_json(journal_path, journal)
    write_json(state_path, journal)
    vm = bot = caffeinate = None
    problem = None
    startup_only = False

    def stop_vm(proc):
        if proc is None or proc.poll() is not None:
            return
        try:
            adb_call("-s", "emulator-5554", "emu", "kill")
        except (subprocess.SubprocessError, OSError):
            pass
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            stop_process(proc)
    started = time.monotonic()
    log_path = growth / "logs" / (datetime.now(UK).strftime("%Y-%m-%d-%H%M%S") + ".log")
    log_path.parent.mkdir(mode=0o700, exist_ok=True)
    previous_handlers = {}
    def interrupted(sig, frame):
        raise RuntimeError("Worker interrupted by signal " + str(sig))
    for sig in (signal.SIGINT, signal.SIGTERM):
        previous_handlers[sig] = signal.signal(sig, interrupted)
    try:
        with log_path.open("w", buffering=1) as log:
            os.chmod(log_path, 0o600)
            caffeinate = subprocess.Popen(["/usr/bin/caffeinate", "-is", "-w", str(os.getpid())], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            def launch():
                return subprocess.Popen([str(Path.home() / "Applications/InstaAddict/Start Android.command")], env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

            def check_boot_controls():
                if (growth / "paused.json").exists():
                    raise RuntimeError("Paused by operator during boot")
                if datetime.now(UK).date().isoformat() != day:
                    raise RuntimeError("Boot reached the next UK day")
                if shutil.disk_usage(repo).free < 3 * GIB:
                    raise RuntimeError("Disk reserve reached during boot")

            journal["bootAttempts"] = []
            for attempt in range(1, BOOT_ATTEMPTS + 1):
                attempt_started = time.monotonic()
                vm = launch()
                try:
                    while True:
                        check_boot_controls()
                        if vm.poll() is not None:
                            raise StartupFailure("Emulator exited during boot")
                        if time.monotonic() - attempt_started > BOOT_TIMEOUT:
                            raise StartupFailure("Emulator boot timeout")
                        try:
                            if adb_call("-s", "emulator-5554", "shell", "getprop", "sys.boot_completed").strip() == "1":
                                break
                        except subprocess.CalledProcessError as exc:
                            error = exc.stderr or ""
                            if "device unauthorized" in error and "$ADB_VENDOR_KEYS is not set" in error:
                                raise StartupFailure("Emulator ADB authentication failed: the active server has no vendor keys") from None
                        except (subprocess.SubprocessError, OSError):
                            pass
                        time.sleep(3)
                except StartupFailure as exc:
                    journal["bootAttempts"].append({"attempt": attempt, "at": now(), "result": str(exc), "seconds": round(time.monotonic() - attempt_started)})
                    write_json(journal_path, journal)
                    log.write("Startup attempt " + str(attempt) + " of " + str(BOOT_ATTEMPTS) + " failed: " + str(exc) + "\n")
                    stop_vm(vm)
                    if attempt == BOOT_ATTEMPTS:
                        raise StartupFailure(str(exc) + " (after " + str(BOOT_ATTEMPTS) + " startup attempts)") from None
                    # Only a dedicated ADB server is restarted; the shared one belongs to other tools.
                    if env.get("ANDROID_ADB_SERVER_PORT", SHARED_ADB_PORT) != SHARED_ADB_PORT:
                        try:
                            adb_call("kill-server", timeout=20)
                        except (subprocess.SubprocessError, OSError):
                            pass
                    pause_until = time.monotonic() + BOOT_RETRY_PAUSE
                    while time.monotonic() < pause_until or emulator_ports_in_use():
                        check_boot_controls()
                        if time.monotonic() - pause_until > 60:
                            raise RuntimeError("Emulator ports stayed busy after a failed startup") from None
                        time.sleep(2)
                    continue
                journal["bootAttempts"].append({"attempt": attempt, "at": now(), "result": "ready", "seconds": round(time.monotonic() - attempt_started)})
                break
            session_started = time.monotonic()
            if targets:
                journal["reservedLikeBudget"] = len(targets) * conf["likes-count"]
                write_json(journal_path, journal)
                write_json(state_path, journal)
                bot = subprocess.Popen([sys.executable, "-u", "run.py", "--config", str(config_path)], cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, start_new_session=True)
                lines = queue.Queue()
                def drain():
                    for line in bot.stdout:
                        lines.put(line)
                    lines.put(None)
                threading.Thread(target=drain, daemon=True).start()
                bot_started = time.monotonic()
                ended = False
                while not ended:
                    try:
                        line = lines.get(timeout=2)
                        if line is None:
                            ended = True
                        else:
                            log.write(line)
                            print(line, end="", flush=True)
                            followed = re.search(r"\bFollowed @([a-z0-9_.]+)\b", line)
                            if followed:
                                observed = journal.setdefault("observedFollowHandles", [])
                                if followed.group(1) not in observed:
                                    observed.append(followed.group(1))
                                    write_json(journal_path, journal)
                            if STOP.search(line):
                                raise RuntimeError("Bot stop condition: " + line.strip()[-300:])
                    except queue.Empty:
                        pass
                    if (growth / "paused.json").exists():
                        raise RuntimeError("Paused by operator")
                    if vm.poll() is not None:
                        raise RuntimeError("Emulator exited during the bot session")
                    if datetime.now(UK).date().isoformat() != day:
                        raise RuntimeError("Session reached the next UK day")
                    if time.monotonic() - bot_started > 1200 or time.monotonic() - session_started > 1440:
                        raise RuntimeError("Session time limit")
                    if shutil.disk_usage(repo).free < 3 * GIB:
                        raise RuntimeError("Disk reserve reached")
                    if log.tell() > 10 * 1024 * 1024:
                        raise RuntimeError("Log size limit")
                if bot.wait(timeout=10) != 0:
                    raise RuntimeError("Bot exited unsuccessfully: " + str(bot.returncode))
                relevant = saved_bot_job(account, growth, config_path, day)
                journal["sessionIds"] = [s["id"] for s in relevant]
                write_json(journal_path, journal)
                after = accounting_totals(read_json(account / "sessions.json", []), day, journals + [journal])
                if any(after[key] > limits[key] for key in limits):
                    raise ValueError("Daily action limit exceeded")
            journal["comments"] = run_comment_phase(repo, account, growth, day, env, vm, session_started, log)
    except BaseException as exc:
        problem = str(exc) or type(exc).__name__
        startup_only = isinstance(exc, StartupFailure) and bot is None and journal["reservedLikeBudget"] == 0
    finally:
        # Do not let a second interrupt skip cleanup.
        for sig in previous_handlers:
            signal.signal(sig, signal.SIG_IGN)
        stop_process(bot)
        stop_vm(vm)
        stop_process(caffeinate)
        manual_pause = bool(problem and problem.startswith("Paused by operator"))
        journal.update(finishedAt=now(), status="paused" if manual_pause else ("fault" if problem else "completed"), problem=problem, elapsedSeconds=round(time.monotonic() - started), emulatorStopped=vm is not None and vm.poll() is not None, log=str(log_path))
        try:
            new_sessions = [s for s in read_json(account / "sessions.json", []) if s["id"] not in {old["id"] for old in read_json(growth / "sessions-before.json", [])}]
            # A clean process exit alone is insufficient evidence of a completed job.
            relevant = [s for s in new_sessions if config_path and s.get("args", {}).get("config") == str(config_path)]
            journal["sessionIds"] = [s["id"] for s in relevant]
            sessions = read_json(account / "sessions.json", [])
            after = accounting_totals(sessions, day, journals + [journal])
            journal["totalsAfter"] = after
            journal["botRecordedActions"] = {"follows": sum(s["total_followed"] for s in relevant), "likes": sum(s["total_likes"] for s in relevant)}
            if any(after[key] > limits[key] for key in limits):
                raise ValueError("Daily action limit exceeded")
            if config_path and not manual_pause and not startup_only:
                saved_bot_job(account, growth, config_path, day)
            if any(s.get(field, 0) for s in relevant for field in ("total_comments", "total_pm", "total_unfollowed", "total_uploads_success")):
                raise ValueError("Unexpected messaging, unfollow or publishing action")
            public_comments.recover_reservations(growth)
            journal["comments"] = public_comments.plan(growth, day)[0]
            if journal["comments"]["reviewRequired"]:
                raise ValueError("Uncertain comment intent requires review")
        except Exception as exc:
            journal["status"] = "fault"
            journal["problem"] = journal["problem"] or str(exc)
        if startup_only and journal["status"] == "fault" and not journal["sessionIds"] and not journal.get("observedFollowHandles"):
            # Instagram never opened: the profiles are untouched and later days stay runnable.
            journal["faultScope"] = "startup"
            journal["blocksFutureDays"] = False
            journal["releasedUntouchedTargets"] = journal["targets"]
            journal["targets"] = []
        write_json(journal_path, journal)
        write_json(state_path, journal)
        if journal["status"] == "fault" and journal.get("faultScope") != "startup":
            write_json(growth / "fault.json", {"at": now(), "reason": journal["problem"], "day": day, "reviewRequired": True})
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
    print(json.dumps(journal, indent=2))
    return 1 if journal["status"] == "fault" else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "status", "pause", "resume"))
    parser.add_argument("--account", required=True)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--additional-run", action="store_true",
                        help="operator request: run again today within the remaining daily caps")
    args = parser.parse_args()
    if not HANDLE.fullmatch(args.account):
        parser.error("Invalid account")
    repo = args.repo.resolve()
    account = repo / "accounts" / args.account
    if not account.is_dir():
        parser.error("Account directory does not exist")
    os.chdir(repo)
    os.umask(0o077)
    growth = account / "growth"
    growth.mkdir(mode=0o700, exist_ok=True)
    if args.command == "status":
        journals = [read_json(p) for p in (growth / "days").glob("*.json")]
        pending = select_targets(read_json(growth / "queue.json", {"targets": []}), read_json(account / "interacted_users.json", {}), journals, args.account, 10000)
        print(json.dumps({"paused": (growth / "paused.json").exists(), "fault": read_json(growth / "fault.json"), "configuredDailyLimits": configured_limits(read_json(growth / "settings.json")), "latest": read_json(growth / "state.json"), "pendingProfiles": len(pending), "comments": public_comments.plan(growth)[0]}, indent=2))
        return 0
    if args.command == "pause":
        write_json(growth / "paused.json", {"at": now()})
        print("Paused. An active session will stop and shut down its emulator.")
        return 0
    if args.command == "resume":
        (growth / "paused.json").unlink(missing_ok=True)
        print("Manual pause removed. Safety faults still require review; status shows any fault.")
        return 0
    with (growth / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another daily worker holds the lock.")
            return 0
        try:
            write_json(growth / "sessions-before.json", read_json(account / "sessions.json", []))
            return run_session(repo, account, growth, additional=args.additional_run)
        except Exception as exc:
            write_json(growth / "fault.json", {"at": now(), "reason": str(exc), "reviewRequired": True})
            print("Stopped for review:", exc)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
