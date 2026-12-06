"""Exercise the actual production SQL against disposable PostgreSQL."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_VISIONSPORT_POSTGRES_TESTS") != "1", reason="Requires the isolated test database",
)
MIGRATIONS = Path(__file__).resolve().parents[2] / "supabase" / "migrations"
FINGERPRINT = "a" * 64


def connect(*, autocommit=True):
    # Fixed local-only test target. Do not accept a DSN or hosted database address.
    return psycopg.connect(
        host="127.0.0.1", port=5432, dbname="visionsport_test", user="postgres",
        password="local-test-only", autocommit=autocommit, connect_timeout=5,
    )


@pytest.fixture(scope="module", autouse=True)
def apply_migrations():
    # Stand in for the Supabase-managed Storage tables and predefined API roles.
    with connect() as db:
        db.execute("""
            create role anon nologin;
            create role authenticated nologin;
            create role service_role nologin bypassrls;
            create schema storage;
            create table storage.buckets (
                id text primary key, name text not null, public boolean not null,
                file_size_limit bigint, allowed_mime_types text[]
            );
            create table storage.objects (bucket_id text not null references storage.buckets);
            alter table storage.objects enable row level security;
            grant usage on schema storage to anon, authenticated;
            grant select, insert on storage.objects to anon, authenticated;
            create policy test_broad_policy on storage.objects for all to anon, authenticated
                using (true) with check (true);
        """)
        migrations = sorted(MIGRATIONS.glob("*.sql"))
        assert migrations
        for migration in migrations:
            db.execute(migration.read_text(encoding="utf-8"))


def key():
    return uuid4().hex * 2


def claim(db, publication_key):
    return db.execute("select public.vs_claim(%s, %s)", (publication_key, FINGERPRINT)).fetchone()[0]


def attempt(db, publication_key, claim_id):
    return db.execute("select public.vs_record_attempt(%s, %s)", (publication_key, claim_id)).fetchone()[0]


def outcome(db, publication_key, claim_id, state, post_id=None):
    return db.execute(
        "select public.vs_record_outcome(%s, %s, %s, %s, null, null)",
        (publication_key, claim_id, state, post_id),
    ).fetchone()[0]


def state(db, publication_key):
    return db.execute("select state from public.publication_registry where publication_key = %s",
                      (publication_key,)).fetchone()[0]


def test_migration_creates_private_buckets_and_exposes_health():
    with connect() as db:
        assert db.execute("select count(*) from storage.buckets where not public").fetchone()[0] == 3
        assert db.execute("select count(*) from pg_class where relrowsecurity and relname = any(%s)", ([
            "content_items", "media_assets", "editorial_approvals", "publication_registry",
            "publication_attempts", "publication_reconciliations", "agent_runs",
        ],)).fetchone()[0] == 7
        db.execute("set role service_role")
        assert db.execute("select public.vs_schema_status()").fetchone()[0] == {
            "version": "20261206000100", "tables_ready": True, "registry_ready": True,
        }


def test_concurrent_claim_and_attempt_produce_one_writer():
    publication_key = key()
    barrier = Barrier(8)

    def contender(_):
        with connect() as db:
            db.execute("set role service_role")
            barrier.wait(timeout=10)
            claim_id = claim(db, publication_key)
            if claim_id:
                assert attempt(db, publication_key, claim_id)
            return claim_id

    with ThreadPoolExecutor(max_workers=8) as pool:
        winners = [value for value in pool.map(contender, range(8)) if value]
    assert len(winners) == 1
    with connect() as db:
        assert claim(db, publication_key) is None
        assert db.execute("select count(*) from public.publication_attempts where publication_key = %s",
                          (publication_key,)).fetchone()[0] == 1


def test_invalid_claim_and_compare_and_set_conflicts():
    publication_key = key()
    with connect() as db:
        claim_id = claim(db, publication_key)
        with pytest.raises(psycopg.errors.InvalidTextRepresentation):
            attempt(db, publication_key, "invalid")
        with pytest.raises(psycopg.errors.RaiseException):
            attempt(db, publication_key, uuid4())
        assert state(db, publication_key) == "claimed"
        assert attempt(db, publication_key, claim_id)
        with pytest.raises(psycopg.errors.RaiseException):
            attempt(db, publication_key, claim_id)
        assert outcome(db, publication_key, claim_id, "published", "123_456")
        with pytest.raises(psycopg.errors.RaiseException):
            outcome(db, publication_key, claim_id, "unknown")
        assert claim(db, publication_key) is None


def test_recovery_after_worker_disconnect_and_reconciliation():
    publication_key = key()
    with connect() as worker:
        claim_id = claim(worker, publication_key)
        assert attempt(worker, publication_key, claim_id)

    with connect() as operator:
        assert state(operator, publication_key) == "attempted"
        assert claim(operator, publication_key) is None
        operator.execute("select public.vs_recover_abandoned(%s,%s,'attempted','operator-1','incident-1')",
                         (publication_key, claim_id))
        assert state(operator, publication_key) == "unknown"
        assert claim(operator, publication_key) is None
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            operator.execute("select public.vs_reconcile(%s,%s,' ',null)", (publication_key, claim_id))
        operator.execute("select public.vs_reconcile(%s,%s,'incident-2',null)", (publication_key, claim_id))
        assert state(operator, publication_key) == "cleared"
        assert claim(operator, publication_key) != claim_id
        audit = operator.execute(
            "select prior_state, next_state from public.publication_reconciliations "
            "where publication_key = %s order by created_at", (publication_key,),
        ).fetchall()
        assert audit == [("attempted", "unknown"), ("unknown", "cleared")]


def test_abandoned_claim_is_cleared_explicitly():
    publication_key = key()
    with connect() as db:
        claim_id = claim(db, publication_key)
        db.execute("select public.vs_recover_abandoned(%s,%s,'claimed','operator-1','worker-stopped')",
                   (publication_key, claim_id))
        assert state(db, publication_key) == "cleared"
        new_claim = claim(db, publication_key)
        assert new_claim != claim_id
        with pytest.raises(psycopg.errors.RaiseException):
            attempt(db, publication_key, claim_id)


@pytest.mark.parametrize("role", ["anon", "authenticated", "service_role"])
def test_role_restrictions_and_storage_rls(role):
    with connect() as db:
        db.execute("insert into storage.objects values ('brand-assets')")
        db.execute(f"set role {role}")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("update public.editorial_approvals set revoked = true")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("delete from public.publication_attempts")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("select public.vs_recover_abandoned(null,null,null,null,null)")
        if role != "service_role":
            assert db.execute("select count(*) from storage.objects").fetchone()[0] == 0
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                db.execute("insert into storage.objects values ('generated-comics')")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                claim(db, key())
        else:
            assert claim(db, key())


def test_approval_foreign_key_binds_exact_fingerprint():
    content_id = key()
    with connect() as db:
        db.execute("insert into public.content_items (content_id,edition,fingerprint) values (%s,'1',%s)",
                   (content_id, FINGERPRINT))
        insert = """insert into public.editorial_approvals
            (reference,content_id,edition,fingerprint,approved_by,expires_at)
            values (%s,%s,'1',%s,'editor',now()+interval '1 hour')"""
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            db.execute(insert, (key(), content_id, "b" * 64))
        db.execute(insert, (key(), content_id, FINGERPRINT))


def test_transaction_rollback_keeps_row_and_audit_in_sync():
    publication_key = key()
    with connect() as db:
        claim_id = claim(db, publication_key)
        with pytest.raises(RuntimeError):
            with db.transaction():
                assert attempt(db, publication_key, claim_id)
                raise RuntimeError("abort worker transaction")
        assert state(db, publication_key) == "claimed"
        assert db.execute("select count(*) from public.publication_attempts where publication_key = %s",
                          (publication_key,)).fetchone()[0] == 0
        assert attempt(db, publication_key, claim_id)
        with pytest.raises(psycopg.errors.CheckViolation):
            outcome(db, publication_key, claim_id, "published")
        assert state(db, publication_key) == "attempted"
