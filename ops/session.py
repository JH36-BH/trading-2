#!/usr/bin/env python3
"""One GitHub Actions session of the paper engine.

Acquires the state-branch lease, trades until max_seconds, pushes the sqlite
ledger after every loop, refreshes docs/dashboard.json at least every 15
minutes, commits any EOD report, then releases the lease and dispatches the
next session. A second session cannot start while the lease is held, and the
workflow concurrency group allows only one engine job at a time.
"""
import os, sys, json, time, signal, sqlite3, threading, subprocess, datetime as dt

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

from ops.state_store import StateStore, LostLease
from ops.publish_main import publish, disable_schedules

BOOTSTRAP_MINUTES = 12
LONG_MINUTES = 300


class CompetitionOver(Exception):
    pass


def _run_id():
    return os.environ.get("GITHUB_RUN_ID") or f"local-{os.getpid()}"


def _auto_minutes(first):
    raw = (os.environ.get("DESK_MAX_MINUTES") or "").strip()
    if raw and raw != "auto":
        return float(raw), False
    if first:
        return float(BOOTSTRAP_MINUTES), True
    return float(LONG_MINUTES), False


def _handoff_enabled():
    return (os.environ.get("DESK_HANDOFF") or "true").strip().lower() not in ("0", "false", "no")


def _dispatch_next():
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY", "JH36-BH/trading-2")
    if not token:
        print("DISPATCH_SKIP no token; cron backstop will start the next session", flush=True)
        return False
    import urllib.request, urllib.error
    url = f"https://api.github.com/repos/{repo}/actions/workflows/paper-engine.yml/dispatches"
    body = json.dumps({"ref": "main", "inputs": {"max_minutes": str(LONG_MINUTES), "handoff": "true"}}).encode()
    for i in range(4):
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "paper-trading-desk",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                print(f"DISPATCHED next session status={resp.status}", flush=True)
                return True
        except urllib.error.HTTPError as e:
            detail = e.read()[:300]
            print(f"dispatch http {e.code} try {i + 1}: {detail!r}", flush=True)
        except Exception as e:
            print(f"dispatch error try {i + 1}: {e}", flush=True)
        time.sleep(2 + i)
    print("DISPATCH_FAILED; the 5-minute schedule will start the next session", flush=True)
    return False


def _report_paths():
    d = os.path.join(ROOT, "reports")
    if not os.path.isdir(d):
        return []
    return [f"reports/{n}" for n in sorted(os.listdir(d)) if n.endswith((".md", ".json"))]


def _publish_reports(lock):
    paths = _report_paths()
    if paths:
        publish(paths, "report: paper desk", lock=lock)


def _publish_dashboard(con, lock):
    from dashboard import write
    write(con)
    publish(["docs/dashboard.json"], "dashboard: paper desk", lock=lock)


def _test_eod_report():
    """Generate a real report from the ledger so the commit path is proven before the first close."""
    p = subprocess.run([sys.executable, "report.py", "--date", "2026-12-10"], cwd=ROOT, text=True,
                       capture_output=True, timeout=180)
    print(p.stdout, flush=True)
    if p.returncode != 0:
        print(p.stderr, flush=True)
        raise RuntimeError("test EOD report failed")


def _resume_line(db_path):
    con = sqlite3.connect(db_path)
    trades = con.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
    c07 = con.execute(
        "SELECT symbol||':'||qty FROM positions WHERE agent='C07_Crypto_XS_Momentum' ORDER BY symbol"
    ).fetchall()
    c07n = con.execute("SELECT COUNT(*) FROM trades WHERE agent='C07_Crypto_XS_Momentum'").fetchone()[0]
    agents = con.execute("SELECT COUNT(*) FROM agents").fetchone()[0]
    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    con.close()
    print(f"RESUME agents={agents} trades={trades} c07_trades={c07n} c07_positions={c07} integrity={integrity}", flush=True)
    if integrity != "ok":
        raise RuntimeError(f"ledger integrity check failed: {integrity}")
    if c07n < 3:
        raise RuntimeError(f"C07 ledger missing (trades={c07n}); refusing to trade")
    return trades


