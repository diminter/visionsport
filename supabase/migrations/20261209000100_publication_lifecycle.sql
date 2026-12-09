begin;

alter table public.content_items
    add column publication_key text unique check (publication_key ~ '^[0-9a-f]{64}$'),
    add column title text,
    add column message text,
    add column scheduled_at timestamptz,
    add column platform text,
    add column destination_page_id text,
    add column image_sha256 text check (image_sha256 ~ '^[0-9a-f]{64}$'),
    add constraint publication_fields_complete check (publication_key is null or (
        title is not null and length(btrim(title)) > 0 and
        message is not null and length(btrim(message)) > 0 and
        scheduled_at is not null and platform is not null and platform = 'facebook' and
        destination_page_id is not null and destination_page_id = '1482824814918153'
    ));

alter function public.vs_claim(text,text) rename to vs_claim_internal;
alter function public.vs_record_attempt(text,uuid) rename to vs_record_attempt_internal;
alter function public.vs_schema_status() rename to vs_base_schema_status;
revoke all on function public.vs_claim_internal(text,text), public.vs_record_attempt_internal(text,uuid)
    from public, anon, authenticated, service_role;
revoke all on function public.vs_base_schema_status() from public, anon, authenticated;

create function public.vs_claim(p_key text, p_fingerprint text) returns uuid
language plpgsql security definer set search_path = ''
as $$
begin
    perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_key, 0));
    if exists (select 1 from public.content_items where publication_key = p_key) then
        raise exception 'Managed publication requires dispatch authorization' using errcode = 'P0001';
    end if;
    return public.vs_claim_internal(p_key, p_fingerprint);
end
$$;

create function public.vs_record_attempt(p_key text, p_claim uuid) returns boolean
language plpgsql security definer set search_path = ''
as $$
begin
    if exists (select 1 from public.content_items where publication_key = p_key) then
        raise exception 'Managed publication requires dispatch authorization' using errcode = 'P0001';
    end if;
    return public.vs_record_attempt_internal(p_key, p_claim);
end
$$;

create function public.vs_save_publication_draft(
    p_content_id text, p_edition text, p_key text, p_fingerprint text, p_title text, p_message text,
    p_scheduled_at timestamptz, p_platform text, p_page_id text,
    p_image_sha256 text, p_object_path text, p_content_type text, p_size_bytes bigint
) returns boolean
language plpgsql security definer set search_path = ''
as $$
declare draft public.content_items%rowtype;
begin
    if p_key is null or p_content_id is null or p_content_id !~ '^[a-z0-9][a-z0-9_-]{0,79}$'
        or p_edition is null or p_edition !~ '^[a-z0-9][a-z0-9_-]{0,79}$' then
        raise exception 'Invalid publication identity' using errcode = '22023';
    end if;
    perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_key, 0));
    if exists (select 1 from public.publication_registry where publication_key = p_key)
        and not exists (select 1 from public.content_items where publication_key = p_key) then
        raise exception 'Publication key already registered' using errcode = 'P0001';
    end if;
    insert into public.content_items (
        content_id, edition, fingerprint, publication_key, title, message, scheduled_at,
        platform, destination_page_id, image_sha256
    ) values (
        p_content_id, p_edition, p_fingerprint, p_key, p_title, p_message, p_scheduled_at,
        p_platform, p_page_id, p_image_sha256
    ) on conflict (content_id, edition) do nothing;
    select * into strict draft from public.content_items where content_id = p_content_id and edition = p_edition for update;
    if row(draft.fingerprint, draft.publication_key, draft.title, draft.message, draft.scheduled_at,
        draft.platform, draft.destination_page_id, draft.image_sha256) is distinct from
        row(p_fingerprint, p_key, p_title, p_message, p_scheduled_at, p_platform, p_page_id, p_image_sha256) then
        raise exception 'Edition is immutable' using errcode = 'P0001';
    end if;

    if p_image_sha256 is not null then
        if p_content_type is null or p_content_type not in ('image/png','image/jpeg') or p_object_path is null
            or p_object_path <> p_key || '/' || p_image_sha256 ||
                (case when p_content_type = 'image/png' then '.png' else '.jpg' end)
            or p_size_bytes is null or p_size_bytes not between 1 and 10000000 then
            raise exception 'Invalid media metadata' using errcode = '22023';
        end if;
        insert into public.media_assets (content_id, edition, bucket, object_path, sha256, content_type, size_bytes)
        values (p_content_id, p_edition, 'social-banners', p_object_path, p_image_sha256, p_content_type, p_size_bytes)
        on conflict (bucket, object_path) do nothing;
        if not exists (
            select 1 from public.media_assets where content_id = p_content_id and edition = p_edition
                and bucket = 'social-banners' and object_path = p_object_path and sha256 = p_image_sha256
                and content_type = p_content_type and size_bytes = p_size_bytes
        ) then
            raise exception 'Media is immutable' using errcode = 'P0001';
        end if;
    elsif p_object_path is not null or p_content_type is not null or p_size_bytes is not null then
        raise exception 'Unexpected media metadata' using errcode = '22023';
    end if;
    return true;
