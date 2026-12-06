begin;

create table public.content_items (
    content_id text not null,
    edition text not null,
    fingerprint text not null check (fingerprint ~ '^[0-9a-f]{64}$'),
    created_at timestamptz not null default now(),
    primary key (content_id, edition),
    unique (content_id, edition, fingerprint)
);

create table public.media_assets (
    id uuid primary key default gen_random_uuid(),
    content_id text not null,
    edition text not null,
    bucket text not null check (bucket in ('brand-assets', 'generated-comics', 'social-banners')),
    object_path text not null,
    sha256 text not null check (sha256 ~ '^[0-9a-f]{64}$'),
    content_type text not null check (content_type in ('image/png', 'image/jpeg')),
    size_bytes bigint not null check (size_bytes > 0),
    created_at timestamptz not null default now(),
    foreign key (content_id, edition) references public.content_items,
    unique (bucket, object_path)
);
create index media_assets_content_idx on public.media_assets (content_id, edition);

create table public.editorial_approvals (
    reference text primary key check (length(btrim(reference)) > 0),
    content_id text not null,
    edition text not null,
    fingerprint text not null,
    approved_by text not null check (length(btrim(approved_by)) > 0),
    approved_at timestamptz not null default now(),
    expires_at timestamptz not null check (expires_at > approved_at),
    revoked boolean not null default false,
    foreign key (content_id, edition, fingerprint)
        references public.content_items (content_id, edition, fingerprint)
);
create index editorial_approvals_content_idx on public.editorial_approvals (content_id, edition);

create table public.publication_registry (
    publication_key text primary key check (publication_key ~ '^[0-9a-f]{64}$'),
    claim_id uuid not null unique,
    fingerprint text not null check (fingerprint ~ '^[0-9a-f]{64}$'),
    state text not null check (state in ('claimed','attempted','published','failed','unknown','cleared')),
    post_id text check (post_id ~ '^[0-9]{1,32}(_[0-9]{1,32})?$'),
    photo_id text check (photo_id ~ '^[0-9]{1,32}(_[0-9]{1,32})?$'),
    reason text,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    check ((state = 'published') = (post_id is not null))
);
create index publication_registry_state_idx on public.publication_registry (state, updated_at);

create table public.publication_attempts (
    id uuid primary key default gen_random_uuid(),
    publication_key text not null references public.publication_registry,
    claim_id uuid not null,
    fingerprint text not null check (fingerprint ~ '^[0-9a-f]{64}$'),
    event text not null check (event in ('attempted','published','failed','unknown')),
    post_id text,
    photo_id text,
    reason text,
    created_at timestamptz not null default now(),
    unique (claim_id, event)
);
create index publication_attempts_key_idx on public.publication_attempts (publication_key, created_at);

create table public.publication_reconciliations (
    id uuid primary key default gen_random_uuid(),
    publication_key text not null references public.publication_registry,
    claim_id uuid not null,
    fingerprint text not null check (fingerprint ~ '^[0-9a-f]{64}$'),
    prior_state text not null check (prior_state in ('claimed','attempted','unknown')),
    next_state text not null check (next_state in ('unknown','cleared','published')),
    evidence_ref text not null,
    operator_identity text not null,
    post_id text,
    created_at timestamptz not null default now()
);
create index publication_reconciliations_key_idx on public.publication_reconciliations (publication_key, created_at);

create table public.agent_runs (
    id uuid primary key default gen_random_uuid(),
    agent_name text not null,
    state text not null check (state in ('running','succeeded','failed')),
    started_at timestamptz not null default now(),
    finished_at timestamptz,
    check ((state = 'running') = (finished_at is null)),
    check (finished_at >= started_at)
);
create index agent_runs_name_idx on public.agent_runs (agent_name, started_at desc);

do $$
declare table_name text;
begin
    foreach table_name in array array['content_items','media_assets','editorial_approvals',
        'publication_registry','publication_attempts','publication_reconciliations','agent_runs']
    loop
        execute format('alter table public.%I enable row level security', table_name);
        execute format('revoke all on table public.%I from public, anon, authenticated, service_role', table_name);
        execute format('grant select on table public.%I to service_role', table_name);
    end loop;
end
$$;
grant usage on schema public to service_role;
grant insert on public.content_items, public.media_assets to service_role;
grant insert, update on public.agent_runs to service_role;

create function public.vs_claim(p_key text, p_fingerprint text) returns uuid
language sql security definer set search_path = ''
as $$
    insert into public.publication_registry as registry (publication_key, claim_id, fingerprint, state)
    values (p_key, pg_catalog.gen_random_uuid(), p_fingerprint, 'claimed')
    on conflict (publication_key) do update
        set claim_id = excluded.claim_id, fingerprint = excluded.fingerprint, state = 'claimed',
            post_id = null, photo_id = null, reason = null, updated_at = pg_catalog.now()
        where registry.state = 'cleared'
    returning claim_id
$$;

create function public.vs_record_attempt(p_key text, p_claim uuid) returns boolean
language plpgsql security definer set search_path = ''
as $$
declare exact_fingerprint text;
begin
    update public.publication_registry set state = 'attempted', updated_at = pg_catalog.now()
        where publication_key = p_key and claim_id = p_claim and state = 'claimed'
        returning fingerprint into exact_fingerprint;
    if not found then raise exception 'Publication state conflict' using errcode = 'P0001'; end if;
    insert into public.publication_attempts (publication_key, claim_id, fingerprint, event)
        values (p_key, p_claim, exact_fingerprint, 'attempted');
    return true;
end
$$;

create function public.vs_record_outcome(p_key text, p_claim uuid, p_state text,
    p_post_id text, p_photo_id text, p_reason text) returns boolean
