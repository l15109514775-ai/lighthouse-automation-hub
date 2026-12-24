"""Offline multi-session regression. Run with python3 -I -B tests/database/postgres_concurrency.py.

Linux, non-root, distribution PostgreSQL binaries. Never use a caller's server,
environment, connection string, psql startup file or existing cluster.
"""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from uuid import UUID, uuid4


HERE = Path(__file__).resolve().parent
DATABASE = HERE.parents[1] / "database"
THROUGH = 82


def require(ok, why):
    if not ok:
        raise AssertionError(why)


def bootstrap():
    # Reuse the two literal SQL blocks from the PGlite adapter. Fail on drift
    # instead of silently running a different auth/storage or owner fixture.
    source = (HERE / "bootstrap.mjs").read_text(encoding="utf8")
    sql = re.findall(r"await db\.exec\(`([^`]+)`\);", source)
    require(len(sql) == 2 and all("${" not in s and "\\" not in s for s in sql),
            "inspect changed bootstrap.mjs SQL literals")
    yield "platform adapter", sql[0]
    sys.path.insert(0, str(HERE.parents[1] / "tools"))
    from workbench_modules import migration_names
    for name in migration_names(DATABASE, THROUGH):
        yield name, (DATABASE / "migrations" / name).read_text(encoding="utf-8-sig")
    yield "owner", sql[1]
    yield "synthetic data", (HERE / "postgres_fixture.sql").read_text(encoding="utf8")


@contextmanager
def cluster():
    require(sys.platform == "linux" and os.geteuid() != 0, "run as a non-root Linux user")
    installs = [p for p in Path("/usr/lib/postgresql").glob("*/bin")
                if p.parent.name.isdigit() and int(p.parent.name) >= 15
                and all((p / x).is_file() for x in ("initdb", "pg_ctl", "postgres", "psql"))]
    require(installs, "PostgreSQL 15+ server and client binaries required")
    pg = max(installs, key=lambda p: int(p.parent.name))
    with tempfile.TemporaryDirectory(prefix="oa-pg-", dir="/tmp") as tmp:
        data = Path(tmp) / "data"
        env = {"HOME": tmp, "PATH": "/usr/bin:/bin", "LC_ALL": "C",
               "PGCONNECT_TIMEOUT": "4", "PGPASSFILE": tmp + "/unused"}

        def run(program, *args):
            subprocess.run([pg / program, "-D", data, *args], cwd=tmp, env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=True)

        run("initdb", "--locale=C", "-E", "UTF8", "--auth-local=peer", "--auth-host=reject")
        with (data / "postgresql.conf").open("a", encoding="ascii") as config:
            config.write(f"""
listen_addresses = ''
unix_socket_directories = '{tmp}'
unix_socket_permissions = 0700
statement_timeout = '20s'
idle_in_transaction_session_timeout = '30s'
client_min_messages = error
""")
        try:
            run("pg_ctl", "-w", "-t", "20", "-l", tmp + "/server.log", "start")
            command = [pg / "psql", "-X", "-wqAt", "-v", "ON_ERROR_STOP=1", "-v",
                       "VERBOSITY=sqlstate", "-h", tmp, "-p", "5432", "-d", "postgres"]
            yield command, env, tmp
        finally:
            if (data / "postmaster.pid").exists():
                run("pg_ctl", "-w", "-t", "20", "-m", "immediate", "stop")


