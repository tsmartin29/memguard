#!/usr/bin/env python3
"""memcap: a hard memory cap on macOS, measured by physical footprint (compressed pages included, which ps RSS leaves out).

    memcap [--limit 2G] [--every 0.1] -- command args...     run a command; when it and everything it started hold more than the limit
                                                             TOGETHER, all of it is killed. Exit code 137, and one line on stderr says who held how much.
    memcap --watch DIR [--limit 3G] [--every 0.5] [--for S]  kill any SINGLE process of yours whose working folder is DIR or below it and that holds more.
                                                             Give it a folder that only agents work in. It never touches itself or the processes above it.

memguard.py looks every 15 s and acts when the whole Mac is low. A runaway test can take about 1 GB a second, so by then it can be too late; memcap closes that gap."""
import argparse, ctypes, os, re, signal, subprocess, sys, time

LIB = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True) if sys.platform == "darwin" else None
GB = 1 << 30
NEAR_S = .02                                           # so often it looks from a quarter of the cap on: a tight loop can take several GB in half a second


class _Vnode(ctypes.Structure):
    _fields_ = [("stat", ctypes.c_char * 152), ("path", ctypes.c_char * 1024)]


class _Paths(ctypes.Structure):
    _fields_ = [("cwd", _Vnode), ("root", _Vnode)]


def footprint(pid):
    """ri_phys_footprint in bytes; 0 when the process is gone or not ours."""
    b = (ctypes.c_uint64 * 64)()                       # rusage_info_v2: uuid (16 bytes), 7 counters, then ri_phys_footprint
    return b[9] if LIB.proc_pid_rusage(pid, 2, ctypes.byref(b)) == 0 else 0


def folder(pid):
    p = _Paths()
    n = LIB.proc_pidinfo(pid, 9, ctypes.c_uint64(0), ctypes.byref(p), ctypes.sizeof(p))      # PROC_PIDVNODEPATHINFO
    return p.cwd.path.decode(errors="replace") if n == ctypes.sizeof(p) else ""


def _list(call, *a):
    b = (ctypes.c_int * 16384)()
    n = call(*a, b, ctypes.sizeof(b))
    return b, n


def mine():
    b, n = _list(LIB.proc_listpids, 4, os.getuid())    # PROC_UID_ONLY; the answer is in bytes
    return [p for p in b[:max(0, n) // 4] if p > 0]


def tree(root):
    """root, its descendants, and whatever else is in its session: a child whose parent has ended belongs to launchd, but keeps the session.
    Looked up anew each time, so that a pid that macOS has given to another program is never taken for ours."""
    out, todo = set(), [root]
    while todo:
        p = todo.pop()
        if p in out:
            continue
        out.add(p)
        b, n = _list(LIB.proc_listchildpids, p)
        todo += [c for c in b[:max(0, n)] if c > 0]
    for p in mine():
        try:
            if os.getsid(p) == root:
                out.add(p)
        except OSError:
            pass
    return {p for p in out if footprint(p)}


def kill(pid):
    try:
        os.kill(pid, signal.SIGKILL)
        return True
    except OSError:
        return False


def name(pid):
    r = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    first, _, rest = r.partition(" ")
    return re.sub(r"\s+", " ", os.path.basename(first) + " " + rest)[:120].strip() or "pid %d" % pid


def size(text):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([mg])b?", text.strip().lower())
    if not m or float(m.group(1)) <= 0:
        raise argparse.ArgumentTypeError("a size such as 800M or 2G")
    return int(float(m.group(1)) * {"m": 1 << 20, "g": GB}[m.group(2)])


def run(cmd, limit, every):
    try:
        p = subprocess.Popen(cmd, start_new_session=True)
    except OSError as ex:
        print("memcap: %s" % ex, file=sys.stderr)
        return 127
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, lambda n, _: os.killpg(p.pid, n) if p.poll() is None else None)      # a timeout or Ctrl-C reaches the whole command
    wait = NEAR_S                                      # the first look comes at once
    while True:
        try:
            code = p.wait(wait)
            return code if code >= 0 else 128 - code
        except subprocess.TimeoutExpired:
            pass
        held = {q: footprint(q) for q in tree(p.pid)}
        wait = NEAR_S if sum(held.values()) > limit / 4 else every
        if sum(held.values()) <= limit:
            continue
        top = max(held, key=held.get)
        line = "memcap: killed, %.1f GB in %d processes (cap %.1f GB). Largest: %.1f GB, %s" % (sum(held.values()) / GB, len(held), limit / GB, held[top] / GB, name(top))
        left = held
        for _ in range(5):                             # again, for what was started in between
            for q in sorted(left, key=lambda q: -held.get(q, 0)):
                kill(q)
            p.poll()
            time.sleep(.05)
            left = tree(p.pid) - {p.pid}
            if not left:
                break
        p.wait()
        print(line, file=sys.stderr, flush=True)
        return 137


def above():
    out, p = {os.getpid()}, os.getppid()
    while p > 1 and p not in out:
        out.add(p)
        r = subprocess.run(["ps", "-o", "ppid=", "-p", str(p)], capture_output=True, text=True).stdout.strip()
        p = int(r) if r.isdigit() else 0
    return out


def watch(top, limit, every, secs):
    top, spare, end = os.path.realpath(top), above(), time.time() + secs if secs else None
    if top in ("/", os.path.realpath(os.path.expanduser("~"))):
        print("memcap: %s is too wide. Give a folder that only agents work in." % top, file=sys.stderr)
        return 2
    while end is None or time.time() < end:
        for q in mine():
            f = footprint(q)
            if f <= limit or q in spare:
                continue
            at = folder(q)
            if at == top or at.startswith(top + "/"):
                what = name(q)
                if kill(q):
                    print("%s memcap: killed %d, %.1f GB (cap %.1f GB): %s" % (time.strftime("%F %T"), q, f / GB, limit / GB, what), flush=True)
        time.sleep(every)
    return 0


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    cmd = a[a.index("--") + 1:] if "--" in a else []
    p = argparse.ArgumentParser(prog="memcap", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--limit", type=size, default=2 * GB, metavar="SIZE", help="such as 800M or 2G (default 2G)")
    p.add_argument("--every", type=float, default=0, metavar="S", help="seconds between two looks (default 0.1 for a command, 0.5 with --watch)")
    p.add_argument("--watch", metavar="DIR")
    p.add_argument("--for", type=float, dest="secs", default=0, metavar="S", help="with --watch: end after this many seconds")
    o = p.parse_args(a[:a.index("--")] if "--" in a else a)
    if LIB is None:
        p.error("macOS only")
    if bool(cmd) == bool(o.watch):
        p.error("give a command after --, or --watch DIR")
    every = max(.02, o.every or (.5 if o.watch else .1))
    return watch(o.watch, o.limit, every, o.secs) if o.watch else run(cmd, o.limit, every)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