language plpgsql security definer set search_path = ''
as $$
declare exact_fingerprint text;
begin
    if p_state is null or p_state not in ('published','failed','unknown') then
        raise exception 'Invalid outcome' using errcode = '22023';
    end if;
    update public.publication_registry set state = p_state, post_id = p_post_id,
        photo_id = p_photo_id, reason = p_reason, updated_at = pg_catalog.now()
        where publication_key = p_key and claim_id = p_claim and state = 'attempted'
        returning fingerprint into exact_fingerprint;
    if not found then raise exception 'Publication state conflict' using errcode = 'P0001'; end if;
    insert into public.publication_attempts (publication_key, claim_id, fingerprint, event, post_id, photo_id, reason)
        values (p_key, p_claim, exact_fingerprint, p_state, p_post_id, p_photo_id, p_reason);
    return true;
end
$$;

create function public.vs_reconcile(p_key text, p_claim uuid, p_evidence text, p_post_id text)
returns boolean language plpgsql security definer set search_path = ''
as $$
declare
    next_state text := case when p_post_id is null then 'cleared' else 'published' end;
    exact_fingerprint text;
begin
    if p_evidence is null or pg_catalog.btrim(p_evidence) = '' then
        raise exception 'Evidence required' using errcode = '22023';
    end if;
    update public.publication_registry set state = next_state, post_id = p_post_id,
        reason = 'reconciled', updated_at = pg_catalog.now()
        where publication_key = p_key and claim_id = p_claim and state = 'unknown'
        returning fingerprint into exact_fingerprint;
    if not found then raise exception 'Publication state conflict' using errcode = 'P0001'; end if;
    insert into public.publication_reconciliations
        (publication_key, claim_id, fingerprint, prior_state, next_state, evidence_ref, operator_identity, post_id)
        values (p_key, p_claim, exact_fingerprint, 'unknown', next_state, p_evidence, 'trusted_backend', p_post_id);
    return true;
end
$$;

-- Owner-only operation. Confirm worker quiescence from external evidence before use.
create function public.vs_recover_abandoned(p_key text, p_claim uuid, p_expected text,
    p_operator text, p_evidence text) returns boolean
language plpgsql security definer set search_path = ''
as $$
declare
    next_state text;
    exact_fingerprint text;
begin
    if p_expected is null or p_expected not in ('claimed','attempted') or
        p_operator is null or pg_catalog.btrim(p_operator) = '' or
        p_evidence is null or pg_catalog.btrim(p_evidence) = '' then
        raise exception 'Operator and evidence required' using errcode = '22023';
    end if;
    next_state := case when p_expected = 'claimed' then 'cleared' else 'unknown' end;
    update public.publication_registry set state = next_state, reason = 'abandoned_recovery',
        updated_at = pg_catalog.now()
        where publication_key = p_key and claim_id = p_claim and state = p_expected
        returning fingerprint into exact_fingerprint;
    if not found then raise exception 'Publication state conflict' using errcode = 'P0001'; end if;
    insert into public.publication_reconciliations
        (publication_key, claim_id, fingerprint, prior_state, next_state, evidence_ref, operator_identity)
        values (p_key, p_claim, exact_fingerprint, p_expected, next_state, p_evidence, p_operator);
    return true;
end
$$;

create function public.vs_schema_status() returns jsonb
language sql stable set search_path = ''
as $$
    select pg_catalog.jsonb_build_object(
        'version', '20261206000100',
        'tables_ready', (select pg_catalog.bool_and(
            pg_catalog.to_regclass(name) is not null and
            pg_catalog.has_table_privilege('service_role', pg_catalog.to_regclass(name), 'SELECT')
        ) from pg_catalog.unnest(array[
            'public.content_items','public.media_assets','public.editorial_approvals',
            'public.publication_registry','public.publication_attempts','public.publication_reconciliations',
            'public.agent_runs'
        ]) as required(name)),
        'registry_ready', (select pg_catalog.bool_and(
            pg_catalog.to_regprocedure(signature) is not null and
            pg_catalog.has_function_privilege('service_role', pg_catalog.to_regprocedure(signature), 'EXECUTE')
        ) from pg_catalog.unnest(array[
            'public.vs_claim(text,text)', 'public.vs_record_attempt(text,uuid)',
            'public.vs_record_outcome(text,uuid,text,text,text,text)', 'public.vs_reconcile(text,uuid,text,text)'
        ]) as required(signature)) and
        pg_catalog.to_regprocedure('public.vs_recover_abandoned(text,uuid,text,text,text)') is not null
    )
$$;

revoke all on function public.vs_claim(text,text), public.vs_record_attempt(text,uuid),
    public.vs_record_outcome(text,uuid,text,text,text,text), public.vs_reconcile(text,uuid,text,text),
    public.vs_recover_abandoned(text,uuid,text,text,text), public.vs_schema_status()
    from public, anon, authenticated, service_role;
grant execute on function public.vs_claim(text,text), public.vs_record_attempt(text,uuid),
    public.vs_record_outcome(text,uuid,text,text,text,text), public.vs_reconcile(text,uuid,text,text),
    public.vs_schema_status() to service_role;

insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
select bucket, bucket, false, 10000000, array['image/png','image/jpeg']
from pg_catalog.unnest(array['brand-assets','generated-comics','social-banners']) as names(bucket)
on conflict (id) do update set public = false, file_size_limit = excluded.file_size_limit,
    allowed_mime_types = excluded.allowed_mime_types;

-- These restrictive policies also protect the buckets if a broad Storage policy exists.
create policy visionsport_private_media on storage.objects
    as restrictive for all to anon, authenticated
    using (bucket_id not in ('brand-assets','generated-comics','social-banners'))
    with check (bucket_id not in ('brand-assets','generated-comics','social-banners'));

commit;