class Session:
    """One persistent psql backend. Never echo SQL or result rows in logs."""

    def __init__(self, server, stack):
        command, env, tmp = server
        self.client = stack.enter_context(subprocess.Popen(
            command, env=env, cwd=tmp, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf8"))
        stack.callback(self.client.kill)
        self.pid = int(self.sql("select pg_backend_pid();"))
        require(self.sql(f"""select current_setting('data_directory')='{tmp}/data'
            and current_setting('listen_addresses')='' and inet_server_addr() is null;""") == "t",
                "expected private socket-only test server")

    def send(self, sql):
        self.client.stdin.write(sql + "\nselect '__done__';\n")
        self.client.stdin.flush()

    def result(self):
        lines = []
        for line in self.client.stdout:
            if line == "__done__\n":
                return "".join(lines).strip()
            lines.append(line)
        code = re.search(r"(?:ERROR|FATAL):\s+([0-9A-Z]{5})\b", "".join(lines))
        raise RuntimeError("psql failed" + (" SQLSTATE " + code[1] if code else ""))

    def sql(self, sql):
        self.send(sql)
        return self.result()


class Races:
    def __init__(self, observer, first, second):
        self.db, self.a, self.b = observer, first, second
        require(len({s.pid for s in (observer, first, second)}) == 3, "expected three backends")
        for session in (first, second):
            session.sql("""do $$ begin
                perform set_config('fixture.worker',worker_key,false),
                        set_config('fixture.oa',oa_key,false) from fixture_queue;
            end $$;""")

    def race(self, name, first, second, *, pending=None):
        print("TEST", name, flush=True)
        left = self.a.sql("begin;\n" + first)
        if pending:
            pending(self.b)
        self.b.send(second)
        # A keeps the actual RPC locks. Commit only after C observes B waiting
        # specifically for A. A sequential test or an early exit must fail.
        deadline = time.monotonic() + 8
        while self.db.sql(f"select {self.a.pid}=any(pg_blocking_pids({self.b.pid}));") != "t":
            require(time.monotonic() < deadline, f"{name} did not block on first transaction")
            time.sleep(0.02)
        self.a.sql("commit;")
        return left, self.b.result()


def member(expression, who="fixture-a"):
    return f"""set request.jwt.claim.sub='{who}'; set role authenticated;
        select {expression}; reset role; reset request.jwt.claim.sub;"""


def worker(expression):
    return f"set role anon; select {expression}; reset role;"


def queue(r):
    poll = worker("st_subtitle_auto_decide(current_setting('fixture.worker'),1)")
    left, right = map(json.loads, r.race("one admission for two polls", poll, poll))
    request = r.db.sql("select request_id from fixture_queue;")
    require(len(left["approved"]) == 1 and right["approved"] == [], "duplicate or missing admission")
    job = UUID(left["approved"][0]["job_id"])
    require(left["approved"][0]["request_id"] == request and
            left["queued"] == right["queued"] == [str(job)], "inconsistent queue identity")
    claim = worker(f"""st_cloud_worker_call(current_setting('fixture.worker'),'claim','{job}',
                 jsonb_build_object('workflow_version','per-job-v1'))->>'state'""")
    require(r.race("one lease for two claims", claim, claim) == ("running", "no_job"),
            "expected a single successful cloud claim")
    require(r.db.sql(f"""select count(*)=1 and (select count(*) from st_cloud_jobs)=1
        and (select count(*) from st_subtitle_auto_runs)=1
        and (select count(*) from st_subtitle_notifications where event='started')=1
        from st_cloud_jobs j join st_cloud_workers w on w.id=j.worker_id
        join st_subtitle_requests s on s.job_id=j.id join fixture_queue q on q.request_id=s.id
        where j.state='running' and j.lease_id is not null and w.claimed_jobs=1
          and s.state='approved' and j.id='{job}';""") == "t", "lease or accounting mismatch")
    print("PASS concurrent admission and lease")


def delivery(r):
    task = UUID(r.db.sql("select id from st_tasks where title='Fixture translation';"))
    request = uuid4()
    submit = member(f"st_submit_once('{request}','{task}','Synthetic translation')")
    first, retry = r.race("concurrent submit_once retry", submit, submit)
    require(UUID(first) == UUID(retry), "different delivery IDs for one request")
    require(r.db.sql(f"""select (select count(*) from st_deliveries where task_id='{task}')=1
        and (select count(*) from st_submit_receipts where request_id='{request}' and delivery_id='{first}')=1
        and (select count(*) from st_audit_events where entity_table='st_deliveries' and entity_id='{first}')=1
        and exists(select from st_deliveries where id='{first}' and version_no=1 and parent_id is null);""")
        == "t", "delivery, version, audit or receipt mismatch")
    print("PASS single delivery, receipt and audit record")


def publication(r, lane):
    review = lane == "review"
    kind = "publish" if review else "dynamic"
    function = "st_submission_worker" if review else "st_dynamic_worker"
    attempt = uuid4()
    job = UUID(r.db.sql("select id from " + ("st_draft_reviews" if review else "st_dynamic_posts") + ";"))
    revision = r.db.sql("select revision from st_draft_reviews;") if review else None
    author = UUID(r.db.sql("select id from st_members where auth_subject='fixture-a';"))

    def permission(enabled):
        return member(f"st_publication_permission_set('{author}','{kind}',{enabled})", "fixture-owner")

    def rpc(action, data="null", token=attempt):
        target = "null" if action in ("claim", "lookup_attempt") else f"'{job}'"
        return worker(f"{function}(current_setting('fixture.oa'),'{action}','{token}',{target},{data})")

    # Reverse order. A revocation locks the queue row before B tries to claim.
    # B must finish while A still holds the lock, and durably record an empty
    # attempt. Rolling A back makes the original job eligible for a fresh UUID.
    print("TEST", lane, "revocation before claim (SKIP LOCKED)", flush=True)
    skipped = uuid4()
    r.a.sql("begin; " + permission(False))
    empty = r.b.sql(rpc("claim", token=skipped))
    require(empty == ("" if review else "{}"), f"{lane} worker consumed locked job")
    r.a.sql("rollback;")
    require(json.loads(r.b.sql(rpc("lookup_attempt", token=skipped))) == {
        "state": "empty", "lane": lane, "attempt": str(skipped)
    }, f"{lane} missing committed empty attempt")

    check = rpc("check_publish", f"'{revision}'" if review else "null")

    def pending(other):
        require(json.loads(other.sql(rpc("lookup_attempt"))) == {"state": "busy"},
                f"{lane} in-flight attempt must be busy")
        require(json.loads(r.a.sql(check)) == {"allowed": True}, f"{lane} claim was not authorized")

    left, _ = r.race(lane + " claim versus revocation", rpc("claim"), permission(False), pending=pending)
    require(json.loads(left)["id"] == str(job), "claimed wrong job")
    r.b.sql(permission(True))
    require(json.loads(r.b.sql(check)) == {"allowed": False}, f"{lane} grant revived a revoked attempt")
    require(r.db.sql(f"""select count(*)=1 from st_oa_revoked_attempts
        where attempt='{attempt}' and lane='{lane}' and job_id='{job}';""") == "t", "missing revocation")
    if review:
        data = json.dumps(dict(version=2, revision=revision, sha256="a"*64, draft_id="847", bvid="BV0123456789"))
        receipt = rpc("submitted_v2", f"'{data}'")
        expected = {"state": "submitted", "bvid": "BV0123456789"}
        proof = f"""select count(*)=1 from st_oa_submission_receipts e join st_draft_reviews v using(id,attempt)
            where id='{job}' and attempt='{attempt}' and v.state='submitted'
            and e.draft_id='847' and e.bvid='BV0123456789';"""
    else:
        receipt = rpc("published", "'https://t.bilibili.com/12345'")
        expected = {}
        proof = f"""select count(*)=1 from st_dynamic_posts where id='{job}' and attempt='{attempt}'
            and state='published' and url='https://t.bilibili.com/12345';"""
    results = r.race(lane + " simultaneous receipt retry", receipt, receipt)
    require(all(json.loads(row) == expected for row in results) and r.db.sql(proof) == "t",
            f"{lane} reconciliation failed")
    print("PASS", lane, "both revocation orders and identical receipts")


def main():
    with cluster() as server, ExitStack() as stack:
        observer = Session(server, stack)
        for name, sql in bootstrap():
            try:
                observer.sql(sql)
            except RuntimeError as exc:
                raise RuntimeError(f"{name} failed ({exc})") from None
        print(f"PASS fresh cluster through {THROUGH:03}", flush=True)
        races = Races(observer, Session(server, stack), Session(server, stack))
        queue(races)
        delivery(races)
        publication(races, "review")
        publication(races, "dynamic")


if __name__ == "__main__":
    def abort(*_):
        raise TimeoutError("test interrupted or exceeded 120 seconds")

    if sys.platform == "linux":
        signal.signal(signal.SIGALRM, abort)
        signal.signal(signal.SIGTERM, abort)
        signal.alarm(120)
    main()
