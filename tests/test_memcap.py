"""Tests for memcap.py: real processes, small caps (200 to 300 MB), a temp folder. Run: python3 -m unittest discover -s tests"""
import os, signal, subprocess, sys, tempfile, textwrap, time, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CAP = os.path.join(ROOT, "memcap.py")
sys.path.insert(0, ROOT)
GROW = "import time\na=[]\nfor _ in range(%d):\n    a.append(b'x'*(20<<20)); time.sleep(.05)\ntime.sleep(%s)\nprint('done', flush=True)\n"      # b'x', not bytes(n): untouched zero pages cost nothing


def alive(pid):
    try:
        os.kill(pid, 0)
        return subprocess.run(["ps", "-o", "state=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()[:1] not in ("", "Z")
    except OSError:
        return False


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class MemCap(unittest.TestCase):
    def cap(self, *a, **k):
        return subprocess.run([sys.executable, CAP, *a], capture_output=True, text=True, timeout=30, **k)

    def test_a_runaway_is_killed_and_named(self):
        t = time.time(); r = self.cap("--limit", "200M", "--every", ".1", "--", sys.executable, "-c", GROW % (200, 20))
        self.assertEqual(r.returncode, 137); self.assertLess(time.time() - t, 8)
        self.assertIn("memcap: killed", r.stderr); self.assertIn("cap 0.2 GB", r.stderr); self.assertNotIn("done", r.stdout)

    def test_a_command_under_the_cap_keeps_its_output_and_its_exit_code(self):
        r = self.cap("--limit", "400M", "--", sys.executable, "-c", "import sys; print('out'); sys.exit(7)")
        self.assertEqual((r.returncode, r.stdout.strip(), r.stderr), (7, "out", ""))
        self.assertEqual(self.cap("--", "/no/such/command").returncode, 127)

    def test_several_children_count_together_and_none_survives(self):
        with tempfile.TemporaryDirectory() as d:
            code = textwrap.dedent("""
                import subprocess, sys, time
                p = [subprocess.Popen([sys.executable, "-c", %r]) for _ in range(3)]
                open(%r, "w").write(" ".join(str(x.pid) for x in p)); time.sleep(20)""") % (GROW % (6, 20), d + "/pids")
            r = self.cap("--limit", "300M", "--every", ".1", "--", sys.executable, "-c", code)
            self.assertEqual(r.returncode, 137, r.stderr)
            with open(d + "/pids") as f: pids = [int(x) for x in f.read().split()]
            self.assertEqual(len(pids), 3); time.sleep(.2); self.assertEqual([p for p in pids if alive(p)], [])

    def test_a_child_whose_parent_has_ended_still_counts(self):
        code = "import subprocess, sys, time\nsubprocess.Popen([sys.executable, '-c', 'import subprocess, sys; subprocess.Popen([sys.executable, \"-c\", %r])' % " + repr(GROW % (60, 20)) + "]).wait()\ntime.sleep(20)"
        t = time.time(); r = self.cap("--limit", "250M", "--every", ".1", "--", sys.executable, "-c", code)
        self.assertEqual(r.returncode, 137, r.stderr); self.assertLess(time.time() - t, 12)

    def test_a_stop_signal_reaches_the_command(self):
        p = subprocess.Popen([sys.executable, CAP, "--", sys.executable, "-c", "import os,time; print(os.getpid(), flush=True); time.sleep(30)"], stdout=subprocess.PIPE, text=True)
        child = int(p.stdout.readline()); p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(10), 143); self.assertFalse(alive(child)); p.stdout.close()

    def test_watch_kills_inside_the_folder_only(self):
        with tempfile.TemporaryDirectory() as inside, tempfile.TemporaryDirectory() as outside:
            os.mkdir(inside + "/sub")
            w = subprocess.Popen([sys.executable, CAP, "--watch", inside, "--limit", "200M", "--every", ".1", "--for", "6"], stdout=subprocess.PIPE, text=True)
            bad = subprocess.Popen([sys.executable, "-c", GROW % (60, 20)], cwd=inside + "/sub")
            small = subprocess.Popen([sys.executable, "-c", GROW % (1, 20)], cwd=inside)
            other = subprocess.Popen([sys.executable, "-c", GROW % (20, 20)], cwd=outside)
            try:
                self.assertEqual(bad.wait(10), -signal.SIGKILL); out = w.communicate(timeout=15)[0]
                self.assertIsNone(small.poll()); self.assertIsNone(other.poll()); self.assertEqual(out.count("memcap: killed"), 1, out)
            finally:
                for p in (bad, small, other, w):
                    if p.poll() is None: p.kill()
                    p.wait()

    def test_wrong_use_is_refused(self):
        for a in ((), ("--watch", "/tmp", "--", "ls"), ("--limit", "many", "--", "ls"), ("--limit", "0M", "--", "ls")): self.assertEqual(self.cap(*a).returncode, 2, a)
        for d in ("/", os.path.expanduser("~")): self.assertEqual(self.cap("--watch", d, "--for", "1").returncode, 2, d)

    def test_footprint_sees_touched_memory(self):
        import memcap as M
        a = M.footprint(os.getpid()); b = b"x" * (200 << 20); self.assertGreater(M.footprint(os.getpid()) - a, 150 << 20); del b
        self.assertEqual(M.footprint(999999), 0)


if __name__ == "__main__":
    unittest.main()
