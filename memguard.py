#!/usr/bin/env python3
"""memguard: a small RAM / swap / disk guard for Macs that run many AI-agent sessions at once.

Runs every ~15 s from launchd. It stops background jobs started by a Claude Code session
(python scripts, renders, test suites, builds...) BEFORE the Mac runs out of memory.

It only touches processes STARTED BY an agent session (some ancestor matches `session_pattern`) or by the
`heavyrun` queue wrapper. It never touches protected apps (browsers, the Claude app, Finder, system processes).

  available memory < pause_avail_gb   or pressure WARN      -> pause (SIGSTOP) the biggest session job
  available memory < kill_avail_gb    or pressure CRITICAL  -> stop the biggest session job (SIGTERM, up to stop_grace_seconds
                                                             to save its work, then SIGKILL)
  more heavy jobs than the memory budget allows              -> pause the newer ones
  paused jobs resume one at a time once memory is back above resume_avail_gb
  stuck rule: low memory for stuck_seconds with jobs paused  -> stop the lowest-ranked paused job
  pressure level 2 (macOS "warn") can last for hours with plenty of memory free, so by default (level2_one_job) one job
    may keep running at level 2 while available memory is above pause_avail_gb + level2_run_margin_gb, and when nothing
    is running the smallest paused job is resumed (deadlock breaker) once available is above pause_avail_gb + level2_resume_margin_gb

It also acts as the dispatcher for the `heavyrun` queue: it decides which queued jobs may start next
(priority tickets, then rank.txt order, then first come first served) and holds all new heavy jobs while
swap is high or the disk is nearly full. Heavy jobs start one at a time, and only when the memory a job names in its
label ("render (10 GB)") fits beside what is free. An optional manual_order file lets a UI drag-and-drop re-rank the queue.
Timing lane: `HEAVY_TIMING=1 heavyrun ...` opens a quiet window (no new job starts) so a benchmark runs on a quiet machine.
Usage-limit prompt: with a usage.json (see usagegate.py) it asks what to do when weekly Claude usage is high; your choice can hold the queue.
No endless waiting: an overloaded Mac can stop answering `ps`. Every system command here gets a few seconds; when ps stays
silent, the running heavy jobs are paused until it answers again, and nothing new starts.
Afterburner: `afterburner on 2h` (afterburner.py) raises the queue caps for a while (more heavy slots as memory allows, a second light
slot, nice 10) and drops back by itself. The memory floors never change in any mode.

Config: $MEMGUARD_CONFIG, else $MEMGUARD_HOME/config.json (default home: ~/.config/memguard). See config.example.json.
Usage:  memguard.py            one pass (this is what launchd runs)
        memguard.py --dry-run  one pass, log what it WOULD do, send no signals
        memguard.py --status   print memory, thresholds and the jobs it can see
"""
import json, os, re, signal, subprocess, sys, tempfile, time

HOME_DIR = os.path.expanduser(os.environ.get("MEMGUARD_HOME", "~/.config/memguard"))
CONFIG_FILE = os.path.expanduser(os.environ.get("MEMGUARD_CONFIG", os.path.join(HOME_DIR, "config.json")))
GB = 1 << 30

DEFAULTS = {
    # thresholds, in GB of memory macOS says it can hand out (tuned for a 24 GB Mac; lower them for 16 GB)
    "pause_avail_gb": 6, "kill_avail_gb": 3, "resume_avail_gb": 9,
    "heavy_job_gb": 1.5,          # a job above this counts as "heavy"
    "min_job_mb": 300,            # ignore session jobs smaller than this
    "second_ok_gb": 10, "second_pause_gb": 7,    # extra heavy jobs resume above / are paused below
    "slot2_avail_gb": 10, "slot3_avail_gb": 14,  # the 2nd / 3rd heavy job may start at this much available memory
    "max_heavy_jobs": 3,          # at most this many heavy jobs keep running (heavyrun has 3 slots; afterburner can add more)
    # Named sizes: a heavy job starts only when the memory its label names ("render (10 GB)", the largest GB number counts) fits beside
    # what is free, less what jobs started in the last size_settle_seconds have named and may not have taken yet. One start per
    # start_gap_seconds, so the next job sees what the last one takes. default_job_gb = a label without a size. size_gate False = off.
    "size_gate": True, "default_job_gb": 3, "start_gap_seconds": 60, "size_settle_seconds": 300,
    "ps_wait_seconds": 8,         # how long ps may take to answer (asked twice) before the running heavy jobs are paused
    # Stopping a job: SIGTERM, then up to stop_grace_seconds for it to save its work (a training run writing a checkpoint), then SIGKILL.
    # The grace is only 3 s when memory was already under kill_avail_gb, and it is cut short if memory falls under stop_hard_avail_gb.
    "stop_grace_seconds": 30, "stop_hard_avail_gb": 1.5,
    # Afterburner (afterburner.py): while it is on, each heavy job past the 3rd needs this much more available memory
    # (4th at slot3_avail_gb + 1 x this, 5th at + 2 x this ...). The other afterburner_* settings are read by afterburner.py.
    "afterburner_extra_slot_gb": 3,
    "disk_hold_gb": 6.5,          # no NEW heavy job while disk free is below this
    # Swap: macOS keeps old swap long after memory pressure is gone, so swap alone would hold jobs for hours.
    # Hold only when swap is above swap_hard_gb, or above swap_hold_gb while available memory is under swap_low_avail_gb.
    "swap_hold_gb": 6, "swap_low_avail_gb": 8, "swap_hard_gb": 10,
    # macOS can sit at pressure level 2 for hours with several GB free. With level2_one_job, level 2 alone does not pause the
    # last running job (needs available > pause_avail_gb + level2_run_margin_gb), and if everything is paused at level 2 the
    # smallest paused job is resumed once available > pause_avail_gb + level2_resume_margin_gb. False = pause on any level 2.
    "level2_one_job": True, "level2_run_margin_gb": 1, "level2_resume_margin_gb": 2,
    # With level2_one_job, a SECOND job may also keep running at level 2 while available memory is at least this (0 = off).
    "level2_two_jobs_gb": 8,
    # Jobs started under a heavyrun ticket whose label matches priority_pattern are not paused by pressure level 2;
    # they are paused only when available memory drops under pause_avail_gb (and killed under kill_avail_gb).
    "protect_priority_jobs": True,
    # Jobs whose queue label matches this regex (case-insensitive) are stopped last by the stuck rule and are never moved by manual_order.
    # Empty string = no priority labels.
    "priority_pattern": "priority",
    # Timing lane (HEAVY_TIMING=1 heavyrun ...): the longest a timing job waits for the other running jobs to finish before it starts anyway.
    "timing_max_wait_minutes": 20,
    # Usage-limit prompt (Claude Code plans), see usagegate.py: ask once per weekly window when weekly usage reaches usage_threshold_pct
    # or paid extra usage starts. It acts only when usage.json exists. notify_command (optional) is run through the shell with the
    # message in $MEMGUARD_MESSAGE and $MEMGUARD_TITLE (and on stdin), e.g. a phone push:
    #   "notify_command": "curl -s -H \"Title: $MEMGUARD_TITLE\" -d \"$MEMGUARD_MESSAGE\" https://ntfy.sh/your-topic"
    "usage_prompt": True, "usage_threshold_pct": 95, "notify_command": "",
    "stall_alert_minutes": 45,    # one notification (and a line in stalled.txt) when a queued job waits this long; 0 = off
    "disk_path": "~",             # which disk to watch
    "stuck_seconds": 300, "stuck_interval_seconds": 60,
    # regexes matched against the full command line
    "session_pattern": r"(claude-code/[^ ]*/claude|\.local/share/claude/versions/[^ ]+|/bin/claude)( |$)",
    "protect_pattern": r"(Claude\.app|WindowServer|Google Chrome|Safari|Firefox|Finder|loginwindow|launchd|kernel_task|Dock|SystemUIServer|memguard)",
    "protect_extra": "",          # your own additions, e.g. "Ableton|Logic Pro|Xcode"
    "headless_pattern": r"--headless|for Testing|puppeteer|playwright",   # browsers started by a session ARE jobs
    "notify": True,               # macOS notification when a job is paused or killed
}

