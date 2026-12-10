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
            "version": "20261210000100", "tables_ready": True, "registry_ready": True, "lifecycle_ready": True, "marketing_ready": True, "hub_ready": True,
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


def managed_draft(db, *, schedule="2020-01-01T00:00:00+00:00"):
    content_id, publication_key, approval_ref = key(), key(), key()
    assert db.execute(
        """select public.vs_save_publication_draft(
            %s,'1',%s,%s,'Launch','Message',%s,'facebook','1482824814918153',null,null,null,null
        )""",
        (content_id, publication_key, FINGERPRINT, schedule),
    ).fetchone()[0]
    db.execute(
        """insert into public.editorial_approvals
            (reference,content_id,edition,fingerprint,approved_by,expires_at)
            values (%s,%s,'1',%s,'editor',now()+interval '1 hour')""",
        (approval_ref, content_id, FINGERPRINT),
    )
    return content_id, publication_key, approval_ref


def authorize(db, draft):
    content_id, publication_key, approval_ref = draft
    return db.execute(
        "select public.vs_authorize_dispatch(%s,'1',%s,%s,%s)",
        (content_id, publication_key, FINGERPRINT, approval_ref),
    ).fetchone()[0]


def test_managed_edition_is_immutable_and_requires_dispatch():
    with connect() as db:
        content_id, publication_key, approval_ref = managed_draft(db)
        db.execute("set role service_role")
        sql = """select public.vs_save_publication_draft(
            %s,'1',%s,%s,'Launch',%s,'2020-01-01T00:00:00+00:00','facebook','1482824814918153',null,null,null,null
        )"""
        values = (content_id, publication_key, FINGERPRINT)
        assert db.execute(sql, (*values, "Message")).fetchone()[0]
        with pytest.raises(psycopg.errors.RaiseException):
            db.execute(sql, (*values, "Edited"))
        with pytest.raises(psycopg.errors.RaiseException):
            claim(db, publication_key)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("select public.vs_claim_internal(%s,%s)", (publication_key, FINGERPRINT))
        with pytest.raises(psycopg.errors.RaiseException):
            authorize(db, (content_id, publication_key, "missing"))
        claim_id = authorize(db, (content_id, publication_key, approval_ref))
        assert authorize(db, (content_id, publication_key, approval_ref)) is None
        assert state(db, publication_key) == "attempted"
        assert db.execute(
            "select content_id, edition, platform, approval_reference from public.publication_dispatches where claim_id = %s",
            (claim_id,),
        ).fetchone() == (content_id, "1", "facebook", approval_ref)
        assert outcome(db, publication_key, claim_id, "published", "123_456")


def test_revocation_committed_before_authorization_blocks_concurrent_dispatch():
    from queue import Queue
    from time import monotonic, sleep

    worker_pid = Queue()
    with connect() as operator:
        draft = managed_draft(operator)

        def worker():
            with connect() as db:
                db.execute("set role service_role")
                worker_pid.put(db.info.backend_pid)
                return authorize(db, draft)

        def wait_until_locked(pid):
            deadline = monotonic() + 8
            while monotonic() < deadline:
                with connect() as observer:
                    row = observer.execute("select wait_event_type from pg_stat_activity where pid = %s", (pid,)).fetchone()
                if row == ("Lock",):
                    return
                sleep(0.02)
            pytest.fail("Dispatch did not wait for the approval row lock.")

        with ThreadPoolExecutor(max_workers=1) as pool:
            with operator.transaction():
                operator.execute("update public.editorial_approvals set revoked = true where reference = %s", (draft[2],))
                pending = pool.submit(worker)
                wait_until_locked(worker_pid.get(timeout=5))
            with pytest.raises(psycopg.errors.RaiseException):
                pending.result(timeout=5)
        assert operator.execute("select 1 from public.publication_registry where publication_key = %s", (draft[1],)).fetchone() is None


