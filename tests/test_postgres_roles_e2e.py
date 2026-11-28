"""PostgreSQL's users against a real PostgreSQL (dbs/engines.py, PG_ROLES_SCRIPT): the app's user owns its database
but is no superuser, a database from before is switched over without losing anything, and a restore belongs to the
app's user. Runs real containers (cbtest-pg-*), so only when asked:

    CLOUDBASE_E2E=1 python3 tests/test_postgres_roles_e2e.py      # or through pytest

Needs Docker and the image postgres:16 (CLOUDBASE_E2E_PG_IMAGE); it is pulled when missing.
"""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

try:
    import pytest
except ImportError:
    pytest = None

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

IMAGE = os.environ.get("CLOUDBASE_E2E_PG_IMAGE", "postgres:16")
CREDS = {"user": "shop", "password": "app-pass-123", "root_password": "admin-pass-456", "db_name": "shop"}


def can_run() -> bool:
    return os.environ.get("CLOUDBASE_E2E") == "1" and shutil.which("docker") is not None


def docker(*args, check=True, input=None) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, input=input, timeout=300)


def data_dir() -> str:
    from dbs import engines
    return engines.get_engine("postgres").data_dir(IMAGE.rpartition(":")[2])


def start(name: str, volume: str, env: dict, command: list | None = None) -> None:
    docker("rm", "-f", name, check=False)
    args = ["run", "-d", "--name", name, "-v", f"{volume}:{data_dir()}"]
    for k, v in env.items():
        args += ["-e", f"{k}={v}"]
    docker(*args, IMAGE, *(command or []))


def wait(name: str, ready: str, seconds: int = 180) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if docker("exec", name, "sh", "-c", ready, check=False).returncode == 0:
            return
        time.sleep(2)
    raise AssertionError(f"{name} did not get ready: {docker('logs', '--tail', '30', name, check=False).stderr}")


def sql(name: str, user: str, query: str, db: str = "shop") -> subprocess.CompletedProcess:
    """As `user` over TCP with its password, like an app connects."""
    password = CREDS["password"] if user == CREDS["user"] else CREDS["root_password"]
    return docker("exec", "-e", f"PGPASSWORD={password}", name, "psql", "-h", "127.0.0.1", "-U", user, "-d", db,
                  "-tAc", query, check=False)


# What an app that was the superuser may have made: one of everything that has an owner.
OLD_OBJECTS = """
create schema sales;
create table sales.orders (id serial primary key, n int generated always as identity, note text);
create table "Mixed Case" (a int, b int);
create table parts (d date) partition by range (d);
create table parts_1 partition of parts for values from ('2020-01-01') to ('2030-01-01');
create sequence loose_seq;
create view order_view as select * from sales.orders;
create materialized view order_totals as select count(*) from sales.orders;
create type mood as enum ('ok', 'sad');
create type pair as (a int, b int);
create domain positive as int check (value > 0);
create type span as range (subtype = int4);
create function twice(i int) returns int language sql as 'select i * 2';
create procedure nothing() language sql as 'select 1';
create aggregate total(int) (sfunc = int4pl, stype = int, initcond = '0');
create operator === (leftarg = int, rightarg = int, function = int4eq);
create collation mine from "C";
create statistics mixed_stats on a, b from "Mixed Case";
create text search configuration words (copy = simple);
create publication some_tables for table "Mixed Case";
create extension pgcrypto;
create extension pg_stat_statements;
select lo_create(0);
alter role shop set work_mem = '8MB';
insert into sales.orders (note) values ('first');
"""

# The same objects, as migrations of the (now ordinary) app user would change them.
CHANGES = [
    "alter table sales.orders add column extra int", "insert into sales.orders (note) values ('second')",
    'alter table "Mixed Case" add column c int', "create table parts_2 partition of parts for values from ('2030-01-01') to ('2040-01-01')",
    "select nextval('loose_seq')", "create or replace view order_view as select * from sales.orders",
    "refresh materialized view order_totals", "alter type mood add value 'happy'", "alter type pair add attribute c int",
    "alter domain positive set default 1", "select span(1, 2)",
    "create or replace function twice(i int) returns int language sql as 'select i + i'", "drop procedure nothing()",
    "drop aggregate total(int)", "drop operator === (int, int)", "drop collation mine", "drop statistics mixed_stats",
    "drop text search configuration words", "drop publication some_tables", "drop extension pgcrypto",
    "create extension pgcrypto", "create table sales.more (id int)",
]


