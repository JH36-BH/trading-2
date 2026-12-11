"""Commit specific files to main and push, retrying if main moved.

Used for docs/dashboard.json, reports, and the post-competition schedule removal.
Never adds the sqlite ledger (that lives on the state branch).
"""
import os, re, time, subprocess, threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_local_lock = threading.Lock()


def _scrub(s):
    s = s or ""
    s = re.sub(r"x-access-token:[^@\s]+", "x-access-token:***", s)
    s = re.sub(r"gh[pousr]_[A-Za-z0-9_]+", "***", s)
    return s


def _git(args, check=True):
    p = subprocess.run(["git"] + args, cwd=ROOT, text=True, capture_output=True, timeout=180)
    if check and p.returncode != 0:
        raise RuntimeError(_scrub(f"{args}\n{p.stdout}\n{p.stderr}")[:2000])
    return p


def disable_schedules():
    """Remove cron triggers so the desk stops after the final report. Safe to call twice."""
    changed = []
    for rel in (".github/workflows/paper-engine.yml", ".github/workflows/eod-report.yml"):
        path = os.path.join(ROOT, rel)
        with open(path) as f:
            text = f.read()
        if "SCHEDULE_BEGIN" not in text:
            continue
        new, n = re.subn(
            r"\n  # SCHEDULE_BEGIN\n.*?\n  # SCHEDULE_END\n",
            "\n  # schedule disabled after the Jan 8 2027 close\n",
            text, count=1, flags=re.S)
        if n != 1:
            raise RuntimeError(f"schedule markers missing in {rel}")
        with open(path, "w") as f:
            f.write(new)
        changed.append(rel)
    path = os.path.join(ROOT, "COMPETITION_CLOSED")
    marker = ("Paper competition ended after the 2027-01-08 16:00 America/New_York close.\n"
              "Schedules removed. This file makes any leftover run exit immediately.\n")
    if not os.path.exists(path) or open(path).read() != marker:
        with open(path, "w") as f:
            f.write(marker)
        changed.append("COMPETITION_CLOSED")
    return changed


def publish(paths, message, lock=None):
    """Commit `paths` (repo-relative) to main. No-op if nothing changed."""
    paths = [p for p in paths if os.path.exists(os.path.join(ROOT, p))]
    if not paths:
        print("publish: no files", flush=True)
        return False
    saved = {}
    for p in paths:
        with open(os.path.join(ROOT, p), "rb") as f:
            saved[p] = f.read()
    cm = lock or _local_lock
    with cm:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            _git(["config", "user.email", "github-actions[bot]@users.noreply.github.com"])
            _git(["config", "user.name", "github-actions[bot]"])
        for attempt in range(6):
            for p, data in saved.items():
                dest = os.path.join(ROOT, p)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "wb") as f:
                    f.write(data)
            _git(["add", "--"] + paths)
            quiet = _git(["diff", "--cached", "--quiet"], check=False)
            if quiet.returncode == 0:
                print(f"publish: unchanged ({', '.join(paths)})", flush=True)
                return False
            _git(["commit", "-m", message])
            pushed = _git(["push", "origin", "HEAD:main"], check=False)
            if pushed.returncode == 0:
                print(f"MAIN_PUSHED {message}", flush=True)
                return True
            print(f"main push rejected, retry {attempt + 1}: {_scrub(pushed.stderr)[:400]}", flush=True)
            _git(["fetch", "origin", "main"])
            _git(["reset", "--hard", "origin/main"])
            time.sleep(1 + attempt)
    raise RuntimeError("could not push to main")


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 3:
        print("usage: publish_main.py MESSAGE PATH...", file=sys.stderr)
        sys.exit(2)
    publish(sys.argv[2:], sys.argv[1])
