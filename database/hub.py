"""Dashboard queries and recruitment operations."""

import json
import re
from datetime import UTC, datetime
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from database.supabase_client import SupabaseClient, SupabaseError

SPORTS = ("football", "basketball")
PRIORITIES = ("critical", "high", "medium", "low")
MARKET_STATUSES = ("planned", "active", "screening", "partially-covered", "covered", "paused", "closed")
PUBLICATION_STATES = ("claimed", "attempted", "published", "failed", "unknown", "cleared")
PAGE_SIZE = 25
# ISO 3166-1 alpha-2 officially assigned codes.
COUNTRIES = frozenset("""AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR
GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT
JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ
NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW
SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ
UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW""".split())


class FormError(ValueError):
    """Fixed user-facing validation message."""


def parse_market(form) -> dict:
    fields = {}
    for key, maximum in (
        ("country", 100), ("country_code", 2), ("region", 100), ("sport", 16),
        ("competition", 120), ("priority", 10), ("status", 24), ("campaign_reference", 100),
        ("application_url", 400), ("notes", 2000),
    ):
        value = str(form.get(key, "")).strip()
        if len(value) > maximum or "\x00" in value or (key in ("country", "region", "competition") and not value):
            raise FormError("Check required fields and field lengths.")
        fields[key] = value
    fields["country_code"] = fields["country_code"].upper()
    if fields["country_code"] not in COUNTRIES:
        raise FormError("Enter an assigned two-letter ISO country code.")
    if fields["sport"] not in SPORTS or fields["priority"] not in PRIORITIES or fields["status"] not in MARKET_STATUSES:
        raise FormError("Select an allowed sport, priority and status.")
    demand = str(form.get("reporters_needed", ""))
    if not re.fullmatch(r"[0-9]{1,5}", demand) or int(demand) > 10000:
        raise FormError("Reporter demand must be between 0 and 10,000.")
    fields["reporters_needed"] = int(demand)
    if fields["application_url"]:
        try:
            url = urlsplit(fields["application_url"])
            if url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None:
                raise ValueError
        except ValueError:
            raise FormError("Use an HTTPS application link without credentials.") from None
    return fields


class HubRepository:
    def __init__(self, client: SupabaseClient):
        self.client = client

    def list(self, table: str, filters: dict | list | None = None, *, order=None, limit=PAGE_SIZE + 1, offset=0):
        params = list(filters.items()) if isinstance(filters, dict) else list(filters or [])
        params.extend((("limit", limit), ("offset", offset)))
        if order:
            params.append(("order", order))
        rows = self.client.json("GET", f"/rest/v1/{table}?{urlencode(params)}")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise SupabaseError("invalid_hub_response")
        return rows

    def market(self, market_id: UUID):
        return next(iter(self.list("recruitment_markets", {"id": f"eq.{market_id}"}, limit=1)), None)

    def save_market(self, fields: dict, market_id: UUID | None = None, *, archive: bool = False):
        method = "POST" if market_id is None else "PATCH"
        path = "/rest/v1/recruitment_markets"
        if market_id is not None:
            path += f"?id=eq.{market_id}&archived_at=is.null"
            if archive:
                path += "&status=in.(covered,paused,closed)"
        fields = {**fields, "updated_at": datetime.now(UTC).isoformat()}
        response = self.client.request(method, path, headers={"Content-Type": "application/json", "Prefer": "return=representation"},
                                       data=json.dumps(fields).encode())
        rows = json.loads(response)
        if not rows:
            raise FormError("The market was archived or is no longer available.")
        return rows[0]

    def request_review(self, *, draft, user_id: str):
        self.client.request(
            "POST", "/rest/v1/hub_review_requests?on_conflict=content_id,edition",
            headers={"Content-Type": "application/json", "Prefer": "resolution=ignore-duplicates"},
            data=json.dumps({"content_id": draft.content_id, "edition": draft.edition,
                             "fingerprint": draft.fingerprint, "requested_by": user_id}).encode(),
        )