def check_switch(expect, admin_made_before: bool) -> None:
    """A database whose app user is the one initdb made. With admin_made_before it is as the first version of the
    roles script left it: the admin exists, and the app user could not be demoted."""
    from dbs import engines
    app, name = CREDS["user"], "cbtest-pg-old"
    docker("rm", "-f", name, check=False)
    docker("volume", "rm", name, check=False)
    start(name, name, {"POSTGRES_USER": app, "POSTGRES_PASSWORD": CREDS["password"], "POSTGRES_DB": "shop"})
    wait(name, f'pg_isready -q -h 127.0.0.1 -U {app} -d shop')      # over TCP: not the server that initialises
    made = docker("exec", "-i", name, "psql", "-q", "-v", "ON_ERROR_STOP=1", "-U", app, "-d", "shop", check=False, input=OLD_OBJECTS)
    expect(f"the old database is filled {made.stderr}", made.returncode == 0)
    sql(name, app, "create database shop_test")
    sql(name, app, "create table in_test (a int)", db="shop_test")
    if admin_made_before:
        sql(name, app, f"create role {engines.PG_ADMIN} superuser login password '{CREDS['root_password']}'")
    docker("rm", "-f", name)
    new_setup(name, name)

    value = lambda query, user=app, db="shop": sql(name, user, query, db).stdout.strip()
    expect("after the switch the app's user is no superuser", value("select rolsuper from pg_roles where rolname = current_user") == "f")
    expect("... its data is still there", value("select note from sales.orders") == "first")
    for change in CHANGES:
        result = sql(name, app, change)
        expect(f"... and still its own: {change} {result.stderr.strip()}", result.returncode == 0)
    expect("... in its other databases too", sql(name, app, "alter table in_test add column b int", db="shop_test").returncode == 0)
    expect("... which it owns", value("select pg_get_userbyid(datdba) from pg_database where datname = 'shop_test'") == app)
    expect("its role settings came along", value("show work_mem") == "8MB")
    expect("it cannot run programs", sql(name, app, "copy sales.more from program 'id'").returncode != 0)
    expect("it cannot read server files", sql(name, app, "select pg_read_file('/etc/passwd')").returncode != 0)
    expect("it does not own the server's own functions",
           value("select pg_get_userbyid(proowner) from pg_proc where proname = 'pg_read_file' limit 1") == engines.PG_BOOTSTRAP)
    expect("it cannot become the old superuser", sql(name, app, f"set role {engines.PG_BOOTSTRAP}").returncode != 0)
    expect("the old superuser has no password",
           value(f"select rolpassword is null from pg_authid where rolname = '{engines.PG_BOOTSTRAP}'", engines.PG_ADMIN) == "t")

    # pg_stat_statements is not trusted: the app user cannot drop it, and so a restore cannot lose it
    expect("it cannot drop an extension only a superuser can make", sql(name, app, "drop extension pg_stat_statements").returncode != 0)
    sql(name, engines.PG_ADMIN, "drop extension pg_stat_statements")      # a restore over it would report it
    dumped = docker("exec", name, "sh", "-c", engine_dump() + " > /tmp/b.dump", check=False)
    restored = docker("exec", name, "sh", "-c", engines.get_engine("postgres").restore(
        {"path": "/tmp/b.dump", "pg_custom": True, "gzip": False}), check=False)
    expect(f"a backup of it is made and restores {restored.stderr.strip()[-600:]}",
           dumped.returncode == 0 and restored.returncode == 0)

    docker("restart", name)
    wait(name, engines.get_engine("postgres").healthcheck)
    expect("a next start is healthy again", value("select count(*) from sales.orders") == "2")
    expect("no password reached the server's log", not any(
        p in docker("logs", name).stderr for p in (CREDS["password"], CREDS["root_password"]) if not admin_made_before))


def check_giving_up(expect) -> None:
    from dbs import engines
    engine, name = engines.get_engine("postgres"), "cbtest-pg-fail"
    env = {**engine.container_env(CREDS), "CB_ROLES_SQL": "SET log_min_error_statement = panic;\nnot sql;"}
    command = engine.command(CREDS, None)
    command[2] = command[2].replace("-lt 1800", "-lt 20")
    start(name, name, env, command)
    wait(name, 'pg_isready -q -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"')
    time.sleep(30)
    logs = docker("logs", name).stderr
    expect("a script that gives up leaves the server running", "reinitializing" not in logs)
    expect("... and unhealthy", docker("exec", name, "sh", "-c", engine.healthcheck, check=False).returncode != 0)


