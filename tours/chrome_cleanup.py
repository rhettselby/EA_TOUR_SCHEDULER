"""
Keeps headless Chrome from leaking processes in the Celery worker container.

One scrape starts chromedriver plus a whole tree of Chrome processes (browser,
zygotes, GPU, utility, renderers, crash handler). driver.quit() closes the
browser, but nothing guarantees every helper exits with it, and a worker child
killed mid-scrape (time limit, OOM) never reaches quit() at all.

On Railway the start command runs in exec form, so the Celery master is PID 1
in the container, and Celery only ever waits on its own pool children. Nothing
cleans up a Chrome process that outlives its scrape: it keeps its memory until
the next deploy.

Two layers:
- kill_session(): chromedriver is started in its own session, so after quit()
  whatever that run left in the session can be found and killed.
- kill_stale_chrome(): before each scrape, kill Chrome processes older than the
  longest a scrape is allowed to run. Those can only be leftovers from earlier
  runs, so a scrape that is still going is never touched.

Both read /proc, so they only do anything on Linux.
"""
import os
import shutil
import signal
import tempfile
import time

PROFILE_PREFIX = "chrome-profile-"

# /proc/<pid>/comm is cut at 15 characters: chrome, chromedriver, chrome_crashpad
CHROME_COMM_PREFIX = "chrome"


def _read_procs(proc_root="/proc"):
    """Yield (pid, comm, state, session, age_seconds) for every process."""
    try:
        with open(os.path.join(proc_root, "uptime")) as f:
            uptime = float(f.read().split()[0])
        entries = os.listdir(proc_root)
    except OSError:
        return
    ticks = os.sysconf("SC_CLK_TCK")
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, entry, "stat")) as f:
                stat = f.read()
            # comm sits in parentheses and may itself contain spaces or ')'
            comm = stat[stat.find("(") + 1:stat.rfind(")")]
            # fields[0] is field 3 of proc(5) (state); session is field 6,
            # starttime (clock ticks after boot) is field 22
            fields = stat[stat.rfind(")") + 2:].split()
            state, session, starttime = fields[0], int(fields[3]), int(fields[19])
        except (OSError, IndexError, ValueError):
            continue  # exited while we were looking
        yield int(entry), comm, state, session, uptime - starttime / ticks


def session_pids(sid, proc_root="/proc"):
    """Live processes in session `sid`. Zombies are skipped: they are already
    dead and only their parent can clear them."""
    me = os.getpid()
    return [
        pid for pid, _, state, session, _ in _read_procs(proc_root)
        if session == sid and state != "Z" and pid != me
    ]


def stale_chrome_pids(max_age, proc_root="/proc"):
    """Live Chrome/chromedriver processes that started more than max_age seconds ago."""
    return [
        pid for pid, comm, state, _, age in _read_procs(proc_root)
        if comm.startswith(CHROME_COMM_PREFIX) and state != "Z" and age > max_age
    ]


def _kill(pids):
    killed = 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
        except (ProcessLookupError, PermissionError):
            pass
    return killed


def kill_session(sid):
    """Kill whatever is still running in the session chromedriver led.
    Returns how many processes were killed."""
    return _kill(session_pids(sid))


def kill_stale_chrome(max_age):
    """Kill Chrome processes left behind by earlier scrapes.

    This matches on process name, so it would also kill a person's own Chrome.
    It only runs where KILL_STALE_CHROME=1, which the Dockerfile sets because
    every Chrome in that image belongs to the scraper.
    """
    if os.environ.get("KILL_STALE_CHROME") != "1":
        return 0
    return _kill(stale_chrome_pids(max_age))


def remove_stale_profiles(max_age):
    """Delete profile dirs from scrapes that never reached their own cleanup."""
    tmp = tempfile.gettempdir()
    now = time.time()
    try:
        names = os.listdir(tmp)
    except OSError:
        return
    for name in names:
        if not name.startswith(PROFILE_PREFIX):
            continue
        path = os.path.join(tmp, name)
        try:
            if now - os.path.getmtime(path) > max_age:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass
