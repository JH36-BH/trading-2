"""Durable desk state on the orphan `state` branch.

The branch is a single rolling commit (desk.sqlite + lease.json), updated with
--force-with-lease. The sqlite file is the ledger; git history is not. A lease
stops a second runner from replacing that ledger. Push conflicts retry.
"""
import os, re, json, time, shutil, sqlite3, subprocess, threading, datetime as dt

LEASE_MINUTES = 3


class LostLease(RuntimeError):
    pass


class LeaseBusy(RuntimeError):
    pass


def _scrub(s):
    s = s or ""
    s = re.sub(r"x-access-token:[^@\s]+", "x-access-token:***", s)
    s = re.sub(r"gh[pousr]_[A-Za-z0-9_]+", "***", s)
    return s


def _run(cmd, cwd, check=True, timeout=180):
    p = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(_scrub(f"{cmd}\n{p.stdout}\n{p.stderr}")[:2000])
    p.stdout = _scrub(p.stdout)
    p.stderr = _scrub(p.stderr)
    return p


def _now():
    return dt.datetime.now(dt.timezone.utc)


def make_lease(run_id, released=False, minutes=LEASE_MINUTES):
    now = _now()
    return {
        "run_id": str(run_id),
        "renewed": now.isoformat(timespec="seconds"),
        "expires": (now + dt.timedelta(minutes=minutes)).isoformat(timespec="seconds"),
        "released": bool(released),
        "run_url": os.environ.get("DESK_RUN_URL", ""),
    }


def held_by_other(lease, run_id):
    if not lease or lease.get("released"):
        return False
    if str(lease.get("run_id")) == str(run_id):
        return False
    try:
        exp = dt.datetime.fromisoformat(lease["expires"])
    except Exception:
        return False
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=dt.timezone.utc)
    return exp > _now()


def snapshot_db(con, path):
    if os.path.exists(path):
        os.remove(path)
    dest = sqlite3.connect(path)
    try:
        con.backup(dest)
    finally:
        dest.close()


class StateStore:
    def __init__(self, repo):
        self.repo = repo
        self.wt = "/tmp/desk-state-wt"
        self.lock = threading.Lock()
        self.lost = False

    def _git(self, args, cwd=None, check=True):
        return _run(["git"] + args, cwd or self.repo, check=check)

    def open(self):
        if os.environ.get("GITHUB_ACTIONS") == "true":
            self._git(["config", "user.email", "github-actions[bot]@users.noreply.github.com"])
            self._git(["config", "user.name", "github-actions[bot]"])
        self._git(["fetch", "origin", "state"])
        if os.path.exists(self.wt):
            self._git(["worktree", "remove", "--force", self.wt], check=False)
        self._git(["worktree", "add", "--detach", self.wt, "origin/state"])

    def read_lease(self):
        p = os.path.join(self.wt, "lease.json")
        if not os.path.exists(p):
            return None
        with open(p) as f:
            return json.load(f)

    def _write_lease(self, lease):
        with open(os.path.join(self.wt, "lease.json"), "w") as f:
            json.dump(lease, f, indent=2)
            f.write("\n")

    def _reset(self):
        self._git(["fetch", "origin", "state"])
        self._git(["reset", "--hard", "origin/state"], cwd=self.wt)

    def _commit_and_push(self, message):
        self._git(["add", "-A"], cwd=self.wt)
        c = self._git(["commit", "-m", message], cwd=self.wt, check=False)
        if c.returncode != 0:
            blob = c.stdout + c.stderr
            if "nothing to commit" in blob:
                return True
            raise RuntimeError(_scrub(blob)[:2000])
        expected = self._git(["rev-parse", "origin/state"]).stdout.strip()
        p = self._git([
            "push", f"--force-with-lease=refs/heads/state:{expected}",
            "origin", "HEAD:state",
        ], cwd=self.wt, check=False)
        if p.returncode != 0:
            return False
        self._git(["fetch", "origin", "state"])
        return True

    def _push_tree(self, message, edit, retries=6):
        with self.lock:
            last = "state push failed"
            for i in range(retries):
                self._reset()
                lease = self.read_lease()
                edit(lease)
                if self._commit_and_push(message):
                    self.lost = False
                    return
                last = "force-with-lease rejected"
                time.sleep(1 + i)
            raise RuntimeError(last)

    def acquire(self, run_id, dest_sqlite, wait_s=240):
        """Take the lease if it is free or expired. Copy the ledger into dest_sqlite."""
        deadline = time.time() + wait_s
        while True:
            try:
                def edit(lease, _run_id=run_id):
                    if held_by_other(lease, _run_id):
                        raise LeaseBusy(f"held by {lease.get('run_id')} until {lease.get('expires')}")
                    self._write_lease(make_lease(_run_id, released=False))

                self._push_tree(f"lease acquire {run_id}", edit, retries=3)
                os.makedirs(os.path.dirname(dest_sqlite), exist_ok=True)
                shutil.copy(os.path.join(self.wt, "desk.sqlite"), dest_sqlite)
                return True
            except LeaseBusy as e:
                if time.time() > deadline:
                    print(f"lease busy, not starting: {e}", flush=True)
                    return False
                time.sleep(10)

    def renew(self, run_id):
        def edit(lease, _run_id=run_id):
            if not lease or str(lease.get("run_id")) != str(_run_id) or lease.get("released"):
                if held_by_other(lease, _run_id) or (lease or {}).get("released"):
                    raise LostLease(f"lease is {lease}")
            self._write_lease(make_lease(_run_id, released=False))

        try:
            self._push_tree(f"lease renew {run_id}", edit, retries=2)
        except LostLease:
            self.lost = True
            raise

    def push_sqlite(self, con, run_id, released=False):
        snap = "/tmp/desk-push-snapshot.sqlite"
        snapshot_db(con, snap)
        src = sqlite3.connect(snap)
        try:
            n = src.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        finally:
            src.close()

        def edit(lease, _run_id=run_id, _released=released, _snap=snap):
            if held_by_other(lease, _run_id):
                raise LostLease(f"lease held by {lease.get('run_id')}")
            if lease and lease.get("released") and str(lease.get("run_id")) != str(_run_id):
                raise LostLease("lease already released by another run")
            shutil.copy(_snap, os.path.join(self.wt, "desk.sqlite"))
            self._write_lease(make_lease(_run_id, released=_released))

        try:
            self._push_tree(
                f"state run {run_id} trades {n} released={str(released).lower()}",
                edit, retries=6)
        except LostLease:
            self.lost = True
            raise
        return n
