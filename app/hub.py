"""Authenticated Vision Sport administration routes."""

import os
import re
from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from agents.facebook_publisher import FACEBOOK_PAGE_ID, MAX_IMAGE_BYTES, InvalidPublication
from agents.publication_preparation import VALIDATION_MESSAGES, build_draft, persist_draft
from agents.supabase_connection import SCHEMA_VERSION, check_connection
from app.hub_auth import (
    CREATE_DRAFTS, LOGIN_COOKIE, MANAGE_MARKETS, MANAGE_SETTINGS, SESSION_COOKIE, SESSION_SECONDS,
    HubAuth, HubConfig, check_signature,
)
from config.marketing import CampaignCategory
from database.hub import (
    MARKET_STATUSES, PAGE_SIZE, PRIORITIES, PUBLICATION_STATES, SPORTS, FormError, HubRepository, parse_market,
)
from database.supabase_client import SupabaseClient, SupabaseError
from database.supabase_drafts import SupabaseDraftRepository, parse_schedule
from database.supabase_storage import SupabaseStorage
from providers.publication_media import TEMPLATES, ManualUpload, MediaPreparationError, TemplateGenerated

router = APIRouter(prefix="/admin", include_in_schema=False)
ROOT = Path(__file__).resolve().parents[1]
templates = Jinja2Templates(directory=ROOT / "templates" / "hub")

NAV = {
    "": "Overview", "recruitment": "Global Recruitment", "content": "Content Studio",
    "calendar": "Content Calendar", "editorial": "Editorial Approval", "social": "Social Media",
    "history": "Publication History", "intelligence": "Sports Intelligence", "agents": "AI Agents",
    "analytics": "Analytics", "system": "System Health", "settings": "Settings",
}
PLANNED = {
    "social": "Channel management is planned. Authorized publication uses the existing controlled workflow.",
    "intelligence": "Live sports feeds and data reporting are planned.",
    "analytics": "Marketing and coverage analytics are planned.",
}
IMPLEMENTED_AGENTS = ("Facebook Connection", "Facebook Publisher", "Publication Preparation", "Supabase Connection")
PLANNED_AGENTS = (
    "Global Recruitment Agent", "Market Research Agent", "Federation Outreach Agent", "Football Data Agent",
    "Basketball Data Agent", "News Scout", "AI Journalist", "Comic Story Agent", "Art Director",
    "Marketing Analytics Agent", "System Guardian",
)
METRICS = {
    "content_items": "Content items", "drafts": "Draft publications", "published": "Published posts",
    "pending": "Pending approvals", "failures": "Failed attempts", "unknown": "Unknown outcomes",
    "active_markets": "Active markets", "reporter_demand": "Reporter demand",
}


def label(value):
    return str(value).replace("-", " ").replace("_", " ").capitalize() if value is not None else "Unavailable"


class Hub:
    def __init__(self, client, auth):
        self.client = client
        self.auth = auth
        self.repo = HubRepository(client)
        self.storage = SupabaseStorage(client)


def get_hub():
    try:
        config = HubConfig.from_env()
        client = SupabaseClient(config)
    except ValueError:
        raise HTTPException(503, "Dashboard configuration is unavailable.") from None
    return Hub(client, HubAuth(client, config))


def current_member(request: Request, hub: Hub = Depends(get_hub)):
    member = hub.auth.member(request.cookies.get(SESSION_COOKIE, ""))
    if member is None:
        raise HTTPException(401, "Sign in to continue.")
    return member


def render(request, page, member=None, *, status=200, **values):
    return templates.TemplateResponse(request, "hub.html", {
        "page": page, "member": member, "nav": NAV,
        "title": NAV.get(page.split("/")[0], "Sign in" if page == "login" else "Request status"),
        "label": label, "can_manage": bool(member and member.role in MANAGE_MARKETS),
        "can_edit": bool(member and member.role in CREATE_DRAFTS),
        "can_settings": bool(member and member.role in MANAGE_SETTINGS),
        **values,
    }, status_code=status)