def test_concurrent_dispatch_commits_only_one_attempt_and_recovers_unknown():
    with connect() as db:
        draft = managed_draft(db)
    barrier = Barrier(4)

    def contender(_):
        with connect() as db:
            db.execute("set role service_role")
            barrier.wait(timeout=10)
            return authorize(db, draft)

    with ThreadPoolExecutor(max_workers=4) as pool:
        winners = [claim_id for claim_id in pool.map(contender, range(4)) if claim_id]
    assert len(winners) == 1
    with connect() as db:
        claim_id = winners[0]
        assert db.execute("select count(*) from public.publication_attempts where claim_id = %s", (claim_id,)).fetchone()[0] == 1
        db.execute("update public.editorial_approvals set revoked = true where reference = %s", (draft[2],))
        assert state(db, draft[1]) == "attempted"
        assert outcome(db, draft[1], claim_id, "unknown")
        db.execute("select public.vs_reconcile(%s,%s,'incident-evidence','123_456')", (draft[1], claim_id))
        assert state(db, draft[1]) == "published"


def test_dispatch_rolls_back_with_attempt_and_audit_and_rejects_future_schedule():
    with connect() as db:
        due = managed_draft(db)
        with pytest.raises(RuntimeError):
            with db.transaction():
                assert authorize(db, due)
                raise RuntimeError("abort")
        for table in ("publication_registry", "publication_attempts", "publication_dispatches"):
            assert db.execute(f"select count(*) from public.{table} where publication_key = %s", (due[1],)).fetchone()[0] == 0
        future = managed_draft(db, schedule="2999-01-01T00:00:00+00:00")
        with pytest.raises(psycopg.errors.RaiseException):
            authorize(db, future)


def test_cross_edition_dispatch_requires_story_reconciliation():
    with connect() as db:
        first_id, first_key, first_approval = managed_draft(db)
        second_key, second_approval = key(), key()
        db.execute(
            """select public.vs_save_publication_draft(
                %s,'2',%s,%s,'Updated','Second message','2020-01-01T00:00:00+00:00',
                'facebook','1482824814918153',null,null,null,null
            )""",
            (first_id, second_key, "b" * 64),
        )
        db.execute(
            """insert into public.editorial_approvals
                (reference,content_id,edition,fingerprint,approved_by,expires_at)
                values (%s,%s,'2',%s,'editor',now()+interval '1 hour')""",
            (second_approval, first_id, "b" * 64),
        )
    barrier = Barrier(2)
    editions = [
        ("1", first_key, FINGERPRINT, first_approval),
        ("2", second_key, "b" * 64, second_approval),
    ]

    def authorize_edition(db, edition):
        return db.execute(
            "select public.vs_authorize_dispatch(%s,%s,%s,%s,%s)", (first_id, *edition),
        ).fetchone()[0]

    def contender(edition):
        with connect() as db:
            db.execute("set role service_role")
            barrier.wait(timeout=10)
            try:
                return edition, authorize_edition(db, edition)
            except psycopg.DatabaseError as exc:
                assert exc.sqlstate == "PT409"
                return edition, None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(contender, editions))
    winners = [(edition, claim_id) for edition, claim_id in results if claim_id is not None]
    assert len(winners) == 1
    winner, claim_id = winners[0]
    loser = next(edition for edition, value in results if value is None)
    with connect() as db:
        assert outcome(db, winner[1], claim_id, "unknown")
        with pytest.raises(psycopg.DatabaseError) as error:
            authorize_edition(db, loser)
        assert error.value.sqlstate == "PT409"
        db.execute("select public.vs_reconcile(%s,%s,'review-evidence',null)", (winner[1], claim_id))
        assert authorize_edition(db, loser)


def test_service_cannot_directly_call_story_guard_internal_rpc():
    with connect() as db:
        db.execute("set role service_role")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("select public.vs_authorize_edition_internal(null,null,null,null,null)")


