begin;

create table public.hub_members (
    user_id uuid primary key,
    role text not null check (role in ('owner','administrator','editor','recruitment-manager','viewer')),
    active boolean not null default true
);
create table public.hub_sessions (
    token_hash text primary key check (token_hash ~ '^[0-9a-f]{64}$'),
    user_id uuid not null references public.hub_members on delete cascade,
    expires_at timestamptz not null
);
create index hub_sessions_expiry_idx on public.hub_sessions(expires_at);

create table public.hub_login_limits (
    key text primary key,
    window_started timestamptz not null,
    attempts integer not null check (attempts > 0)
);

create function public.vs_hub_login_attempt(p_key text) returns boolean
language plpgsql security definer set search_path = ''
as $$
declare used integer;
begin
    -- Fixed windows. Only one bounded global row and one row per authorized account are admitted.
    if p_key <> 'global' and not exists (
        select 1 from public.hub_members where user_id::text = p_key and active
    ) then return false; end if;
    insert into public.hub_login_limits as limits values (p_key, pg_catalog.clock_timestamp(), 1)
    on conflict (key) do update set
        attempts = case when limits.window_started < pg_catalog.clock_timestamp() - interval '5 minutes'
                        then 1 else least(limits.attempts + 1, 1000) end,
        window_started = case when limits.window_started < pg_catalog.clock_timestamp() - interval '5 minutes'
                              then pg_catalog.clock_timestamp() else limits.window_started end
    returning attempts into used;
    return used <= case when p_key = 'global' then 60 else 8 end;
end
$$;

alter table public.hub_members add column email text unique not null check (email = lower(email));

create table public.recruitment_markets (
    id uuid primary key default gen_random_uuid(),
    country text not null check (length(btrim(country)) between 1 and 100),
    country_code text not null check (country_code ~ '^[A-Z]{2}$'),
    region text not null,
    sport text not null check (sport in ('football','basketball')),
    competition text not null,
    reporters_needed integer not null check (reporters_needed between 0 and 10000),
    priority text not null check (priority in ('critical','high','medium','low')),
    status text not null check (status in ('planned','active','screening','partially-covered','covered','paused','closed')),
    campaign_reference text not null default '',
    application_url text not null default '',
    notes text not null default '',
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    archived_at timestamptz
);
create index recruitment_market_filters_idx on public.recruitment_markets(country_code,sport,priority,status)
    where archived_at is null;

create table public.hub_draft_markets (
    content_id text not null,
    edition text not null,
    market_id uuid not null references public.recruitment_markets,
    primary key (content_id,edition),
    foreign key (content_id,edition) references public.content_items
);
create index hub_draft_market_idx on public.hub_draft_markets(market_id);

create table public.hub_review_requests (
    content_id text not null,
    edition text not null,
    fingerprint text not null,
    requested_by uuid not null references public.hub_members,
    requested_at timestamptz not null default now(),
    primary key(content_id,edition),
    foreign key (content_id,edition,fingerprint) references public.content_items(content_id,edition,fingerprint)
);

create function public.vs_save_market_draft(p_draft jsonb, p_market uuid) returns boolean
language plpgsql security definer set search_path = ''
as $$
declare d record;
was_present boolean;
linked uuid;
begin
    select * into d from pg_catalog.jsonb_to_record(p_draft) as x(
        p_content_id text,p_edition text,p_key text,p_fingerprint text,p_title text,p_message text,
        p_scheduled_at timestamptz,p_platform text,p_page_id text,p_image_sha256 text,p_object_path text,
        p_content_type text,p_size_bytes bigint,p_category text
    );
    perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(d.p_key, 0));
    if p_market is null or d.p_category is null or d.p_category not in ('global-recruitment','country-specific-recruitment') then
        raise exception 'Recruitment category required' using errcode = '22023';
    end if;
    select exists(select 1 from public.content_items where content_id=d.p_content_id and edition=d.p_edition)
        into was_present;
    select market_id into linked from public.hub_draft_markets where content_id=d.p_content_id and edition=d.p_edition;
    if was_present and linked is distinct from p_market then
        raise exception 'Edition association is immutable' using errcode = 'PT409';
    end if;
    if not was_present and not exists (
        select 1 from public.recruitment_markets where id=p_market and archived_at is null
    ) then
        raise exception 'Recruitment market unavailable' using errcode = '22023';
    end if;
    perform public.vs_save_marketing_draft(d.p_content_id,d.p_edition,d.p_key,d.p_fingerprint,d.p_title,d.p_message,
        d.p_scheduled_at,d.p_platform,d.p_page_id,d.p_image_sha256,d.p_object_path,d.p_content_type,d.p_size_bytes,d.p_category);
    if not was_present then
        insert into public.hub_draft_markets values(d.p_content_id,d.p_edition,p_market);
    end if;
    return true;