def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_FILE) as f: cfg.update(json.load(f))
    except FileNotFoundError: pass
    except Exception as e: print(f"memguard: bad config {CONFIG_FILE}: {e!r}; using defaults", file=sys.stderr)
    return cfg

CFG = load_config()
HERE = HOME_DIR
MANUAL = os.path.join(HERE, "manual_order")
os.makedirs(HERE, exist_ok=True)
LOG, STATE = os.path.join(HERE, "memguard.log"), os.path.join(HERE, "paused.json")
PAUSE_AVAIL, KILL_AVAIL, RESUME_AVAIL = (int(CFG[k] * GB) for k in ("pause_avail_gb", "kill_avail_gb", "resume_avail_gb"))
HEAVY, MIN_JOB = int(CFG["heavy_job_gb"] * GB), int(CFG["min_job_mb"]) << 20
SECOND_OK, SECOND_PAUSE = int(CFG["second_ok_gb"] * GB), int(CFG["second_pause_gb"] * GB)
SLOT2_AVAIL, SLOT3_AVAIL = int(CFG["slot2_avail_gb"] * GB), int(CFG["slot3_avail_gb"] * GB)
MAX_HEAVY = int(CFG["max_heavy_jobs"])
L2_RUN, L2_RESUME = int(CFG["level2_run_margin_gb"] * GB), int(CFG["level2_resume_margin_gb"] * GB)
PRIORITY_RE = re.compile(CFG["priority_pattern"], re.I) if CFG["priority_pattern"] else None
SESSION_RE = re.compile(CFG["session_pattern"])
PROTECT = re.compile(CFG["protect_pattern"] + (("|" + CFG["protect_extra"]) if CFG["protect_extra"] else ""), re.I)
HEADLESS = re.compile(CFG["headless_pattern"], re.I)
STOP_GRACE = float(os.environ.get("MEMGUARD_STOP_GRACE", CFG["stop_grace_seconds"]))
STOP_HARD_AVAIL = int(CFG["stop_hard_avail_gb"] * GB)
EXTRA_SLOT_AVAIL = int(CFG["afterburner_extra_slot_gb"] * GB)
SIZE_DEFAULT, START_GAP, SIZE_SETTLE = int(CFG["default_job_gb"] * GB), float(CFG["start_gap_seconds"]), float(CFG["size_settle_seconds"])
SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*GB\b", re.I)
PS_WAIT = float(CFG["ps_wait_seconds"])
DRY = False
SELF_PID = os.getpid()

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try: import afterburner as AB   # optional; a broken or missing afterburner.py must never stop the guard
except Exception: AB = None
NORMAL_CAPS = dict(heavy_cap=3, light_slots=1, nice=15)

def ab_caps():
    """Queue caps in force: {heavy_cap, light_slots, nice}. Normal mode unless afterburner is on (and fresh)."""
    try: return AB.caps(here=HERE) if AB else dict(NORMAL_CAPS)
    except Exception: return dict(NORMAL_CAPS)