def test_marketing_category_is_immutable_and_does_not_modify_legacy_drafts():
    with connect() as db:
        legacy_id, _, _ = managed_draft(db)
        db.execute("set role service_role")
        creation = """select public.vs_save_marketing_draft(
            %s,'1',%s,%s,'Recruitment','Join our team','2020-01-01T00:00:00+00:00',
            'facebook','1482824814918153',null,null,null,null,%s
        )"""
        content_id, publication_key = key(), key()
        assert db.execute(creation, (content_id, publication_key, FINGERPRINT, "global-recruitment")).fetchone()[0]
        assert db.execute(creation, (content_id, publication_key, FINGERPRINT, "global-recruitment")).fetchone()[0]
        with pytest.raises(psycopg.errors.RaiseException):
            db.execute(creation, (content_id, publication_key, FINGERPRINT, "sports-news"))
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute(creation, (key(), key(), FINGERPRINT, "unsupported"))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("update public.content_items set campaign_category = 'sports-news' where content_id = %s", (content_id,))
        assert db.execute("select campaign_category from public.content_items where content_id = %s",
                          (content_id,)).fetchone() == ("global-recruitment",)
        assert db.execute("select campaign_category from public.content_items where content_id = %s",
                          (legacy_id,)).fetchone() == (None,)


def test_hub_roles_rate_limit_and_review_request_privileges():
    with connect() as db:
        user_id = uuid4()
        db.execute("insert into public.hub_members values (%s,'editor',true,'editor@example.invalid')", (user_id,))
        db.execute("set role authenticated")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("select * from public.hub_members")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("select public.vs_hub_login_attempt('global')")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("insert into public.hub_review_requests values (null,null,null,null)")
        db.execute("set role service_role")
        for _ in range(8):
            assert db.execute("select public.vs_hub_login_attempt(%s)", (str(user_id),)).fetchone()[0] is True
        assert db.execute("select public.vs_hub_login_attempt(%s)", (str(user_id),)).fetchone()[0] is False
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("update public.hub_members set role='owner'")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("insert into public.editorial_approvals (reference) values ('forbidden')")


def test_hub_market_link_is_atomic_and_immutable():
    from psycopg.types.json import Jsonb

    content_id, publication_key = key(), key()
    payload = {
        "p_content_id": content_id, "p_edition": "1", "p_key": publication_key,
        "p_fingerprint": FINGERPRINT, "p_title": "Recruitment", "p_message": "Synthetic",
        "p_scheduled_at": "2026-12-10T12:00:00Z", "p_platform": "facebook",
        "p_page_id": "1482824814918153", "p_category": "global-recruitment",
    }
    with connect() as db:
        db.execute("set role service_role")
        market_id = db.execute("""
            insert into public.recruitment_markets
                (country,country_code,region,sport,competition,reporters_needed,priority,status)
            values ('Poland','PL','Warsaw','football','Synthetic',4,'high','active') returning id
        """).fetchone()[0]
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            db.execute("select public.vs_save_market_draft(%s,%s)", (Jsonb(payload), uuid4()))
        assert db.execute("select count(*) from public.content_items where content_id=%s", (content_id,)).fetchone()[0] == 0
        assert db.execute("select public.vs_save_market_draft(%s,%s)", (Jsonb(payload), market_id)).fetchone()[0]
        assert db.execute("select public.vs_save_market_draft(%s,%s)", (Jsonb(payload), market_id)).fetchone()[0]
        with pytest.raises(psycopg.DatabaseError) as error:
            db.execute("select public.vs_save_market_draft(%s,%s)", (Jsonb(payload), uuid4()))
        assert error.value.sqlstate == "PT409"
        row = db.execute("select market_id,approval_state from public.hub_drafts where content_id=%s", (content_id,)).fetchone()
        assert row == (market_id, "awaiting review")
        assert db.execute("select active_markets,reporter_demand from public.hub_metrics").fetchone() == (1, 4)