end
$$;

create view public.hub_drafts with (security_invoker=true) as
select d.content_id,d.edition,d.title,d.campaign_category,d.scheduled_at,d.platform,d.fingerprint,
       d.created_at, m.market_id,
       coalesce(r.state,'draft') as publication_state,
       case when exists(select 1 from public.editorial_approvals a where a.content_id=d.content_id and a.edition=d.edition
                       and a.fingerprint=d.fingerprint and not a.revoked and a.approved_at <= now() and a.expires_at > now())
            then 'approved'
            when q.content_id is not null then 'review requested'
            else 'awaiting review' end as approval_state
from public.content_items d
left join public.publication_registry r using(publication_key)
left join public.hub_draft_markets m using(content_id,edition)
left join public.hub_review_requests q using(content_id,edition)
where d.publication_key is not null;

create view public.hub_publication_history with (security_invoker=true) as
select r.publication_key,d.content_id,d.edition,d.campaign_category,d.platform,r.state,r.post_id,r.photo_id,
       r.updated_at,
       (select min(a.created_at) from public.publication_attempts a
        where a.publication_key=r.publication_key and a.claim_id=r.claim_id and a.event='attempted') as attempted_at,
       case when r.reason in ('timeout','network_error','rate_limited','authentication','access_denied','invalid_response',
         'post_id_missing','unexpected_write_error','abandoned_recovery','reconciled','api_error','response_read_error')
         then r.reason when r.reason is not null then 'recorded_reason' end as reason,
       case when r.state in ('attempted','unknown') then 'operator review required'
            when exists(select 1 from public.publication_reconciliations x where x.publication_key=r.publication_key)
            then 'reconciliation recorded' else 'none recorded' end as reconciliation
from public.publication_registry r left join public.content_items d using(publication_key);

create view public.hub_metrics with (security_invoker=true) as
select (select count(*) from public.content_items) as content_items,
       (select count(*) from public.hub_drafts where publication_state='draft') as drafts,
       (select count(*) from public.publication_registry where state='published') as published,
       (select count(*) from public.hub_drafts where approval_state='review requested' and publication_state<>'published') as pending,
       (select count(*) from public.publication_attempts where event='failed') as failures,
       (select count(*) from public.publication_registry where state='unknown') as unknown,
       (select count(*) from public.recruitment_markets where status='active' and archived_at is null) as active_markets,
       (select coalesce(sum(reporters_needed),0) from public.recruitment_markets
        where archived_at is null and status in ('active','screening','partially-covered')) as reporter_demand;

do $$
declare t text;
begin
    foreach t in array array['hub_members','hub_sessions','hub_login_limits','recruitment_markets',
                             'hub_draft_markets','hub_review_requests'] loop
        execute format('alter table public.%I enable row level security',t);
        execute format('revoke all on table public.%I from public, anon, authenticated, service_role',t);
    end loop;
end
$$;
revoke all on public.hub_drafts,public.hub_publication_history,public.hub_metrics from public,anon,authenticated,service_role;
grant select on public.hub_members,public.hub_sessions,public.recruitment_markets,public.hub_draft_markets,
                public.hub_review_requests,public.hub_drafts,public.hub_publication_history,public.hub_metrics to service_role;
grant insert,delete on public.hub_sessions to service_role;
grant insert,update on public.recruitment_markets to service_role;
grant insert on public.hub_review_requests to service_role;
revoke all on function public.vs_hub_login_attempt(text),public.vs_save_market_draft(jsonb,uuid)
    from public,anon,authenticated,service_role;
grant execute on function public.vs_hub_login_attempt(text),public.vs_save_market_draft(jsonb,uuid) to service_role;

alter function public.vs_schema_status() rename to vs_marketing_schema_status;
create function public.vs_schema_status() returns jsonb language sql stable set search_path = '' as $$
    select public.vs_marketing_schema_status() || pg_catalog.jsonb_build_object(
        'version','20261210000100',
        'hub_ready',pg_catalog.has_table_privilege('service_role','public.hub_metrics','SELECT')
    )
$$;
revoke all on function public.vs_schema_status() from public,anon,authenticated,service_role;
grant execute on function public.vs_schema_status() to service_role;
commit;