end
$$;

create function public.vs_authorize_dispatch(
    p_content_id text, p_edition text, p_key text, p_fingerprint text, p_approval text
) returns uuid
language plpgsql security definer set search_path = ''
as $$
declare
    draft public.content_items%rowtype;
    approval public.editorial_approvals%rowtype;
    authorized_claim uuid;
    authorized_at timestamptz;
begin
    perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_key, 0));
    select * into draft from public.content_items
        where content_id = p_content_id and edition = p_edition and publication_key = p_key
            and fingerprint = p_fingerprint and platform = 'facebook' and destination_page_id = '1482824814918153';
    if not found then raise exception 'Publication edition mismatch' using errcode = 'P0001'; end if;

    -- Revocation updates the same row. The committed transaction is the dispatch boundary.
    select * into approval from public.editorial_approvals
        where reference = p_approval and content_id = p_content_id and edition = p_edition
            and fingerprint = p_fingerprint for update;
    authorized_at := pg_catalog.clock_timestamp();
    if approval.reference is null or approval.revoked or approval.approved_at > authorized_at
        or approval.expires_at <= authorized_at or draft.scheduled_at > authorized_at then
        raise exception 'Dispatch approval is unavailable' using errcode = 'P0001';
    end if;

    authorized_claim := public.vs_claim_internal(p_key, p_fingerprint);
    if authorized_claim is null then return null; end if;
    perform public.vs_record_attempt_internal(p_key, authorized_claim);

    -- Store the identity and authorization in a separate immutable row, leaving attempt events append-only.
    insert into public.publication_dispatches (
        claim_id, publication_key, content_id, edition, platform, fingerprint, approval_reference, authorized_at
    ) values (
        authorized_claim, p_key, p_content_id, p_edition, draft.platform, p_fingerprint, p_approval, authorized_at
    );
    return authorized_claim;
end
$$;

create table public.publication_dispatches (
    claim_id uuid primary key,
    publication_key text not null references public.publication_registry,
    content_id text not null,
    edition text not null,
    platform text not null check (platform = 'facebook'),
    fingerprint text not null,
    approval_reference text not null references public.editorial_approvals,
    authorized_at timestamptz not null,
    foreign key (content_id, edition, fingerprint) references public.content_items (content_id, edition, fingerprint)
);
create index publication_dispatches_key_idx on public.publication_dispatches (publication_key, authorized_at);
alter table public.publication_dispatches enable row level security;
revoke all on public.publication_dispatches from public, anon, authenticated, service_role;
grant select on public.publication_dispatches to service_role;

-- Force managed drafts through the idempotent RPC while preserving legacy inserts.
revoke insert on public.content_items, public.media_assets from service_role;
grant insert (content_id, edition, fingerprint, created_at) on public.content_items to service_role;
grant insert on public.media_assets to service_role;

create function public.vs_schema_status() returns jsonb
language sql stable set search_path = ''
as $$
    select public.vs_base_schema_status() || pg_catalog.jsonb_build_object(
        'version', '20261209000100',
        'lifecycle_ready', pg_catalog.has_table_privilege('service_role', 'public.publication_dispatches', 'SELECT')
            and pg_catalog.has_function_privilege('service_role',
                'public.vs_authorize_dispatch(text,text,text,text,text)', 'EXECUTE')
            and pg_catalog.has_function_privilege('service_role',
                'public.vs_save_publication_draft(text,text,text,text,text,text,timestamptz,text,text,text,text,text,bigint)', 'EXECUTE')
    )
$$;

revoke all on function public.vs_claim(text,text), public.vs_record_attempt(text,uuid), public.vs_schema_status(),
    public.vs_authorize_dispatch(text,text,text,text,text),
    public.vs_save_publication_draft(text,text,text,text,text,text,timestamptz,text,text,text,text,text,bigint)
    from public, anon, authenticated, service_role;
grant execute on function public.vs_claim(text,text), public.vs_record_attempt(text,uuid), public.vs_schema_status(),
    public.vs_authorize_dispatch(text,text,text,text,text),
    public.vs_save_publication_draft(text,text,text,text,text,text,timestamptz,text,text,text,text,text,bigint)
    to service_role;

commit;
