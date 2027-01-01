"""Tests for named sizes (one heavy start at a time, and only what fits) and for a Mac that stops answering ps.
What they come from: three iOS simulators (10 GB) and two halves of a test run (3 GB each) started within one second. The Mac went to
load 880 with 1.6 GB of free disk, and the guard stood still because ps never came back. Run: python3 -m unittest discover -s tests"""
import importlib, json, os, shutil, signal, subprocess, sys, tempfile, time, unittest

os.environ["MEMGUARD_NO_DIALOG"] = "1"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GB = 1 << 30
SIMS, A, B = "app: three simulators (10 GB, 8 min)", "app: test run, part A of 2 (3 GB)", "app: test run, part B of 2 (3 GB)"

class SizeBase(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="memguard-test-"); self.p = []
        for k in [k for k in os.environ if k.startswith("HEAVY") or k.startswith("LIGHT_")]: del os.environ[k]
        os.environ["MEMGUARD_HOME"] = self.d
        sys.path.insert(0, ROOT); sys.modules.pop("memguard", None); self.m = importlib.import_module("memguard")
        self.m.CFG["notify"] = False; self.m.disk_and_swap = lambda: (99 * GB, 0); self.avail(18); os.makedirs(self.d + "/queue")
    def tearDown(self):
        for p in self.p:
            for s in (signal.SIGCONT, signal.SIGKILL):
                try: os.killpg(p.pid, s)
                except OSError: pass
            p.wait()
        shutil.rmtree(self.d, ignore_errors=True)
    def avail(self, gb): self.m.mem = lambda: (int(gb * GB), 1)
    def write(self, path, text):
        with open(path, "w") as fh: fh.write(text)
    def ticket(self, label, n):
        p = subprocess.Popen(["sleep", "60"], start_new_session=True); self.p.append(p)
        f = f"{1000 + n}-{p.pid}"; self.write(f"{self.d}/queue/{f}", label); return f
    def slot(self, name, label, age, pid=None):
        os.makedirs(f"{self.d}/{name}"); self.write(f"{self.d}/{name}/pid", str(pid or os.getpid())); self.write(f"{self.d}/{name}/label", label)
        t = time.time() - age; os.utime(f"{self.d}/{name}/pid", (t, t))
    def go(self):
        self.m.dispatch()
        with open(self.d + "/visible.txt") as fh: return fh.read().split()
    def log(self):
        if not os.path.exists(self.m.LOG): return ""
        with open(self.m.LOG) as fh: return fh.read()