def new_setup(name: str, volume: str) -> None:
    from dbs import engines
    engine = engines.get_engine("postgres")
    start(name, volume, engine.container_env(CREDS), engine.command(CREDS, None))
    wait(name, engine.healthcheck)


def check_everything() -> list[str]:
    from dbs import engines
    problems = []

    def expect(what, ok):
        print(("  PASS " if ok else "  FAIL ") + what)
        if not ok:
            problems.append(what)

    if docker("image", "inspect", IMAGE, check=False).returncode != 0:
        docker("pull", IMAGE)
    try:
        # ── a new database ──────────────────────────────────────────────────
        new_setup("cbtest-pg-new", "cbtest-pg-new")
        app = CREDS["user"]
        expect("the app's user is no superuser", sql("cbtest-pg-new", app, "select rolsuper from pg_roles where rolname = current_user").stdout.strip() == "f")
        expect("the app's user owns its database", sql("cbtest-pg-new", app, "select pg_get_userbyid(datdba) from pg_database where datname = 'shop'").stdout.strip() == app)
        expect("it can make tables (migrations)", sql("cbtest-pg-new", app, "create table orders (id serial primary key); insert into orders default values; select count(*) from orders").stdout.strip().endswith("1"))
        expect("it can turn on a trusted extension", sql("cbtest-pg-new", app, "create extension if not exists pgcrypto").returncode == 0)
        expect("it can make a test database", sql("cbtest-pg-new", app, "create database shop_test").returncode == 0)
        expect("it cannot run programs (COPY ... PROGRAM)", sql("cbtest-pg-new", app, "copy orders from program 'id'").returncode != 0)
        expect("it cannot read server files", sql("cbtest-pg-new", app, "select pg_read_file('/etc/passwd')").returncode != 0)
        expect("it cannot make roles", sql("cbtest-pg-new", app, "create role sneaky superuser").returncode != 0)
        expect("Cloudbase's admin is a superuser", sql("cbtest-pg-new", engines.PG_ADMIN, "select rolsuper from pg_roles where rolname = current_user").stdout.strip() == "t")

        # ── a database from before: the app's user was the superuser ──────
        check_switch(expect, admin_made_before=False)
        check_switch(expect, admin_made_before=True)
        check_giving_up(expect)

        # ── a restore belongs to the app's user ───────────────────────────
        dump = docker("exec", "cbtest-pg-new", "sh", "-c", engine_dump() + " > /tmp/b.dump").returncode
        restore = docker("exec", "cbtest-pg-new", "sh", "-c",
                         engines.get_engine("postgres").restore({"path": "/tmp/b.dump", "pg_custom": True, "gzip": False}))
        expect("a backup restores", dump == 0 and restore.returncode == 0)
        expect("... and what it made belongs to the app's user",
               sql("cbtest-pg-new", app, "select tableowner from pg_tables where tablename = 'orders'").stdout.strip() == app)
        expect("... so its migrations can still change it", sql("cbtest-pg-new", app, "alter table orders add column note text").returncode == 0)
    finally:
        for name in ("cbtest-pg-new", "cbtest-pg-old", "cbtest-pg-fail"):
            docker("rm", "-f", name, check=False)
            docker("volume", "rm", name, check=False)
    return problems


def engine_dump() -> str:
    from dbs import engines
    return engines.get_engine("postgres").backup["dump"]


def _needs(function):
    return pytest.mark.skipif(not can_run(), reason="set CLOUDBASE_E2E=1 with Docker to run this")(function) if pytest else function


@_needs
def test_postgres_users_against_a_real_postgres():
    problems = check_everything()
    assert not problems, "\n" + "\n".join(problems)


if __name__ == "__main__":
    if not can_run():
        sys.exit("Needs CLOUDBASE_E2E=1 and Docker:  CLOUDBASE_E2E=1 python3 tests/test_postgres_roles_e2e.py")
    found = check_everything()
    print("all PostgreSQL checks passed" if not found else "\n".join(found))
    sys.exit(1 if found else 0)