def set_cookie(response, name, token, age):
    response.set_cookie(name, token, max_age=age, secure=True, httponly=True, samesite="strict", path="/")


def redirect(path):
    return RedirectResponse(path, status_code=303)


def authorize(member, roles):
    if member.role not in roles:
        raise HTTPException(403, "Your role does not allow this action.")


def csrf(request, hub):
    return hub.auth.sign(request.cookies.get(SESSION_COOKIE, ""), "csrf")


def validate_csrf(request, hub):
    if not check_signature(request.headers.get("x-csrf-token", ""), csrf(request, hub)):
        raise HTTPException(403, "Refresh the page before submitting this form.")


def options():
    categories = [(item.value, category_label(item.value)) for item in CampaignCategory]
    return {"sports": SPORTS, "priorities": PRIORITIES, "market_statuses": MARKET_STATUSES,
            "categories": categories, "templates": TEMPLATES, "page_id": FACEBOOK_PAGE_ID,
            "publication_states": PUBLICATION_STATES}


def category_label(category):
    return category.replace("-", " ").title()


def list_page(request, hub, table, filters=None, *, order=None):
    raw = request.query_params.get("page", "1")
    if not re.fullmatch(r"[1-9][0-9]{0,3}", raw):
        raise HTTPException(400, "Invalid page number.")
    page = int(raw)
    records = hub.repo.list(table, filters, order=order, offset=(page - 1) * PAGE_SIZE)
    links = {}
    params = dict(request.query_params)
    for name, enabled, target in (("previous", page > 1, page - 1), ("next", len(records) > PAGE_SIZE, page + 1)):
        if enabled:
            links[name] = "?" + urlencode({**params, "page": target})
    return {"rows": records[:PAGE_SIZE], "pagination": links, "page_number": page}


def choice_filter(request, key, allowed):
    value = request.query_params.get(key, "")
    if value and value not in allowed:
        raise HTTPException(400, "Unsupported filter.")
    return value


def search_filter(request, *columns):
    search = request.query_params.get("q", "").strip()
    if not search:
        return {}
    # PostgREST logical filters use reserved punctuation. Accept human search terms only.
    if len(search) > 80 or not all(c.isalnum() or c in " -_" for c in search):
        raise HTTPException(400, "Use letters, numbers, spaces, hyphens or underscores for search.")
    search = search.replace("_", r"\_")
    return {"or": "(" + ",".join(f"{column}.ilike.*{search}*" for column in columns) + ")"}


@router.get("/login")
def login_page(request: Request, hub: Hub = Depends(get_hub)):
    nonce, signature = hub.auth.login_challenge()
    response = render(request, "login", login_csrf=signature)
    set_cookie(response, LOGIN_COOKIE, nonce, 600)
    return response


@router.post("/login")
async def login(request: Request, hub: Hub = Depends(get_hub)):
    async with request.form(max_files=0, max_fields=4) as form:
        valid = hub.auth.valid_login_challenge(request.cookies.get(LOGIN_COOKIE, ""), str(form.get("csrf", "")))
        if not valid:
            raise HTTPException(403, "Refresh the sign-in page and try again.")
        token = await run_in_threadpool(hub.auth.login, str(form.get("email", "")), str(form.get("password", "")))
    if token is None:
        nonce, signature = hub.auth.login_challenge()
        response = render(request, "login", status=401, login_csrf=signature, error="Sign-in failed.")
        set_cookie(response, LOGIN_COOKIE, nonce, 600)
        return response
    response = redirect("/admin")
    set_cookie(response, SESSION_COOKIE, token, SESSION_SECONDS)
    response.delete_cookie(LOGIN_COOKIE, secure=True, httponly=True, samesite="strict")
    return response