class Sizes(SizeBase):
    def test_size_in_the_label(self):
        want = {SIMS: 10 * GB, A: 3 * GB, "build (4 jobs, 6 GB, 5 min)": 6 * GB, "render 0.5GB": GB // 2, "no size": 3 * GB, "": 3 * GB}
        self.assertEqual({k: self.m.size_of(k) for k in want}, want)
    def test_only_one_starts_at_a_time(self):
        a, _, _ = self.ticket(SIMS, 0), self.ticket(A, 1), self.ticket(B, 2)
        self.assertEqual(self.go(), [a])
    def test_the_second_waits_for_the_gap_and_then_for_room(self):
        self.slot("heavy.lock", SIMS, 1); b, _ = self.ticket(A, 0), self.ticket(B, 1); self.assertEqual(self.go(), [])   # started 1 s ago
        shutil.rmtree(self.d + "/heavy.lock"); self.slot("heavy.lock", SIMS, 61); self.assertEqual(self.go(), [])
        # 18 GB available, 10 named by the simulators and maybe not taken yet, 6 kept free (pause line): 3 GB do not fit
        self.assertIn("WAITS for memory: needs 3.0 GB", self.log()); self.avail(19); self.assertEqual(self.go(), [b])
    def test_after_the_settle_time_the_reading_counts(self):
        self.slot("heavy.lock", SIMS, 301); b = self.ticket(A, 0); self.avail(10.5); self.assertEqual(self.go(), [b])
    def test_a_big_job_is_not_passed_while_something_runs(self):
        self.slot("heavy.lock", A, 400); self.ticket(SIMS, 0); self.ticket(B, 1); self.avail(12); self.assertEqual(self.go(), [])
    def test_nothing_runs_and_the_big_one_does_not_fit_the_next_goes(self):
        self.ticket("monster 40 GB", 0); b = self.ticket(A, 1); self.assertEqual(self.go(), [b])
    def test_a_job_alone_may_use_more(self):
        a = self.ticket(SIMS, 0); self.avail(13.5); self.assertEqual(self.go(), [a]); self.avail(12.5); self.assertEqual(self.go(), [])
    def test_a_light_job_counts_only_when_it_names_a_size(self):
        self.slot("light.lock", "[light] quick test", 5); self.assertEqual(self.m.running_sizes(), (0, None))
        self.slot("light.slot2", "[light] export (1 GB)", 5); self.assertEqual(self.m.running_sizes(), (GB, None))
    def test_the_waiting_note_is_written_once(self):
        self.slot("heavy.lock", A, 400); self.ticket(SIMS, 0); self.avail(12)
        for _ in range(4): self.go()
        self.assertEqual(self.log().count("WAITS"), 1)
    def test_switched_off_every_free_slot_starts(self):
        self.m.CFG["size_gate"] = False; f = [self.ticket(SIMS, 0), self.ticket(A, 1), self.ticket(B, 2)]
        self.assertEqual(self.go(), f)

class NoAnswer(SizeBase):
    def job(self, name, label):
        p = subprocess.Popen(["/bin/bash", "-c", "sleep 61 & (sleep 62 & wait) & wait"], start_new_session=True); self.p.append(p)
        time.sleep(0.4); self.slot(name, label, 400, p.pid); return p
    def state(self, pid): return subprocess.run(["ps", "-o", "state=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()[:1]

    def test_a_command_that_never_answers(self):
        t = time.time(); self.assertIsNone(self.m.run_out(["sleep", "30"], 0.4)); self.assertLess(time.time() - t, 3)
        self.assertEqual(self.m.run_out(["echo", "x"]).strip(), "x")
    def test_much_output_does_not_block(self):
        self.assertGreater(len(self.m.run_out([sys.executable, "-c", "print('x' * 3000000)"], 20)), 2999999)
    def test_ps_silent_pauses_the_heavy_jobs_and_they_go_on_after(self):
        x, y = self.job("heavy.lock", SIMS), self.job("heavy.slot2", "priority: training"); real = self.m.run_out
        self.m.PS_WAIT = 0.2; self.m.run_out = lambda c, w=5: None if c[0] == "ps" else real(c, w)
        self.m.main(); kids = self.m.children(x.pid); self.assertEqual(len(kids), 3)
        self.assertEqual({self.state(k) for k in kids}, {"T"}); self.assertEqual({self.state(k) for k in self.m.children(y.pid)}, {"S"})
        self.m.main()                                                       # a second silent round pauses nothing twice
        with open(self.m.STATE) as fh: self.assertEqual(len(json.load(fh)), 1)
        # ps answers again. The guard only gets to see this test's own processes: it must never act on the real jobs of this Mac.
        self.m.run_out, self.m.AB, self.m.PS_WAIT, full = real, None, 8, self.m.procs; own = set(kids) | {x.pid}
        self.m.procs = lambda: {k: v for k, v in full().items() if k in own}
        self.m.main(); self.assertEqual({self.state(k) for k in kids}, {"S"})
        with open(self.m.STATE) as fh: self.assertEqual(json.load(fh), [])
    def test_dry_run_pauses_nothing(self):
        x = self.job("heavy.lock", SIMS); real = self.m.run_out; self.m.DRY = True
        self.m.PS_WAIT = 0.2; self.m.run_out = lambda c, w=5: None if c[0] == "ps" else real(c, w); self.m.main()
        self.assertEqual({self.state(k) for k in self.m.children(x.pid)}, {"S"}); self.assertFalse(os.path.exists(self.m.STATE))
    def test_memory_unreadable_is_an_error_not_a_guess(self):
        real = self.m.run_out; self.m = importlib.reload(self.m); self.m.run_out = lambda c, w=5: None
        with self.assertRaises(RuntimeError): self.m.mem()
        self.m.run_out = real

class Queue(SizeBase):
    """The real heavyrun in a folder of its own while the guard stands still (its list exists but is older than 90 s)."""
    def test_a_silent_guard_lets_one_heavy_job_run(self):
        env = dict(os.environ, MEMGUARD_HOME=self.d, HEAVY_MIN_FREE="0", HEAVYRUN_POLL="1")
        self.write(self.d + "/visible.txt", ""); os.utime(self.d + "/visible.txt", (1, 1))
        ps = [subprocess.Popen([os.path.join(ROOT, "heavyrun"), f"dummy {i}", "sleep", "4"], env=env) for i in range(2)]
        read = lambda: open(self.d + "/heavy_queue.log").read() if os.path.exists(self.d + "/heavy_queue.log") else ""
        most, end = 0, time.time() + 60
        while time.time() < end and any(p.poll() is None for p in ps):
            t = read(); most = max(most, t.count("START") - t.count("DONE")); time.sleep(0.2)
        for p in ps: p.wait(10)
        self.assertEqual(most, 1); self.assertEqual(read().count("DONE"), 2)

if __name__ == "__main__": unittest.main()