def mem_slots(avail, cap=3):
    """Heavy jobs memory allows at once: 1, 2nd at slot2_avail_gb, 3rd at slot3_avail_gb. With a cap above 3 (afterburner) each
    further job needs afterburner_extra_slot_gb more. Never more than `cap`. With cap 3 this is exactly the normal tiers."""
    n = 1 + (avail >= SLOT2_AVAIL) + (avail >= SLOT3_AVAIL)
    while n < cap and n >= 3 and avail >= SLOT3_AVAIL + (n - 2) * EXTRA_SLOT_AVAIL: n += 1
    return min(n, max(cap, 1))

def g(b): return f"{b / GB:.1f} GB"

def log(msg):
    with open(LOG, "a") as f: f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + ("[dry-run] " if DRY else "") + msg + "\n")
    try:
        if os.path.getsize(LOG) > 2 << 20: os.replace(LOG, LOG + ".1")
    except OSError: pass

def notify(msg):
    if DRY or not CFG["notify"]: return
    safe = msg.replace('"', "'")
    run_out(["osascript", "-e", f'display notification "{safe}" with title "memguard"'])

def run_out(cmd, wait=5):
    """What a command prints, or None when it has not ended after `wait` seconds.
    subprocess.run(timeout=...) is not enough: after the timeout it waits again for the child, and a child stuck in the kernel
    cannot be killed, so the guard would hang with it. Here such a child is left behind."""
    with tempfile.TemporaryFile() as f:
        p = subprocess.Popen(cmd, stdout=f, stderr=subprocess.DEVNULL)
        end = time.time() + wait
        while p.poll() is None:
            if time.time() > end:
                try: p.kill()
                except OSError: pass
                return None
            time.sleep(0.02)
        f.seek(0); return f.read().decode("utf-8", "replace")