def main():
    if os.path.exists(os.path.join(ROOT, "COMPETITION_CLOSED")):
        print("competition closed; not starting", flush=True)
        return 0
    os.environ["DESK_LOG_STDOUT"] = "1"
    os.environ["DESK_LOCK"] = "/tmp/paper-engine.lock"
    os.environ["DESK_EXIT_AFTER_END"] = "1"
    os.environ.setdefault("DESK_RUN_URL", "")

    run_id = _run_id()
    store = StateStore(ROOT)
    store.open()
    db_path = os.path.join(ROOT, "state", "desk.sqlite")
    if not store.acquire(run_id, db_path):
        print("ENGINE_ALREADY_RUNNING exiting", flush=True)
        return 0
    _resume_line(db_path)

    from desk import db
    from desk.config import END, now_et
    from desk.engine import run as engine_run

    con0 = db.connect()
    first = not db.kv_get(con0, "gha_bootstrap_done")
    con0.close()
    max_minutes, test_report = _auto_minutes(first)
    print(f"SESSION run={run_id} minutes={max_minutes} first={first} test_report={test_report} "
          f"handoff={_handoff_enabled()} now={now_et().isoformat(timespec='seconds')}", flush=True)

    stop = threading.Event()

    def _renew():
        while not stop.wait(45):
            try:
                store.renew(run_id)
            except LostLease as e:
                print(f"LOST_LEASE {e}", flush=True)
                store.lost = True
            except Exception as e:
                print(f"lease renew error: {e}", flush=True)

    renewer = threading.Thread(target=_renew, name="lease-renew", daemon=True)
    renewer.start()
    holder = {"con": None}
    last_dash = {"t": 0.0}

    def after_loop(con, ctx, agents):
        holder["con"] = con
        if store.lost:
            raise LostLease("lease lost during session")
        hb = db.kv_get(con, "heartbeat") or {}
        hb["run_id"] = run_id
        hb["run_url"] = os.environ.get("DESK_RUN_URL", "")
        db.kv_set(con, "heartbeat", hb)
        n = store.push_sqlite(con, run_id, released=False)
        print(f"STATE_PUSHED trades={n}", flush=True)
        try:
            _publish_reports(store.lock)
        except Exception as e:
            print(f"report publish failed: {e}", flush=True)
        now = time.time()
        if last_dash["t"] == 0.0 or now - last_dash["t"] >= 15 * 60:
            try:
                _publish_dashboard(con, store.lock)
                last_dash["t"] = now
                print("DASHBOARD_PUBLISHED", flush=True)
            except Exception as e:
                print(f"dashboard publish failed: {e}", flush=True)
        if db.kv_get(con, "report_done") == END.date().isoformat():
            raise CompetitionOver()

    def finish(con, *, competition_over):
        stop.set()
        renewer.join(timeout=90)
        if first:
            db.kv_set(con, "gha_bootstrap_done", True)
        report_error = None
        if test_report:
            try:
                _test_eod_report()
                _publish_reports(store.lock)
            except Exception as e:
                report_error = e
                print(f"test report failed: {e}", flush=True)
        try:
            _publish_dashboard(con, store.lock)
        except Exception as e:
            print(f"final dashboard failed: {e}", flush=True)
        if competition_over:
            try:
                paths = disable_schedules()
                if paths:
                    publish(paths, "competition closed: disable schedules", lock=store.lock)
                _publish_reports(store.lock)
            except Exception as e:
                print(f"shutdown publish failed: {e}", flush=True)
            store.push_sqlite(con, run_id, released=True)
            print("COMPETITION_STOPPED", flush=True)
            return
        store.push_sqlite(con, run_id, released=True)
        print("LEASE_RELEASED", flush=True)
        if _handoff_enabled():
            _dispatch_next()
        if report_error:
            raise report_error

    try:
        result = engine_run(max_seconds=max_minutes * 60, after_loop=after_loop)
        if not result:
            print("engine did not start", flush=True)
            return 1
        _agents, _ctx, con = result
        holder["con"] = con
        finish(con, competition_over=False)
        return 0
    except CompetitionOver:
        print("final report is in; shutting the desk down", flush=True)
        finish(holder["con"], competition_over=True)
        return 0
    except LostLease as e:
        print(f"exiting without push; another runner owns the ledger ({e})", flush=True)
        stop.set()
        return 1
    except KeyboardInterrupt:
        print("signal received; flushing ledger", flush=True)
        stop.set()
        renewer.join(timeout=30)
        con = holder["con"]
        if con is not None and not store.lost:
            try:
                store.push_sqlite(con, run_id, released=True)
                print("LEASE_RELEASED", flush=True)
            except Exception as e:
                print(f"flush on signal failed: {e}", flush=True)
        if _handoff_enabled() and not os.path.exists(os.path.join(ROOT, "COMPETITION_CLOSED")):
            _dispatch_next()
        return 0


def _on_term(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _on_term)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("interrupted", flush=True)
        sys.exit(0)
