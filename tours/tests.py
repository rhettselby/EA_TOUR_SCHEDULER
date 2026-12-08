import os
import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from tours import chrome_cleanup


UPTIME = 10_000.0
TICKS = os.sysconf("SC_CLK_TCK")


def write_proc(root, pid, comm, state="S", session=1, age=0.0):
    """Write a /proc/<pid>/stat line the way Linux formats it."""
    starttime = int((UPTIME - age) * TICKS)
    # pid (comm) state ppid pgrp session tty tpgid flags minflt cminflt majflt
    # cmajflt utime stime cutime cstime priority nice threads itrealvalue starttime ...
    fields = [state, "1", str(session), str(session), "0", "-1", "0",
              "0", "0", "0", "0", "0", "0", "0", "0", "20", "0", "1", "0",
              str(starttime), "0", "0"]
    proc_dir = Path(root, str(pid))
    proc_dir.mkdir()
    (proc_dir / "stat").write_text(f"{pid} ({comm}) {' '.join(fields)}\n")


class ChromeCleanupTests(SimpleTestCase):

    def setUp(self):
        self.proc = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.proc, ignore_errors=True))
        Path(self.proc, "uptime").write_text(f"{UPTIME} 0.0\n")
        Path(self.proc, "self").mkdir()  # non-numeric entries are skipped

        write_proc(self.proc, 100, "chrome", session=50, age=3600)
        write_proc(self.proc, 101, "chromedriver", session=50, age=3600)
        write_proc(self.proc, 102, "chrome_crashpad", session=102, age=3600)
        write_proc(self.proc, 103, "chrome", state="Z", session=50, age=3600)
        write_proc(self.proc, 200, "chrome", session=60, age=30)
        write_proc(self.proc, 300, "python", session=50, age=3600)
        write_proc(self.proc, 301, "odd) name (chrome", session=70, age=3600)
        Path(self.proc, "400").mkdir()
        Path(self.proc, "400", "stat").write_text("garbage")

    def test_stale_chrome_skips_young_zombie_and_other_processes(self):
        pids = chrome_cleanup.stale_chrome_pids(max_age=900, proc_root=self.proc)
        self.assertEqual(sorted(pids), [100, 101, 102])

    def test_session_pids_matches_whole_session_except_zombies(self):
        pids = chrome_cleanup.session_pids(50, proc_root=self.proc)
        self.assertEqual(sorted(pids), [100, 101, 300])

    def test_missing_proc_finds_nothing(self):
        missing = os.path.join(self.proc, "nope")
        self.assertEqual(chrome_cleanup.stale_chrome_pids(0, proc_root=missing), [])
        self.assertEqual(chrome_cleanup.session_pids(50, proc_root=missing), [])

    @patch.dict("os.environ", {}, clear=True)
    @patch("tours.chrome_cleanup.os.kill")
    def test_stale_sweep_does_nothing_outside_the_container(self, kill):
        self.assertEqual(chrome_cleanup.kill_stale_chrome(max_age=0), 0)
        kill.assert_not_called()

    @patch.dict("os.environ", {"KILL_STALE_CHROME": "1"})
    @patch("tours.chrome_cleanup.os.kill")
    @patch("tours.chrome_cleanup.stale_chrome_pids", return_value=[100, 101, 999])
    def test_stale_sweep_kills_and_counts(self, _pids, kill):
        def fake_kill(pid, sig):
            if pid == 999:
                raise ProcessLookupError
        kill.side_effect = fake_kill
        self.assertEqual(chrome_cleanup.kill_stale_chrome(max_age=900), 2)
        self.assertEqual([c.args[0] for c in kill.call_args_list], [100, 101, 999])

    def test_remove_stale_profiles_only_deletes_old_profile_dirs(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        old = Path(tmp, "chrome-profile-old")
        new = Path(tmp, "chrome-profile-new")
        other = Path(tmp, "something-else")
        for d in (old, new, other):
            d.mkdir()
        hour_ago = time.time() - 3600
        os.utime(old, (hour_ago, hour_ago))
        os.utime(other, (hour_ago, hour_ago))

        with patch("tours.chrome_cleanup.tempfile.gettempdir", return_value=tmp):
            chrome_cleanup.remove_stale_profiles(max_age=900)

        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertTrue(other.exists())
