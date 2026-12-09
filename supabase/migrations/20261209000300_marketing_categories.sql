begin;

alter table public.content_items add column campaign_category text check (
    campaign_category in ('global-recruitment', 'country-specific-recruitment', 'sports-reporter-stories', 'corporate-announcements', 'business-development', 'live-sports-data', 'sports-news', 'sports-analytics', 'matchday-comics', 'full-time-comics', 'breaking-news-comics', 'weekly-sports-memes', 'community-engagement')
);

create function public.vs_save_marketing_draft(
    p_content_id text, p_edition text, p_key text, p_fingerprint text, p_title text, p_message text,
    p_scheduled_at timestamptz, p_platform text, p_page_id text,
    p_image_sha256 text, p_object_path text, p_content_type text, p_size_bytes bigint, p_category text
) returns boolean
language plpgsql security definer set search_path = ''
as $$
declare existing_category text;
begin
    if p_category is null then
        raise exception 'Campaign category required' using errcode = '22023';
    end if;
    perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_key, 0));
    select campaign_category into existing_category from public.content_items
        where content_id = p_content_id and edition = p_edition for update;
    if found then
        if existing_category is distinct from p_category then
            raise exception 'Edition is immutable' using errcode = 'P0001';
        end if;
        return public.vs_save_publication_draft(p_content_id, p_edition, p_key, p_fingerprint, p_title, p_message,
            p_scheduled_at, p_platform, p_page_id, p_image_sha256, p_object_path, p_content_type, p_size_bytes);
    end if;
    perform public.vs_save_publication_draft(p_content_id, p_edition, p_key, p_fingerprint, p_title, p_message,
        p_scheduled_at, p_platform, p_page_id, p_image_sha256, p_object_path, p_content_type, p_size_bytes);
    update public.content_items set campaign_category = p_category
        where content_id = p_content_id and edition = p_edition;
    return true;
end
$$;

revoke all on function public.vs_save_marketing_draft(text,text,text,text,text,text,timestamptz,text,text,text,text,text,bigint,text)
    from public, anon, authenticated, service_role;
grant execute on function public.vs_save_marketing_draft(text,text,text,text,text,text,timestamptz,text,text,text,text,text,bigint,text)
    to service_role;

alter function public.vs_schema_status() rename to vs_story_schema_status;
create function public.vs_schema_status() returns jsonb
language sql stable set search_path = ''
as $$
    select public.vs_story_schema_status() || pg_catalog.jsonb_build_object(
        'version', '20261209000300',
        'marketing_ready', pg_catalog.has_function_privilege('service_role',
            'public.vs_save_marketing_draft(text,text,text,text,text,text,timestamptz,text,text,text,text,text,bigint,text)', 'EXECUTE')
    )
$$;
revoke all on function public.vs_schema_status() from public, anon, authenticated, service_role;
grant execute on function public.vs_schema_status() to service_role;

commit;
