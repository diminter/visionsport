begin;

alter function public.vs_authorize_dispatch(text,text,text,text,text)
    rename to vs_authorize_edition_internal;
revoke all on function public.vs_authorize_edition_internal(text,text,text,text,text)
    from public, anon, authenticated, service_role;

create function public.vs_authorize_dispatch(
    p_content_id text, p_edition text, p_key text, p_fingerprint text, p_approval text
) returns uuid
language plpgsql security definer set search_path = ''
as $$
begin
    -- All managed editions of one story share this lock. The inner RPC also locks its edition and approval.
    perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_content_id, 1));
    if exists (
        select 1
        from public.content_items as draft
        join public.publication_registry as registry on registry.publication_key = draft.publication_key
        where draft.content_id = p_content_id and draft.edition <> p_edition
            and registry.state in ('claimed', 'attempted', 'unknown')
    ) then
        raise exception 'Another edition requires publication reconciliation' using errcode = 'PT409';
    end if;
    return public.vs_authorize_edition_internal(p_content_id, p_edition, p_key, p_fingerprint, p_approval);
end
$$;

revoke all on function public.vs_authorize_dispatch(text,text,text,text,text)
    from public, anon, authenticated, service_role;
grant execute on function public.vs_authorize_dispatch(text,text,text,text,text) to service_role;

alter function public.vs_schema_status() rename to vs_lifecycle_schema_status;
create function public.vs_schema_status() returns jsonb
language sql stable set search_path = ''
as $$
    select public.vs_lifecycle_schema_status() ||
        pg_catalog.jsonb_build_object('version', '20261209000200')
$$;
revoke all on function public.vs_schema_status() from public, anon, authenticated, service_role;
grant execute on function public.vs_schema_status() to service_role;

commit;