def mem():
    """(available bytes, pressure level 1 normal / 2 warn / 4 critical)"""
    out = run_out(["vm_stat"])
    if not out: raise RuntimeError("vm_stat gave no answer")
    ps = int(re.search(r"page size of (\d+)", out).group(1))
    pg = lambda k: int(re.search(rf"{k}:\s+(\d+)", out).group(1)) if re.search(rf"{k}:\s+(\d+)", out) else 0
    avail = (pg("Pages free") + pg("Pages inactive") + pg("Pages speculative") + pg("Pages purgeable")) * ps
    lvl = int((run_out(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"]) or "").strip() or 1)
    # vm_stat's free+inactive undercounts what macOS can really hand out (reclaimable cache, compression), so also
    # use macOS's own "memory free percentage" (what `memory_pressure` reports) and take the larger of the two.
    try:
        mp = run_out(["memory_pressure"], 10) or ""
        pct = int(re.search(r"free percentage:\s*(\d+)", mp).group(1))
        total = int(run_out(["sysctl", "-n", "hw.memsize"]).strip())
        avail = max(avail, total * pct // 100)
    except Exception as e: log(f"memory_pressure read failed: {e!r}")
    return avail, lvl

def procs():
    """Every process by pid, or None when ps gives no answer (asked twice)."""
    cmd = ["ps", "-axo", "pid=,ppid=,rss=,state=,etime=,command="]
    out = run_out(cmd, PS_WAIT) or run_out(cmd, PS_WAIT)
    if not out: return None
    P = {}
    for line in out.splitlines():
        p = line.split(None, 5)
        if len(p) < 6: continue
        P[int(p[0])] = dict(pid=int(p[0]), ppid=int(p[1]), rss=int(p[2]) * 1024, state=p[3], etime=p[4], cmd=p[5])
    # RSS misses GPU/Metal memory (a training job can show 0.75 GB RSS but a 7 GB real footprint). Use top's MEM (footprint).
    try:
        t = run_out(["top", "-l", "1", "-stats", "pid,mem"], 10) or ""
        mult = {"B": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30}
        for line in t.splitlines():
            m = re.match(r"\s*(\d+)\s+([\d.]+)([BKMG])", line)
            if m and int(m.group(1)) in P:
                c = P[int(m.group(1))]; c["rss"] = max(c["rss"], int(float(m.group(2)) * mult[m.group(3)]))
    except Exception as e: log(f"footprint read failed: {e!r}")
    return P

def is_session(c): return bool(SESSION_RE.search(c["cmd"]))
def is_heavyrun(c): return "/heavyrun " in c["cmd"] or c["cmd"].endswith("/heavyrun")

def session_jobs(P):
    jobs = []
    for c in P.values():
        headless = HEADLESS.search(c["cmd"])
        if c["pid"] == SELF_PID or (PROTECT.search(c["cmd"]) and not headless) or is_session(c): continue
        a, seen = P.get(c["ppid"]), 0
        while a and seen < 40:
            if is_session(a) or is_heavyrun(a): jobs.append(c); break   # heavyrun jobs count even when detached (nohup)
            a, seen = P.get(a["ppid"]), seen + 1
    # group: a job = the top process under the session plus its children's memory
    by = {c["pid"]: c for c in jobs}
    roots = [c for c in jobs if c["ppid"] not in by]
    kids = {}
    for c in jobs: kids.setdefault(c["ppid"], []).append(c["pid"])
    def tree(r):
        tot, stack, pids = 0, [r["pid"]], []
        while stack:
            x = stack.pop(); pids.append(x); tot += by[x]["rss"]; stack += kids.get(x, [])
        return tot, pids
    out = []
    for r in roots:
        tot, pids = tree(r)
        if tot >= MIN_JOB: out.append(dict(root=r["pid"], pids=pids, rss=tot, cmd=r["cmd"][:140], etime=r["etime"]))
    return out

def secs(et):
    d, _, hms = et.rpartition("-"); parts = [int(x) for x in hms.split(":")]
    while len(parts) < 3: parts.insert(0, 0)
    return int(d or 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]

def sig(job, s):
    if DRY: return
    for p in job["pids"]:
        # never -1 (every process you own), 0 (our own group), 1 (launchd) or ourselves: anthropics/claude-code#104156
        if not isinstance(p, int) or p < 2 or p == os.getpid(): continue
        try: os.kill(p, s)
        except ProcessLookupError: pass

def stop_job(job):
    """SIGTERM, then wait up to STOP_GRACE s for the job to save and exit, then SIGKILL whatever is left. -> (how, seconds)"""
    if DRY: return "dry-run", 0.0
    sig(job, signal.SIGCONT); sig(job, signal.SIGTERM)
    t0 = time.time(); a0, _ = mem()
    grace = STOP_GRACE if a0 >= KILL_AVAIL else 3.0
    while time.time() - t0 < grace:
        alive = []
        for p in job["pids"]:
            if not isinstance(p, int) or p < 2 or p == os.getpid(): continue
            try: os.kill(p, 0)
            except (ProcessLookupError, PermissionError): continue
            st = run_out(["ps", "-o", "stat=", "-p", str(p)])
            st = "?" if st is None else st.strip()   # no answer: count it as still there
            if st and not st.startswith("Z"): alive.append(p)   # an exited-but-unreaped (zombie) job counts as stopped
        if not alive: return "saved", time.time() - t0
        if mem()[0] < STOP_HARD_AVAIL: break
        time.sleep(0.5)
    sig(job, signal.SIGKILL)
    return "forced", time.time() - t0

def children(pid):
    """The processes below pid, found with pgrep, which can still answer when ps does not."""
    out, stack = [], [pid]
    while stack and len(out) < 2000:
        for x in (run_out(["pgrep", "-P", str(stack.pop())], 3) or "").split():
            if x.isdigit() and int(x) > 1 and int(x) not in out: out.append(int(x)); stack.append(int(x))
    return out

def pause_blind(paused):
    """ps gives no answer: the Mac is overloaded and nothing can say by what. Pause (never kill) every heavy job of the queue; the usual
    rules resume them one at a time once ps answers. Priority jobs go on (protect_priority_jobs). Anything a job started outside its
    own process tree (an iOS simulator, for example) is not reached."""
    have = {j["root"] for j in paused}
    for s in HEAVY_SLOT_DIRS:
        try:
            with open(os.path.join(HERE, s, "pid")) as fh: pid = int(fh.read())
            with open(os.path.join(HERE, s, "label")) as fh: label = fh.read().strip()
        except (OSError, ValueError): continue
        if CFG.get("protect_priority_jobs", True) and is_priority(label): continue
        pids = children(pid)
        if not pids or pids[0] in have: continue
        j = dict(root=pids[0], pids=pids, rss=size_of(label), cmd=label[:140], etime="0:00")
        sig(j, signal.SIGSTOP); paused.append(j)
        log(f"PAUSED (ps gives no answer, the Mac is overloaded) pid {j['root']}, {len(pids)} process(es): {label}")
        notify("Paused a big background job: the Mac is overloaded")
    return paused

def read_rank():
    """rank.txt: one label fragment per line, '#' comments, a line 'PARK' sends everything below it to the back."""
    rank, park = [], False
    try:
        for line in open(os.path.join(HERE, "rank.txt")):
            line = line.strip()
            if not line or line.startswith("#"): continue
            if line == "PARK": park = True; continue
            rank.append((line.lower(), park))
    except OSError: pass
    return rank

def should_pause_at_level(avail, lvl, n_live):
    """Pressure level 2 pauses a job, except (level2_one_job) a single running job while available is comfortably above the pause line."""
    if lvl < 2: return False
    if not CFG["level2_one_job"]: return True
    two = CFG.get("level2_two_jobs_gb", 0)
    limit = 2 if two and avail >= two * GB else 1
    return avail < PAUSE_AVAIL + L2_RUN or n_live > limit

def is_priority(label): return bool(PRIORITY_RE and PRIORITY_RE.search(label))

def under_priority_ticket(j, P):
    """True when the job was started by a heavyrun ticket whose command line (label) matches priority_pattern."""
    a, n = P.get(j["root"]), 0
    while a and n < 40:
        if is_heavyrun(a): return is_priority(a["cmd"])
        a, n = P.get(a["ppid"]), n + 1
    return False

def read_manual_order(path=None):
    """manual_order: ticket file names (as in queue*/ and queue*_hold/), one per line; text after whitespace is just a label for humans."""
    out = []
    try:
        for line in open(path or MANUAL):
            line = line.strip()
            if line and not line.startswith("#"): out.append(line.split()[0])
    except OSError: pass
    return out

def apply_manual_order(normal, T, manual):
    """Listed tickets swap among the positions they already hold in the rank order. Unlisted, unknown, duplicate, "0-" priority
    and priority-pattern tickets keep their places, and new tickets still follow rank.txt."""
    seen, movable = set(), []
    for f in manual:
        if f in seen or f not in normal or f.startswith("0-") or is_priority(T[f][1]): continue
        seen.add(f); movable.append(f)
    slots = sorted(normal.index(f) for f in movable)
    out = list(normal)
    for pos, f in zip(slots, movable): out[pos] = f
    return out

def pausable_jobs(live, P, avail):
    """Jobs the pause rules may stop: everything below pause_avail_gb, otherwise all but protected priority jobs."""
    if avail < PAUSE_AVAIL or not CFG.get("protect_priority_jobs", True): return live
    return [j for j in live if not under_priority_ticket(j, P)]

AUTOSAVE_EVERY = int(os.environ.get("MEMGUARD_AUTOSAVE_SECS", "300"))   # 0 turns it off
AUTOSAVE_CMD = os.environ.get("MEMGUARD_AUTOSAVE_CMD", "")             # a command that snapshots/commits your work
def autosave_tick(now=None):
    """Every AUTOSAVE_EVERY seconds start AUTOSAVE_CMD in the background (if set). The command should take its own lock;
    a failure here never stops the guard."""
    if not AUTOSAVE_CMD or AUTOSAVE_EVERY <= 0: return False
    stamp = os.path.join(HERE, "autosave.last"); now = now or time.time()
    try: last = os.path.getmtime(stamp)
    except OSError: last = 0
    if now - last < AUTOSAVE_EVERY: return False
    open(stamp, "w").write(time.strftime("%Y-%m-%d %H:%M:%S\n"))
    cmd = [os.path.expanduser(x) for x in AUTOSAVE_CMD.split()]
    subprocess.Popen(["nice", "-n", "15"] + cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return True

def main():
    try:
        if autosave_tick(): log("autosave: started")
    except Exception as e: log(f"autosave error: {e!r}")
    try: paused = json.load(open(STATE))
    except Exception: paused = []
    P = procs()
    if P is None:
        log("ps gave no answer: heavy jobs are paused until it does")
        paused = pause_blind(paused)
        if not DRY: json.dump(paused, open(STATE, "w"))
        return
    paused = [j for j in paused if j["root"] in P]
    avail, lvl = mem(); jobs = session_jobs(P)
    # Afterburner: auto-off / drop check (time up, pressure, load, battery, drop apps). It never pauses or kills anything itself.
    if AB and not DRY:
        try: cap = AB.check(lvl, {p: c["cmd"] for p, c in P.items()}, here=HERE, log=log, notify=notify)["heavy_cap"]
        except Exception as e: cap = NORMAL_CAPS["heavy_cap"]; log(f"afterburner check error: {e!r}")
    else: cap = ab_caps()["heavy_cap"]
    keep = max(MAX_HEAVY, mem_slots(avail, cap))   # heavy jobs allowed side by side; more only in afterburner, as memory allows
    pz = {j["root"] for j in paused}
    live = sorted([j for j in jobs if j["root"] not in pz], key=lambda j: -j["rss"])
    if (avail < KILL_AVAIL or lvl >= 4) and jobs:
        j = max(jobs, key=lambda j: j["rss"]); how, took = stop_job(j)
        paused = [p for p in paused if p["root"] != j["root"]]
        log(f"KILLED (available {g(avail)}, level {lvl}) pid {j['root']} {g(j['rss'])} [{how} after {took:.1f} s]: {j['cmd']}")
        notify(f"Stopped a {g(j['rss'])} background job to keep the Mac running")
    elif (avail < PAUSE_AVAIL or should_pause_at_level(avail, lvl, len(live))) and pausable_jobs(live, P, avail):
        j = pausable_jobs(live, P, avail)[0]; sig(j, signal.SIGSTOP); paused.append(j)
        log(f"PAUSED (available {g(avail)}, level {lvl}) pid {j['root']} {g(j['rss'])}: {j['cmd']}")
        notify(f"Paused a {g(j['rss'])} background job: memory low")
    else:
        heavy = sorted([j for j in live if j["rss"] >= HEAVY], key=lambda j: secs(j["etime"]), reverse=True)
        # keep the oldest heavy job(s) running; pause the rest. With plenty of memory more than one may run.
        for j in heavy[1 if avail < SECOND_PAUSE else keep:]:
            sig(j, signal.SIGSTOP); paused.append(j)
            log(f"QUEUED (too many heavy jobs) pid {j['root']} {g(j['rss'])}: {j['cmd']}")
        if paused and lvl == 2 and not live and CFG["level2_one_job"] and avail > PAUSE_AVAIL + L2_RESUME:
            # deadlock breaker: level 2 with nothing running would keep every job paused for good; smallest job first
            j = min(paused, key=lambda j: j["rss"]); paused.remove(j); sig(j, signal.SIGCONT)
            log(f"RESUMED one job at level 2 (available {g(avail)}) pid {j['root']}: {j['cmd']}")
        elif paused and lvl == 1 and ((not heavy and avail > RESUME_AVAIL) or (len(heavy) < keep and avail > SECOND_OK)):
            j = paused.pop(0); sig(j, signal.SIGCONT)
            log(f"RESUMED (available {g(avail)}) pid {j['root']}: {j['cmd']}")
    # STUCK rule: pausing keeps a job's memory, so a pile of paused jobs can hold the Mac below the resume line forever.
    # If memory has stayed low for stuck_seconds while jobs are paused, stop (TERM) the lowest-ranked paused job,
    # one per stuck_interval. Jobs whose queue label matches priority_pattern are stopped last.
    stuck_f = os.path.join(HERE, "stuck.json")
    try: stuck = json.load(open(stuck_f))
    except Exception: stuck = {}
    now = time.time()
    if paused and avail < RESUME_AVAIL:
        stuck.setdefault("since", now)
        if now - stuck["since"] > CFG["stuck_seconds"] and now - stuck.get("last_kill", 0) > CFG["stuck_interval_seconds"]:
            def label_of(j):
                a, n = P.get(j["root"]), 0
                while a and n < 40:
                    if is_heavyrun(a): return a["cmd"].split("heavyrun", 1)[1].strip()
                    a, n = P.get(a["ppid"]), n + 1
                return ""
            rank = [f for f, _ in read_rank()]
            def badness(j):
                lab = label_of(j).lower()
                if is_priority(lab): return (0, 0)
                pos = next((i for i, f in enumerate(rank) if f in lab), len(rank))
                return (1, pos)
            j = max(paused, key=lambda j: (badness(j), j["rss"]))
            how, took = stop_job(j)
            paused = [p for p in paused if p["root"] != j["root"]]
            stuck["last_kill"] = now
            log(f"STOPPED (stuck: memory low {int(now - stuck['since'])} s with jobs paused, {how} after {took:.1f} s) pid {j['root']} {g(j['rss'])} [{label_of(j) or 'no queue label'}]: {j['cmd']}")
            notify(f"Stopped a paused {g(j['rss'])} job to free memory")
    else:
        stuck = {}
    if not DRY:
        json.dump(stuck, open(stuck_f, "w"))
        json.dump(paused, open(STATE, "w"))

# ---- dispatcher for the heavyrun queue ----
# heavyrun waiters start when their ticket is listed in visible.txt (heavy lane) or visible_light.txt (light lane).
# We keep only the next job(s) visible and park the rest in a "hold" folder (waiters keep waiting; nothing is killed).
# Order: priority tickets (name starts "0-"), then rank.txt order (adjusted by manual_order), then first come first served.
# Dead tickets (waiter gone) are removed so they can't block the queue.

def disk_and_swap():
    try:
        st = os.statvfs(os.path.expanduser(CFG["disk_path"])); disk_free = st.f_bavail * st.f_frsize
        sw = run_out(["sysctl", "-n", "vm.swapusage"]) or ""
        used = re.search(r"used = ([\d.]+)([MG])", sw)
        swap_used = float(used.group(1)) * ((1 << 20) if used.group(2) == "M" else GB)
        return disk_free, swap_used
    except Exception: return 99 * GB, 0

def ticket_time(name):
    """Seconds since the epoch encoded in a ticket name ("<stamp>-<pid>" or "0-<stamp>-<pid>"); the stamp may be s, ms or ns."""
    v = int(name.split("-")[-2])
    return v / 1e9 if v > 1e17 else v / 1e3 if v > 1e11 else float(v)

USAGE_HOLD = ""   # set by dispatch() while a usage decision (usagegate.py) holds a lane

def usage_decision():
    """The pause choice from usagegate.py in force (dict) or None. Never raises."""
    if not CFG.get("usage_prompt", True): return None
    try:
        import usagegate
        return usagegate.active_decision(HERE)
    except Exception as e:
        log(f"usage hold error: {e!r}"); return None

def stall_alert(T, want_q, heavy_lane):
    """One notification per ticket that has waited longer than stall_alert_minutes, with the reason; also appended to stalled.txt."""
    mins = CFG.get("stall_alert_minutes", 45)
    if not mins: return
    try:
        seen_p = os.path.join(HERE, "stalled_seen.txt")
        seen = set(open(seen_p).read().split()) if os.path.exists(seen_p) else set()
        held = heavy_lane and os.path.exists(os.path.join(HERE, "hold_disk_swap"))
        for f, (d, label) in T.items():
            if f in want_q or f in seen: continue
            try: waited = time.time() - ticket_time(f)   # ticket names start with a timestamp
            except (ValueError, IndexError): continue
            if waited < mins * 60: continue
            why = "disk/swap hold" if held else "timing quiet window" if TIMING_HOLD else "usage pause" if USAGE_HOLD and not is_priority(label) else "waiting for a free slot"
            with open(os.path.join(HERE, "stalled.txt"), "a") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M')} STALLED {int(waited // 60)} min ({why}): {label}\n")
            notify(f"Job waiting {int(waited // 60)} min ({why}): {label[:60]}")
            seen.add(f)
        with open(seen_p, "w") as fh: fh.write("\n".join(sorted(seen)))
    except Exception as e: log(f"stall alert error: {e!r}")

# ---- timing lane ----
# A benchmark or latency measurement means little if other jobs are loading the machine. `HEAVY_TIMING=1 heavyrun ...` labels the
# ticket "[timing]" (or "[timing max-wait Nm]"). When a timing ticket is next in line the dispatcher opens a QUIET WINDOW: no NEW
# heavy or light job starts (running ones are never paused or killed) until the other running jobs finish or the max wait
# (timing_max_wait_minutes) passes; then the timing job starts and new starts stay held until it ends. Jobs whose label matches
# priority_pattern are never held. Memory, disk and swap gates still apply to the timing job like to any other.
# State: timing_window.json (the window), timing_hold (fresh while new starts are held; heavyrun's light lane reads it).
TIMING_RE = re.compile(r"\[timing(?: max-wait (\d+)m)?\]", re.I)
TIMING_HOLD = ""   # set by the heavy-lane dispatch, read by the light-lane dispatch in the same run
HEAVY_SLOT_DIRS = ("heavy.lock",) + tuple(f"heavy.slot{i}" for i in range(2, (AB.MAX_HEAVY if AB else 3) + 1))   # slot4+ only in afterburner
SLOT_DIRS = HEAVY_SLOT_DIRS + ("light.lock", "light.slot2")
def is_timing(label): return bool(TIMING_RE.search(label))

def running_labels():
    """Queue labels of the jobs holding a heavyrun slot right now (both lanes)."""
    out = []
    for s in SLOT_DIRS:
        p = os.path.join(HERE, s)
        if not os.path.isdir(p): continue
        try: os.kill(int(open(os.path.join(p, "pid")).read().strip()), 0)
        except (OSError, ValueError) as e:
            if not isinstance(e, PermissionError): continue   # holder gone (heavyrun clears the stale slot itself)
        try:
            with open(os.path.join(p, "label")) as fh: out.append(fh.read().strip())
        except OSError: out.append("")
    return out

def timing_gate(order, T, free):
    """Heavy lane: which tickets may start now (at most `free`). Sets TIMING_HOLD for the light lane and writes the timing_hold file."""
    global TIMING_HOLD
    st_f, hold_f = os.path.join(HERE, "timing_window.json"), os.path.join(HERE, "timing_hold")
    try: st = json.load(open(st_f))
    except Exception: st = {}
    lab = lambda f: T[f][1]
    prio = [f for f in order if is_priority(lab(f))]
    run = running_labels()
    run_t = [l for l in run if is_timing(l)]
    others = [l for l in run if not is_priority(l) and not is_timing(l)]
    nc = [f for f in order if not is_priority(lab(f))]
    nxt = nc[0] if nc and is_timing(lab(nc[0])) else None
    now, new, hold = time.time(), {}, ""
    if run_t:
        start = prio[:free]; hold = f"timing job running: {run_t[0]}"
        new = dict(phase="running", label=run_t[0])
        if st.get("phase") != "running" or st.get("label") != run_t[0]:
            log(f"TIMING running: {run_t[0]}; new non-priority starts held while it runs ({len(others)} other job(s) still running)")
    elif nxt:
        same = st.get("phase") == "waiting" and st.get("ticket") == nxt
        since = st.get("since", now) if same else now
        m = TIMING_RE.search(lab(nxt)); maxw = int(m.group(1)) * 60 if m.group(1) else int(CFG["timing_max_wait_minutes"] * 60)
        if not same:
            log(f"TIMING window opened for {lab(nxt)}: new heavy+light starts held; waiting for {len(others)} running job(s): "
                f"{'; '.join(others) or 'none'} (max wait {maxw // 60} min)")
        quiet, waited = not others, now - since
        go = quiet or waited >= maxw
        start = (prio + [nxt])[:free] if go else prio[:free]
        new = dict(phase="waiting", ticket=nxt, since=since, go=st.get("go", False) if same else False)
        if go and nxt in start and not new["go"]:
            new["go"] = True
            why = "quiet" if quiet else f"max wait {maxw // 60} min reached, {len(others)} other job(s) still running"
            log(f"TIMING window {why}: releasing {lab(nxt)} after {int(waited)} s")
        hold = f"quiet window for {lab(nxt)}"
    else:
        if st: log("TIMING window closed: new starts resume")
        cut = next((i for i, f in enumerate(order) if is_timing(lab(f))), len(order))   # tickets behind a timing ticket wait for it
        start = (order[:cut] + [f for f in order[cut:] if is_priority(lab(f))])[:free]
    TIMING_HOLD = hold
    if DRY: return start
    if new != st:
        if new:
            with open(st_f, "w") as fh: json.dump(new, fh)
        elif os.path.exists(st_f): os.remove(st_f)
    if hold:
        with open(hold_f + ".tmp", "w") as fh: fh.write(hold + "\n")
        os.replace(hold_f + ".tmp", hold_f)   # heavyrun: no light-lane shortcut while this file is fresh
    elif os.path.exists(hold_f): os.remove(hold_f)
    return start

# ---- named sizes ----
def size_of(label):
    """The memory a job names in its label: the largest "N GB" in it, or default_job_gb."""
    n = [float(x) for x in SIZE_RE.findall(label or "")]
    return int(max(n) * GB) if n else SIZE_DEFAULT

def running_sizes(now=None):
    """-> (what running jobs have named and may not have taken yet, seconds since the last heavy start or None).
    After size_settle_seconds a job's real use shows in the memory reading, so its named size no longer counts."""
    now, owed, last = now or time.time(), 0, None
    for s in SLOT_DIRS:
        p = os.path.join(HERE, s)
        try:
            with open(os.path.join(p, "pid")) as fh: pid = int(fh.read().strip())
            age = now - os.path.getmtime(os.path.join(p, "pid"))
            os.kill(pid, 0)
        except PermissionError: pass       # alive, just not ours
        except (OSError, ValueError): continue
        heavy = s in HEAVY_SLOT_DIRS
        if heavy: last = age if last is None else min(last, age)
        try:
            with open(os.path.join(p, "label")) as fh: label = fh.read()
        except OSError: label = ""
        if age < SIZE_SETTLE and (heavy or SIZE_RE.search(label)): owed += size_of(label)   # a light job counts only if it names a size
    return owed, last

def size_gate(start, T, avail, running):
    """Of the tickets that may start now, the ONE that fits, or none. The first in line is waited for as long as something runs, so a
    big job is not passed for ever by small ones; when nothing runs and it still does not fit, the next one that fits goes."""
    if not CFG.get("size_gate", True) or not start: return start
    owed, last = running_sizes()
    if last is not None and last < START_GAP: return []
    for f in start:
        need = size_of(T[f][1])
        if need <= avail - owed - (PAUSE_AVAIL if running else KILL_AVAIL): return [f]   # a job that runs alone may use more
        note = os.path.join(HERE, "size_wait")
        try:
            with open(note) as fh: said = fh.read()
        except OSError: said = ""
        if said != f and not DRY:   # one log line per ticket
            with open(note, "w") as fh: fh.write(f)
            log(f"WAITS for memory: needs {g(need)}, available {g(avail)}, kept for jobs just started {g(owed)}: {T[f][1]}")
        if running: return []
    return []

def dispatch(lane="queue", hold="queue_hold", heavy_lane=True):
    Q, H = os.path.join(HERE, lane), os.path.join(HERE, hold); os.makedirs(Q, exist_ok=True); os.makedirs(H, exist_ok=True)
    rank = read_rank()
    T = {}
    for d in (Q, H):
        for f in os.listdir(d):
            path = os.path.join(d, f)
            try: pid = int(f.rsplit("-", 1)[-1]); os.kill(pid, 0)
            except (ValueError, ProcessLookupError):
                if not DRY:
                    try: os.remove(path); log(f"DISPATCH removed dead ticket {f}")
                    except OSError: pass
                continue
            except PermissionError: pass
            try: label = open(path).read().strip()
            except OSError: continue
            T[f] = (d, label)
    def score(f):
        lab = T[f][1].lower()
        for i, (frag, pk) in enumerate(rank):
            if frag in lab: return (2 if pk else 0, i, f)
        return (1, 0, f)
    normal = sorted([f for f in T if not f.startswith("0-")], key=score)
    normal = apply_manual_order(normal, T, read_manual_order())
    prio = sorted(f for f in T if f.startswith("0-"))
    order = prio + normal
    # A usage decision (usagegate.py) holds queued work: "pause_heavy" holds the heavy lane, "pause_all" both lanes. Only tickets whose
    # label matches priority_pattern still start. Running jobs are never touched. The decision clears itself at the weekly reset.
    global USAGE_HOLD
    dec = usage_decision()
    if dec and (dec["choice"] == "pause_all" or heavy_lane):
        order = [f for f in order if is_priority(T[f][1])]
        USAGE_HOLD = "usage pause: " + dec["choice"]
    elif heavy_lane: USAGE_HOLD = ""
    if heavy_lane:   # memory-budget slots
        avail, _ = mem()
        allowed = mem_slots(avail, ab_caps()["heavy_cap"])   # afterburner may raise the cap; the memory tiers still decide
        # Swap lives on the same disk as everything else, so a full disk means no room to swap, which means a crash.
        # No NEW heavy job starts while the disk is nearly full or swap use is high.
        disk_free, swap_used = disk_and_swap()
        hold_f = os.path.join(HERE, "hold_disk_swap")
        swap_bad = swap_used > CFG["swap_hard_gb"] * GB or (swap_used > CFG["swap_hold_gb"] * GB and avail < CFG["swap_low_avail_gb"] * GB)
        if disk_free < CFG["disk_hold_gb"] * GB or swap_bad:
            allowed = 0
            if not os.path.exists(hold_f) and not DRY:
                open(hold_f, "w").write(time.ctime())
                log(f"HOLD new heavy jobs: disk free {g(disk_free)}, swap used {g(swap_used)}")
                notify(f"Holding new big jobs: disk {g(disk_free)} free, swap {g(swap_used)}")
        elif os.path.exists(hold_f) and not DRY:
            os.remove(hold_f); log("HOLD lifted (disk and swap OK)")
        running = sum(1 for s in HEAVY_SLOT_DIRS if os.path.isdir(os.path.join(HERE, s)))
        free = max(0, allowed - running)
        start = timing_gate(order, T, free)   # normally order[:free]; the timing lane may hold starts
        start = size_gate(start, T, avail, running)   # one at a time, and only when its named size fits
        want_q = set(start)
        if not DRY:
            tmp = os.path.join(HERE, "visible.txt.tmp")
            with open(tmp, "w") as fh: fh.write("".join(f + "\n" for f in start))
            os.replace(tmp, os.path.join(HERE, "visible.txt"))
    else:
        light = ab_caps()["light_slots"]   # 1, or 2 in afterburner
        start = [f for f in order if is_priority(T[f][1])][:1] if TIMING_HOLD else order[:light]   # a timing window holds the light lane
        want_q = set(start)
        # heavyrun re-creates its own ticket when the dispatcher parks it, so "first name in the folder" would ignore rank.txt and
        # manual_order. Light-lane waiters start only if named in visible_light.txt (heavyrun falls back to first-come if it is stale).
        if not DRY:
            tmp = os.path.join(HERE, "visible_light.txt.tmp")
            with open(tmp, "w") as fh: fh.write("".join(f + "\n" for f in start))
            os.replace(tmp, os.path.join(HERE, "visible_light.txt"))
    if DRY: return order
    stall_alert(T, want_q, heavy_lane)
    for f, (d, label) in T.items():
        dest = Q if f in want_q else H
        if d != dest:
            try: os.replace(os.path.join(d, f), os.path.join(dest, f))
            except OSError: pass
    return order

def status():
    avail, lvl = mem(); P = procs() or {}   # no answer from ps: no job list, the rest still prints
    print(f"config:      {CONFIG_FILE} ({'found' if os.path.exists(CONFIG_FILE) else 'not found, using defaults'})")
    print(f"available:   {g(avail)}   pressure level {lvl} (1 normal, 2 warn, 4 critical)")
    print(f"thresholds:  pause < {g(PAUSE_AVAIL)}, kill < {g(KILL_AVAIL)}, resume > {g(RESUME_AVAIL)}")
    d, s = disk_and_swap(); print(f"disk free:   {g(d)}   swap used {g(s)}")
    c = ab_caps(); on = c != NORMAL_CAPS
    print(f"afterburner: {'ON' if on else 'off'}   heavy lane up to {mem_slots(avail, c['heavy_cap'])} job(s) now, light lane {c['light_slots']}, nice {c['nice']}")
    for j in sorted(session_jobs(P), key=lambda j: -j["rss"]):
        print(f"  job pid {j['root']:>6}  {g(j['rss']):>8}  {j['cmd'][:90]}")

if __name__ == "__main__":
    if "--status" in sys.argv: status(); sys.exit(0)
    DRY = "--dry-run" in sys.argv
    try: dispatch(); dispatch("queue_light", "queue_light_hold", heavy_lane=False)
    except Exception as e:
        log(f"dispatch error: {e!r}")
        if not DRY:
            try: open(os.path.join(HERE, "visible.txt"), "w").close()   # what cannot be judged does not start
            except OSError: pass
    try: main()
    except Exception as e: log(f"error: {e!r}")
    if not DRY and CFG.get("usage_prompt", True):   # last, so memory protection is never delayed; the dialog is a detached child
        try:
            import usagegate
            usagegate.check(HERE)
        except Exception as e: log(f"usage check error: {e!r}")