@router.post("/logout")
def logout(request: Request, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    validate_csrf(request, hub)
    hub.auth.logout(request.cookies[SESSION_COOKIE])
    response = redirect("/admin/login")
    response.delete_cookie(SESSION_COOKIE, secure=True, httponly=True, samesite="strict")
    return response


@router.get("")
def overview(request: Request, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    try:
        metrics = next(iter(hub.repo.list("hub_metrics", limit=1)), {})
    except SupabaseError:
        metrics = {}
    try:
        activity = hub.repo.list("hub_publication_history", order="updated_at.desc", limit=6)
    except SupabaseError:
        activity = None
    try:
        runs = latest_runs(hub)
    except SupabaseError:
        runs = None
    return render(request, "", member, csrf=csrf(request, hub), metrics=metrics, metric_names=METRICS, rows=activity, runs=runs)


@router.get("/recruitment")
def recruitment(request: Request, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    filters = {"archived_at": "not.is.null" if request.query_params.get("archived") == "1" else "is.null",
               **search_filter(request, "country", "region", "competition")}
    for key, allowed in (("country_code", None), ("sport", SPORTS), ("priority", PRIORITIES), ("status", MARKET_STATUSES)):
        value = choice_filter(request, key, allowed) if allowed else request.query_params.get(key, "").upper()
        if value:
            if key == "country_code" and not re.fullmatch(r"[A-Z]{2}", value):
                raise HTTPException(400, "Use a two-letter country code.")
            filters[key] = f"eq.{value}"
    return render(request, "recruitment", member, csrf=csrf(request, hub), **options(),
                  **list_page(request, hub, "recruitment_markets", filters, order="updated_at.desc,id"))


@router.get("/recruitment/new")
@router.get("/recruitment/{market_id}/edit")
def market_form(request: Request, market_id: UUID | None = None, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    authorize(member, MANAGE_MARKETS)
    market = hub.repo.market(market_id) if market_id else {}
    if market is None or market.get("archived_at"):
        raise HTTPException(404, "Recruitment market is unavailable.")
    return render(request, "recruitment/form", member, csrf=csrf(request, hub), market=market, **options())


@router.post("/recruitment")
@router.post("/recruitment/{market_id}/edit")
async def save_market(request: Request, market_id: UUID | None = None, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    authorize(member, MANAGE_MARKETS)
    validate_csrf(request, hub)
    async with request.form(max_files=0, max_fields=16) as form:
        try:
            fields = parse_market(form)
            await run_in_threadpool(hub.repo.save_market, fields, market_id)
        except FormError as exc:
            fields = {key: value for key, value in form.items() if isinstance(value, str)}
            if market_id:
                fields["id"] = str(market_id)
            return render(request, "recruitment/form", member, status=422, csrf=csrf(request, hub),
                          market=fields, error=str(exc), **options())
    return redirect("/admin/recruitment")


@router.post("/recruitment/{market_id}/archive")
def archive(request: Request, market_id: UUID, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    authorize(member, MANAGE_MARKETS)
    validate_csrf(request, hub)
    market = hub.repo.market(market_id)
    if not market or market["status"] not in ("covered", "paused", "closed"):
        raise HTTPException(409, "Only covered, paused or closed markets can be archived.")
    try:
        hub.repo.save_market({"archived_at": datetime.now(UTC).isoformat()}, market_id, archive=True)
    except FormError:
        raise HTTPException(409, "Recruitment market changed.") from None
    return redirect("/admin/recruitment")


@router.get("/content")
def content(request: Request, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    filters = search_filter(request, "content_id", "title")
    category = choice_filter(request, "category", CampaignCategory)
    if category:
        filters["campaign_category"] = f"eq.{category}"
    return render(request, "content", member, csrf=csrf(request, hub), **options(),
                  **list_page(request, hub, "hub_drafts", filters, order="created_at.desc,content_id,edition"))


def require_draft(hub, content_id, edition):
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", value) for value in (content_id, edition)):
        raise HTTPException(404, "Draft edition is unavailable.")
    draft = SupabaseDraftRepository(hub.client).load(content_id, edition)
    if draft is None:
        raise HTTPException(404, "Draft edition is unavailable.")
    return draft


def draft_metadata(hub, content_id, edition):
    return next(iter(hub.repo.list("hub_drafts", {"content_id": f"eq.{content_id}", "edition": f"eq.{edition}"}, limit=1)), {})


@router.get("/content/new")
def draft_form(request: Request, market_id: UUID | None = None, content_id: str = "", edition: str = "",
               hub: Hub = Depends(get_hub), member=Depends(current_member)):
    authorize(member, CREATE_DRAFTS)
    values = {}
    revision = None
    if content_id or edition:
        revision = require_draft(hub, content_id, edition)
        values = {"content_id": revision.content_id, "title": revision.title, "message": revision.message,
                  "category": revision.campaign_category, "scheduled_at": revision.scheduled_at.isoformat(),
                  "mode": "reuse" if revision.media else "text"}
        meta = draft_metadata(hub, content_id, edition)
        market_id = meta.get("market_id")
    if market_id:
        market = hub.repo.market(UUID(str(market_id)))
        if not market or market.get("archived_at"):
            raise HTTPException(404, "Recruitment market is unavailable.")
        values.update(market_id=str(market_id), category="country-specific-recruitment")
        if not revision:
            values.update(title=f"Recruitment: {market['country']}", content_id=f"market-{market_id}")
    return render(request, "content/form", member, csrf=csrf(request, hub), values=values, revision=revision, **options())


class VerifiedImage:
    def __init__(self, data):
        self.data = data

    def prepare(self):
        return self.data


def prepare_form(hub, values, image):
    required_limits = {"title": 200, "message": 30000}
    for key, limit in required_limits.items():
        if not values.get(key, "").strip() or len(values[key]) > limit:
            raise FormError("Provide a title and publication text within the indicated limits.")
    try:
        category = CampaignCategory(values.get("category", ""))
        market = str(UUID(values["market_id"])) if values.get("market_id") else None
    except ValueError:
        raise FormError("Select an allowed category and recruitment market.") from None
    if market and category not in (CampaignCategory.GLOBAL_RECRUITMENT, CampaignCategory.COUNTRY_SPECIFIC_RECRUITMENT):
        raise FormError("A linked market requires a recruitment campaign category.")
    mode = values.get("mode")
    source = None
    if mode == "manual" and image:
        source = ManualUpload(image[0], Path(image[1]).suffix, values.get("normalize") == "yes")
    elif mode == "template":
        source = TemplateGenerated(values.get("template", ""))
    elif mode == "reuse":
        original = require_draft(hub, values.get("content_id", ""), values.get("original_edition", ""))
        if original.media is None:
            raise FormError("The original edition has no artwork.")
        source = VerifiedImage(hub.storage.download(original.media))
    elif mode != "text":
        raise FormError("Choose a media source and supply the required image.")
    prepared = build_draft(
        content_id=values.get("content_id", ""), edition=values.get("edition", ""),
        title=values["title"], message=values["message"], campaign_category=category,
        scheduled_at=parse_schedule(values.get("scheduled_at", "")), media_source=source,
    )
    return prepared, market


@router.post("/content")
async def save_draft(request: Request, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    authorize(member, CREATE_DRAFTS)
    validate_csrf(request, hub)
    async with request.form(max_files=1, max_fields=15, max_part_size=128 * 1024) as form:
        values = {key: value for key, value in form.items() if isinstance(value, str)}
        upload = form.get("artwork")
        image = None
        if isinstance(upload, UploadFile) and upload.filename:
            if not re.fullmatch(r"[^/\\:\x00]{1,160}", upload.filename):
                raise HTTPException(422, "The image filename is invalid.")
            data = await upload.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                raise HTTPException(413, "Artwork exceeds 10 MB.")
            image = (data, upload.filename)
        try:
            prepared, market = await run_in_threadpool(prepare_form, hub, values, image)
            if member.role.value == "recruitment-manager" and prepared.draft.campaign_category not in (
                CampaignCategory.GLOBAL_RECRUITMENT, CampaignCategory.COUNTRY_SPECIFIC_RECRUITMENT,
            ):
                raise HTTPException(403, "Recruitment managers can create recruitment drafts only.")
            if values.get("action") == "preview":
                import base64

                artwork = None
                if prepared.image is not None:
                    artwork = "data:" + prepared.draft.media.content_type + ";base64," + base64.b64encode(prepared.image).decode()
                return render(request, "content/preview", member, csrf=csrf(request, hub), draft=prepared.draft,
                              artwork=artwork, temporary=True, metadata={}, **options())
            draft = await run_in_threadpool(
                persist_draft, prepared, SupabaseDraftRepository(hub.client, market_id=market), hub.storage,
            )
        except (FormError, MediaPreparationError, InvalidPublication, SupabaseError) as exc:
            if isinstance(exc, FormError):
                reason = str(exc)
            elif (reason := VALIDATION_MESSAGES.get(str(exc))) is None:
                if isinstance(exc, SupabaseError) and exc.status not in (400, 409):
                    raise
                reason = "The draft could not be saved. Check the edition and selected market."
            return render(request, "content/form", member, status=422, csrf=csrf(request, hub),
                          values=values, revision=None, error=reason, **options())
    return redirect(f"/admin/content/{draft.content_id}/{draft.edition}")


@router.get("/content/{content_id}/{edition}")
def preview(request: Request, content_id: str, edition: str, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    draft = require_draft(hub, content_id, edition)
    artwork = f"/admin/media/{content_id}/{edition}" if draft.media else None
    return render(request, "content/preview", member, csrf=csrf(request, hub), draft=draft, artwork=artwork,
                  metadata=draft_metadata(hub, content_id, edition), temporary=False, **options())


@router.get("/media/{content_id}/{edition}")
def media(content_id: str, edition: str, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    draft = require_draft(hub, content_id, edition)
    if not draft.media:
        raise HTTPException(404, "No artwork is available.")
    return Response(hub.storage.download(draft.media), media_type=draft.media.content_type)


@router.post("/content/{content_id}/{edition}/review")
def request_review(request: Request, content_id: str, edition: str, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    authorize(member, CREATE_DRAFTS)
    validate_csrf(request, hub)
    draft = require_draft(hub, content_id, edition)
    if member.role.value == "recruitment-manager" and draft.campaign_category not in (
        CampaignCategory.GLOBAL_RECRUITMENT, CampaignCategory.COUNTRY_SPECIFIC_RECRUITMENT,
    ):
        raise HTTPException(403, "Recruitment managers can submit recruitment drafts only.")
    hub.repo.request_review(draft=draft, user_id=member.user_id)
    return redirect(f"/admin/content/{content_id}/{edition}")


@router.get("/editorial")
def editorial(request: Request, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    return render(request, "editorial", member, csrf=csrf(request, hub), **options(),
                  **list_page(request, hub, "hub_drafts", order="created_at.desc,content_id,edition"))


@router.get("/history")
def history(request: Request, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    filters = {}
    for key, allowed in (("state", PUBLICATION_STATES), ("platform", ("facebook",)), ("category", CampaignCategory)):
        value = choice_filter(request, key, allowed)
        if value:
            filters["campaign_category" if key == "category" else key] = f"eq.{value}"
    filters = list(filters.items())
    for key, operator in (("from", "gte"), ("through", "lt")):
        if raw := request.query_params.get(key):
            day = parse_day(raw)
            if key == "through":
                day += timedelta(days=1)
            filters.append(("updated_at", f"{operator}.{day.isoformat()}T00:00:00Z"))
    return render(request, "history", member, csrf=csrf(request, hub), **options(),
                  **list_page(request, hub, "hub_publication_history", filters, order="updated_at.desc,publication_key"))


def parse_day(raw):
    try:
        day = date.fromisoformat(raw)
        if not 2000 <= day.year <= 2099:
            raise ValueError
        return day
    except ValueError:
        raise HTTPException(400, "Use an ISO date between 2000 and 2099.") from None


@router.get("/calendar")
def calendar(request: Request, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    day = parse_day(request.query_params.get("date", datetime.now(UTC).date().isoformat()))
    view = choice_filter(request, "view", ("month", "week")) or "month"
    zone_name = request.query_params.get("timezone", "UTC")
    try:
        if not re.fullmatch(r"[A-Za-z0-9_+/-]{1,48}", zone_name):
            raise ValueError
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError):
        raise HTTPException(400, "Select a valid IANA timezone.") from None
    if view == "week":
        start = day - timedelta(days=day.weekday())
        stop = start + timedelta(days=7)
    else:
        start = day.replace(day=1)
        stop = start + timedelta(days=monthrange(day.year, day.month)[1])
    start_utc = datetime.combine(start, datetime.min.time(), zone).astimezone(UTC)
    stop_utc = datetime.combine(stop, datetime.min.time(), zone).astimezone(UTC)
    filters = [("scheduled_at", f"gte.{start_utc.isoformat()}"), ("scheduled_at", f"lt.{stop_utc.isoformat()}")]
    result = list_page(request, hub, "hub_drafts", filters, order="scheduled_at,content_id,edition")
    for row in result["rows"]:
        row["local_time"] = datetime.fromisoformat(row["scheduled_at"]).astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")
    return render(request, "calendar", member, csrf=csrf(request, hub), day=day, zone=zone_name, view=view, **result)


def latest_runs(hub):
    return hub.repo.list("agent_runs", order="started_at.desc,id", limit=8)


@router.get("/agents")
def agents(request: Request, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    return render(request, "agents", member, csrf=csrf(request, hub), implemented=IMPLEMENTED_AGENTS,
                  planned=PLANNED_AGENTS, runs=latest_runs(hub))


@router.get("/system")
def system(request: Request, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    try:
        check_connection(hub.client)
        connection, storage = "Verified", "Verified"
    except SupabaseError:
        connection, storage = "Unavailable", "Unavailable"
    try:
        runs = latest_runs(hub)
        connection_runs = hub.repo.list("agent_runs", {"agent_name": "eq.facebook_connection"},
                                        order="started_at.desc,id", limit=1)
    except SupabaseError:
        runs, connection_runs = None, []
    facebook_result = (
        f"{label(connection_runs[0].get('state'))} · {connection_runs[0].get('started_at')}"
        if connection_runs else "Unavailable"
    )
    return render(request, "system", member, csrf=csrf(request, hub), runs=runs, checks={
        "Application": "Running", "Supabase connectivity": connection, "Expected schema": SCHEMA_VERSION,
        "Private storage": storage, "Last Facebook connection": facebook_result,
        "Dashboard publishing": "Unavailable",
        "AUTO_PUBLISH_ENABLED": "True" if os.getenv("AUTO_PUBLISH_ENABLED", "").lower() == "true" else "False",
        "DRY_RUN": "False" if os.getenv("DRY_RUN", "").lower() == "false" else "True",
    })


@router.get("/settings")
def settings(request: Request, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    authorize(member, MANAGE_SETTINGS)
    return render(request, "settings", member, csrf=csrf(request, hub))


@router.get("/{section}")
def planned(section: str, request: Request, hub: Hub = Depends(get_hub), member=Depends(current_member)):
    if section not in PLANNED:
        raise HTTPException(404, "Dashboard section is unavailable.")
    return render(request, section, member, csrf=csrf(request, hub), planned_note=PLANNED[section])
