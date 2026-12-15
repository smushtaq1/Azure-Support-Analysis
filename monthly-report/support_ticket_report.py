"""Monthly Azure support ticket resolution report.

Runs as an Azure Automation Python 3.10 runbook (user-assigned managed identity) or locally with Azure CLI
credentials. It lists every support ticket visible in the configured tenants, analyses how the tickets opened in
the reporting month were resolved, looks for repeat patterns against a lookback window, and writes HTML, CSV and
JSON reports (uploaded to private blob storage when running in Azure).

Standard library only, so the runbook needs no package imports.

Local example:
    python support_ticket_report.py --auth cli --period 2026-11 --out-dir .\\out --no-upload
"""
import argparse
import csv
import datetime as dt
import html
import io
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

# deploy.ps1 replaces this line with the deployed configuration.
_RAW_CONFIG = r'''{}'''

DEFAULT_CONFIG = {
    "home_tenant": "e473d3aa-de23-4825-8c89-799a719cbe9b",
    "tenants": [
        {"id": "e473d3aa-de23-4825-8c89-799a719cbe9b", "name": "Navitaire Azure Active Directory"},
        {"id": "df722068-5fa4-4ebb-9e7f-1aa5ffa6b96f", "name": "Navitaire"},
    ],
    "managed_identity_client_id": "",
    "cross_tenant_app_client_id": "",
    "storage_account": "",
    "container": "support-ticket-reports",
    "lookback_months": 12,
}

ARM = "https://management.azure.com"
SUPPORT_API = "2024-04-01"
CASE_URL = ("https://engagecenter.microsoft.com/#view/Microsoft_AzureCXP_EngageHub_Support/"
            "CaseDetailsMenu.MenuView/~/communications/case/{ticket}")
UTC = dt.timezone.utc


def load_config():
    config = dict(DEFAULT_CONFIG)
    config.update(json.loads(_RAW_CONFIG))
    return config


def log(message):
    print(time.strftime("%H:%M:%S") + " " + message, flush=True)


# ---------------------------------------------------------------------------------------------------------------
# Time handling. America/Chicago rules are implemented directly because the Automation sandbox has no tz database.
# ---------------------------------------------------------------------------------------------------------------

def parse_time(value):
    """Parse ARM timestamps ('Z' or offset, 0-7 fractional digits) into aware UTC datetimes."""
    if not value:
        return None
    m = re.match(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$", str(value).strip())
    if not m:
        return None
    day, clock, fraction, zone = m.groups()
    parsed = dt.datetime.strptime(day + "T" + clock, "%Y-%m-%dT%H:%M:%S")
    if fraction:
        parsed = parsed.replace(microsecond=int((fraction + "000000")[:6]))
    offset = dt.timedelta(0)
    if zone and zone != "Z":
        sign = -1 if zone[0] == "-" else 1
        digits = zone[1:].replace(":", "")
        offset = sign * dt.timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    return (parsed - offset).replace(tzinfo=UTC)


def _nth_sunday(year, month, n):
    first = dt.date(year, month, 1)
    return first + dt.timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def chicago_offset(moment):
    """UTC offset of America/Chicago at an aware UTC instant (US rules since 2007)."""
    year = moment.year
    start = dt.datetime.combine(_nth_sunday(year, 3, 2), dt.time(8), UTC)   # 02:00 CST
    end = dt.datetime.combine(_nth_sunday(year, 11, 1), dt.time(7), UTC)    # 02:00 CDT
    return dt.timedelta(hours=-5) if start <= moment < end else dt.timedelta(hours=-6)


def to_chicago(moment):
    return (moment + chicago_offset(moment)).replace(tzinfo=None)


def chicago_midnight_utc(day):
    naive = dt.datetime.combine(day, dt.time(0))
    for hours in (6, 5):
        candidate = (naive + dt.timedelta(hours=hours)).replace(tzinfo=UTC)
        if chicago_offset(candidate) == dt.timedelta(hours=-hours):
            return candidate
    raise ValueError("Cannot convert local midnight for " + str(day))


def add_months(day, months):
    index = day.year * 12 + day.month - 1 + months
    return dt.date(index // 12, index % 12 + 1, 1)


def reporting_period(period=None, now=None):
    """Return (label, first day, start UTC, end UTC). Default: the previous calendar month in Chicago time."""
    if period:
        first = dt.datetime.strptime(period, "%Y-%m").date()
    else:
        local_now = to_chicago(now or dt.datetime.now(UTC))
        first = add_months(dt.date(local_now.year, local_now.month, 1), -1)
    return first.strftime("%Y-%m"), first, chicago_midnight_utc(first), chicago_midnight_utc(add_months(first, 1))


# ---------------------------------------------------------------------------------------------------------------
# HTTP and authentication
# ---------------------------------------------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__("HTTP %s: %s" % (status, message))
        self.status = status


def http(method, url, headers=None, body=None, timeout=60, retries=8):
    for attempt in range(retries):
        request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            detail = error.read()[:400].decode("utf-8", "replace")
            if error.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                wait = error.headers.get("Retry-After")
                time.sleep(min(int(wait) if wait and wait.isdigit() else 2 ** attempt, 60))
                continue
            raise ApiError(error.code, detail)
        except (urllib.error.URLError, ConnectionError, socket.timeout, TimeoutError) as error:
            if attempt == retries - 1:
                raise ApiError("network", str(error))
            time.sleep(min(2 ** attempt, 30))
    raise ApiError("network", "retries exhausted")


class Credentials:
    """Tokens from the Automation managed identity (cross-tenant via federated app) or from Azure CLI."""

    def __init__(self, mode, config):
        self.mode = mode
        self.config = config
        self.cache = {}

    def token(self, tenant, resource):
        cached = self.cache.get((tenant, resource))
        if cached and cached[1] > time.time() + 300:
            return cached[0]
        if self.mode == "cli":
            value, expires = self._cli(tenant, resource)
        elif tenant == self.config["home_tenant"]:
            value, expires = self._managed_identity(resource)
        else:
            value, expires = self._federated(tenant, resource)
        self.cache[(tenant, resource)] = (value, expires)
        return value

    def _cli(self, tenant, resource):
        result = subprocess.run(["az", "account", "get-access-token", "--tenant", tenant, "--resource", resource,
                                 "-o", "json", "--only-show-errors"], capture_output=True, text=True,
                                shell=os.name == "nt")
        if result.returncode:
            raise ApiError("auth", result.stderr.strip()[:300])
        data = json.loads(result.stdout)
        return data["accessToken"], float(data.get("expires_on") or time.time() + 1800)

    def _managed_identity(self, resource):
        endpoint, secret = os.environ.get("IDENTITY_ENDPOINT"), os.environ.get("IDENTITY_HEADER")
        if not endpoint or not secret:
            raise ApiError("auth", "No managed identity endpoint; use --auth cli when running locally.")
        query = {"resource": resource}
        if self.config.get("managed_identity_client_id"):
            query["client_id"] = self.config["managed_identity_client_id"]
        body = http("POST", endpoint, {"X-IDENTITY-HEADER": secret, "Metadata": "True",
                                       "Content-Type": "application/x-www-form-urlencoded"},
                    urllib.parse.urlencode(query).encode())
        data = json.loads(body)
        expires = data.get("expires_on")
        expires = float(expires) if expires and str(expires).isdigit() else time.time() + 1800
        return data["access_token"], expires

    def _federated(self, tenant, resource):
        client_id = self.config.get("cross_tenant_app_client_id")
        if not client_id:
            raise ApiError("auth", "No cross-tenant app registration is configured.")
        assertion = self.token(self.config["home_tenant"], "api://AzureADTokenExchange")
        form = urllib.parse.urlencode({
            "client_id": client_id, "grant_type": "client_credentials", "scope": resource.rstrip("/") + "/.default",
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": assertion}).encode()
        body = http("POST", "https://login.microsoftonline.com/%s/oauth2/v2.0/token" % tenant,
                    {"Content-Type": "application/x-www-form-urlencoded"}, form, retries=2)
        data = json.loads(body)
        return data["access_token"], time.time() + int(data.get("expires_in", 1800))


def arm_pages(credentials, tenant, url):
    items = []
    seen = set()
    while url:
        if url in seen or urllib.parse.urlsplit(url).hostname != "management.azure.com":
            raise ApiError("paging", "Unexpected next link " + url[:200])
        seen.add(url)
        headers = {"Authorization": "Bearer " + credentials.token(tenant, ARM + "/")}
        page = json.loads(http("GET", url, headers))
        items.extend(page.get("value", []))
        url = page.get("nextLink")
    return items


# ---------------------------------------------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------------------------------------------

def clean(body, limit=None):
    """HTML email to plain text, dropping quoted history (same approach as build_dataset.py)."""
    text = html.unescape(re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", body or "", flags=re.S | re.I))
    text = re.sub(r"<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    quoted = re.search(r"(\n\s*From:\s.{0,200}\n\s*Sent:|-{5,}\s*Original Message|\nOn .{5,80} wrote:)", text)
    if quoted and quoted.start() > 80:
        text = text[:quoted.start()]
    text = re.sub(r"\s+", " ", text).strip()
    text = OUTLOOK_BANNER.sub(" ", text).strip()
    return text[:limit] if limit else text


OUTLOOK_BANNER = re.compile(
    r"(Some people who received this message )?(You )?(don't|do not) often get email from \S+\.?|"
    r"N[ãa]o costuma receber e-mails de \S+\.?|Learn why this is important\.?|Saiba por que isso [ée] importante\.?|"
    r"CAUTION: This email originated from outside[^.]*\.", re.I)


def parse_resource(resource_id):
    match = re.match(r"/subscriptions/([^/]+)(?:/resourceGroups/([^/]+))?(?:/providers/(.+))?",
                     (resource_id or "").strip().rstrip("/"), re.I)
    if not match:
        return {"resource_id": "", "resource_group": "", "resource_type": "", "resource_name": "",
                "resource_subscription": ""}
    sub, group, rest = match.groups()
    rtype = name = ""
    if rest:
        parts = rest.split("/")
        rtype = parts[0] + "/" + "/".join(parts[1:][0::2])
        name = parts[-1] if len(parts) % 2 == 1 else ""
    return {"resource_id": resource_id.strip().rstrip("/").lower(), "resource_group": (group or "").lower(),
            "resource_type": rtype.lower(), "resource_name": name, "resource_subscription": sub.lower()}


def normalize(raw, subscription, tenant_name):
    p = raw.get("properties", {})
    resource = parse_resource((p.get("technicalTicketDetails") or {}).get("resourceId"))
    ticket = {
        "id": str(p.get("supportTicketId") or raw.get("name")), "arm_id": raw.get("id", ""),
        "title": " ".join(str(p.get("title") or "").split()), "description": clean(p.get("description"), 1500),
        "severity": p.get("severity") or "", "status": p.get("status") or "",
        "created": parse_time(p.get("createdDate")), "modified": parse_time(p.get("modifiedDate")),
        "problem_start": parse_time(p.get("problemStartTime")),
        "service": p.get("serviceDisplayName") or "", "problem": p.get("problemClassificationDisplayName") or "",
        "subscription_id": subscription["id"], "subscription": subscription["name"], "tenant": tenant_name,
        "engineer": (p.get("supportEngineer") or {}).get("emailAddress") or "",
        "is_quota": bool(p.get("quotaTicketDetails")) or "quota" in (p.get("serviceDisplayName") or "").lower(),
    }
    ticket.update(resource)
    return ticket


def collect(credentials, config):
    tickets, coverage = [], []
    for tenant in config["tenants"]:
        try:
            subscriptions = arm_pages(credentials, tenant["id"], ARM + "/subscriptions?api-version=2022-12-01")
        except ApiError as error:
            coverage.append({"tenant": tenant["name"], "subscription": "(tenant)", "status": "Not accessible",
                             "tickets": 0, "detail": str(error)[:240]})
            log("Tenant %s not accessible: %s" % (tenant["name"], error))
            continue
        subscriptions = [s for s in subscriptions if s.get("state") in ("Enabled", "Warned", "PastDue")]
        if not subscriptions:
            coverage.append({"tenant": tenant["name"], "subscription": "(tenant)", "status": "No subscriptions",
                             "tickets": 0, "detail": "The job identity has no subscription access in this tenant."})
        log("Tenant %s: %d subscriptions" % (tenant["name"], len(subscriptions)))

        def fetch(subscription):
            sub = {"id": subscription["subscriptionId"].lower(), "name": subscription.get("displayName", "")}
            url = "%s/subscriptions/%s/providers/Microsoft.Support/supportTickets?api-version=%s" % (
                ARM, sub["id"], SUPPORT_API)
            try:
                return sub, arm_pages(credentials, tenant["id"], url), None
            except ApiError as error:
                return sub, [], error

        with ThreadPoolExecutor(6) as pool:
            for sub, raw, error in pool.map(fetch, subscriptions):
                coverage.append({"tenant": tenant["name"], "subscription": sub["name"],
                                 "status": "Error" if error else "Scanned", "tickets": len(raw),
                                 "detail": str(error)[:240] if error else ""})
                for item in raw:
                    ticket = normalize(item, sub, tenant["name"])
                    ticket["tenant_id"] = tenant["id"]
                    tickets.append(ticket)
    unique = {}
    for ticket in tickets:
        unique.setdefault(ticket["id"], ticket)
    return list(unique.values()), coverage


def fetch_communications(credentials, tickets):
    def fetch(ticket):
        url = "%s%s/communications?api-version=%s" % (ARM, ticket["arm_id"], SUPPORT_API)
        try:
            return ticket, arm_pages(credentials, ticket["tenant_id"], url), None
        except ApiError as error:
            return ticket, [], error

    with ThreadPoolExecutor(8) as pool:
        for ticket, raw, error in pool.map(fetch, tickets):
            ticket["comms_error"] = str(error)[:200] if error else ""
            messages = []
            for item in raw:
                p = item.get("properties", {})
                messages.append({"created": parse_time(p.get("createdDate")), "sender": (p.get("sender") or "").lower(),
                                 "direction": p.get("communicationDirection") or "",
                                 "text": clean(p.get("body"), 6000)})
            ticket["messages"] = sorted(messages, key=lambda m: m["created"] or dt.datetime.min.replace(tzinfo=UTC))


# ---------------------------------------------------------------------------------------------------------------
# Resolution analysis
# ---------------------------------------------------------------------------------------------------------------

OPEN = "Open - not yet resolved"
DUPLICATE = "Duplicate or transferred"
NO_RESPONSE = "Closed - no customer response"
QUOTA_OK = "Quota or capacity request fulfilled"
QUOTA_DENIED = "Quota or capacity denied or deferred"
RCA_PLATFORM = "Root cause: Azure platform"
RCA_CUSTOMER = "Root cause: customer side, configuration or by design"
RCA_MIXED = "Root cause stated, attribution unclear"
WORKAROUND = "Workaround provided"
MS_FIX = "Fixed or mitigated by Microsoft, no RCA"
GUIDANCE = "Guidance or information provided"
RESOLVED = "Resolved, cause not stated"
CHANGE = "Planned change or standby support"
NO_EVIDENCE = "Insufficient evidence in case messages"
CATEGORIES = (RCA_PLATFORM, MS_FIX, RCA_MIXED, RCA_CUSTOMER, WORKAROUND, GUIDANCE, QUOTA_OK, QUOTA_DENIED, RESOLVED,
              CHANGE, NO_RESPONSE, DUPLICATE, NO_EVIDENCE, OPEN)
NEEDS_FOLLOW_UP = {RCA_PLATFORM, MS_FIX, RCA_MIXED, QUOTA_DENIED, NO_EVIDENCE, OPEN}

RX = {k: re.compile(v, re.I) for k, v in {
    "duplicate": r"\bduplicate (case|ticket|request)|(marked|closed) as (a )?duplicate|merged (into|with) (case|ticket)|"
                 r"(transferred|moved) to (another|a new|the correct) (case|ticket|queue|team)|"
                 r"continue (working|tracking) (on|in|under) (case|ticket|the other)",
    "no_response": r"(have not|haven't|did not|didn't|not) (yet )?(heard|received) (back|a response|any response|from you)|"
                   r"no response from you|unable to (reach|contact) you|without (a )?response|"
                   r"(archiv|clos)(e|ed|ing) (this|the|your) (case|ticket|request) (due to|as there|since there|because) "
                   r"(no|lack|we have not)",
    "quota_ok": r"(quota|limit)s? (increase )?(request )?(has|have) been (approved|increased|completed|fulfilled)|"
                r"(approved|increased|completed) (the|your) (quota|limit)|new (quota|limit) (is|has been)|"
                r"quota increase (was|is) (successful|completed|approved)",
    "quota_denied": r"(unable|not able|cannot|can't) (to )?(approve|fulfil|fulfill|increase|grant)|"
                    r"capacity (constraint|restriction|is (not available|limited))|backlog|"
                    r"(request|quota) (has been|was) (rejected|denied|declined)|not (currently )?available in (this|the) region",
    "rca": r"root[- ]cause|\bRCA\b|caused by|(was|is|were) due to|due to (a|an|the)\b|attributed to|triggered by|"
           r"resulted from|the cause (of|was)|cause (has been|was) identified|post[- ]incident review|\bPIR\b",
    "platform": r"host (node|machine|server|os|update|maintenance|failure|fault|issue|reboot)|physical (host|server|node)|"
                r"underlying (host|hardware|infrastructure|platform|node)|node (fault|failure|issue|crash)|"
                r"hardware (failure|fault|issue|error)|azure (platform|infrastructure|backend|side)|"
                r"platform (issue|event|incident|maintenance|update|fault|problem|initiated|side)|back[- ]?end (issue|service|team|fault)|"
                r"live migration|service (health )?(incident|outage|issue)|\boutage\b|regression|known issue|\bbug\b|"
                r"product (group|team) (identified|confirmed|fixed|deployed)|hotfix|"
                r"fix (has been|was|is being) (deployed|rolled|applied)|storage (cluster|stamp|scale unit|backend|outage)|"
                r"\bfabric\b|top[- ]of[- ]rack|\bToR\b|software[- ]defined network|\bSDN\b|firmware|"
                r"(moved|redeployed|healed|migrated) (to|onto) a healthy|unplanned maintenance|microsoft[- ]side",
    "platform_negated": r"(no|not an?|did not find any|didn't find any|without any) (azure |known )?(platform|host|backend|"
                        r"infrastructure|service)[- ]?(side )?(issue|issues|fault|problem|problems|event|events|outage)|"
                        r"(platform|host|backend|infrastructure) (was|is|were) (healthy|working as expected)|"
                        r"not (caused by|related to) (the )?(azure )?(platform|host|infrastructure)",
    "customer": r"misconfigur|configuration (issue|error|change|mismatch|problem)|incorrect(ly)? (configured|configuration)|"
                r"\bNSG\b|network security group|firewall (rule|policy)|route table|\bUDR\b|"
                r"(expired|expiring) (certificate|cert|secret|credential)|certificate (expired|expiry|renewal)|"
                r"(application|app) (issue|code|side|level|layer)|guest (os|operating system)|inside the (vm|guest)|"
                r"within the (vm|guest)|customer[- ](side|managed|initiated|change|configuration|application)|"
                r"your (application|configuration|change|code|script)|third[- ]party|antivirus|by design|"
                r"expected behaviou?r|as designed|working as (designed|expected)|not supported|unsupported|"
                r"(exceeded|reached) the (quota|limit|iops|throughput)|disk throttl|iops (limit|throttl)|"
                r"sizing|undersized|resource exhaustion|high (cpu|memory) (usage|utili[sz]ation)",
    "workaround": r"\bworkaround|work[- ]around|temporary (fix|solution|mitigation)|in the meantime",
    "ms_fix": r"(we|engineering|product (group|team)|\bPG\b|microsoft|our team) (have |has )?(mitigated|fixed|"
              r"deployed a fix|rolled out a fix|resolved the (issue|problem))|fix (has been|was) (deployed|rolled out|applied)|"
              r"hotfix|mitigation (has been|was) (applied|completed)|issue (has been|was) mitigated",
    "guidance": r"documentation|learn\.microsoft\.com|docs\.microsoft\.com|best practice|recommend|how to|please refer|"
                r"guidance|advis|you (can|could|may) (use|configure|enable)|steps (to|below)",
    "resolved": r"(issue|problem|case|request) (is|has been|was|seems to be|appears to be) (resolved|fixed|mitigated|addressed)|"
                r"(resolved|fixed) (the|your) (issue|problem)|no longer (occur|happen|see|experienc)|working (fine|now|again)|"
                r"agreed to close|ok(ay)? to close|you (can|may) close|confirmed (the issue|it) (is|was) resolved|"
                r"glad (to hear|that)|(following|with|per) your confirmation|thanks for (the|your) confirmation|"
                r"no further (assistance|action|help) (is )?(required|needed)|(go ahead and|proceed with|will be) "
                r"(temp(orarily)? )?(clos|archiv)\w* (the|this|support)|(reopen|re-open) (it|the case) if",
}.items()}

SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")
BOILERPLATE = re.compile(r"customer satisfaction|survey|unsubscribe|privacy statement|this email|"
                         r"please do not reply|working hours|regards|sincerely|thank you for (contacting|choosing)|"
                         r"hope (you are|you're|this email|all is)|^(hello|hi|dear|good (morning|afternoon|evening))\b|"
                         r"view your request online|successfully submitted|manager.s email|feedback|my name is|"
                         r"\+\d[\d\s()-]{7,}", re.I)
CHANGE_SUPPORT = re.compile(r"\bCHG\d{4,}|standby support|support (required|needed|requested) (during|for)|"
                            r"planned (change|maintenance|activity|upgrade|migration)|(during|for) (the )?(planned )?"
                            r"(change|upgrade|migration|maintenance) (window|activity)", re.I)


def is_microsoft(message):
    sender = message["sender"]
    if "@" in sender:
        return sender.split("@")[-1].endswith("microsoft.com")
    return message["direction"].lower() == "outbound"


def sentences(text):
    return [s.strip() for s in SENTENCE.split(text or "") if 25 <= len(s.strip()) <= 600
            and not BOILERPLATE.search(s)]


def shorten(text, limit=360):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rsplit(" ", 1)[0] + "..."


def attribution_scores(rca_sentences):
    platform = customer = 0
    for sentence in rca_sentences:
        if RX["platform_negated"].search(sentence):
            customer += 1
            continue
        platform += len(RX["platform"].findall(sentence))
        customer += len(RX["customer"].findall(sentence))
    return platform, customer


def analyse(ticket):
    """Classify how the ticket was resolved, with the deciding Microsoft sentences as evidence."""
    messages = ticket.get("messages", [])
    microsoft = [m for m in messages if is_microsoft(m)]
    customer = [m for m in messages if not is_microsoft(m)]
    latest_first = [m["text"] for m in reversed(microsoft)]
    recent = " ".join(latest_first[:3])
    all_ms = " ".join(latest_first)
    ms_sentences = [s for text in latest_first for s in sentences(text)]
    rca_sentences = [s for s in ms_sentences if RX["rca"].search(s)]
    platform, customer_score = attribution_scores(rca_sentences)
    customer_text = " ".join(m["text"] for m in customer[-2:])

    def first(pattern_key, pool=ms_sentences):
        return [s for s in pool if RX[pattern_key].search(s)][:2]

    evidence = []
    if ticket["status"].lower() != "closed":
        category = OPEN
        evidence = first("rca") or first("workaround") or ms_sentences[:1]
    elif not microsoft:
        category, evidence = NO_EVIDENCE, []
    elif RX["duplicate"].search(recent):
        category, evidence = DUPLICATE, first("duplicate")
    elif ticket["is_quota"] and RX["quota_denied"].search(all_ms):
        category, evidence = QUOTA_DENIED, first("quota_denied")
    elif ticket["is_quota"] and RX["quota_ok"].search(all_ms):
        category, evidence = QUOTA_OK, first("quota_ok")
    elif ticket["is_quota"] and not RX["no_response"].search(all_ms):
        category = QUOTA_OK
        evidence = ["Quota request closed with no denial or capacity constraint in Microsoft's messages "
                    "(typically auto-approved)."]
    elif rca_sentences and (platform or customer_score):
        if platform > customer_score:
            category = RCA_PLATFORM
        elif customer_score > platform:
            category = RCA_CUSTOMER
        else:
            category = RCA_MIXED
        evidence = rca_sentences[:2]
    elif CHANGE_SUPPORT.search(ticket.get("title", "")):
        category = CHANGE
        evidence = [s for s in ms_sentences if re.search(r"complet|success|went well|no issues", s, re.I)][:1]
    elif RX["no_response"].search(latest_first[0]):
        category, evidence = NO_RESPONSE, first("no_response")
    elif RX["workaround"].search(recent):
        category, evidence = WORKAROUND, first("workaround")
    elif RX["ms_fix"].search(all_ms):
        category, evidence = MS_FIX, first("ms_fix")
    elif RX["resolved"].search(recent) or RX["resolved"].search(customer_text):
        category = RESOLVED
        evidence = first("resolved") or [s for s in sentences(customer_text) if RX["resolved"].search(s)][:1]
    elif RX["guidance"].search(recent):
        category, evidence = GUIDANCE, first("guidance")
    else:
        category, evidence = NO_EVIDENCE, ms_sentences[:1]

    first_ms = next((m["created"] for m in microsoft if m["created"]), None)
    response_hours = None
    if first_ms and ticket["created"] and first_ms >= ticket["created"]:
        response_hours = (first_ms - ticket["created"]).total_seconds() / 3600
    ticket.update(
        resolution=category, evidence=" | ".join(shorten(s) for s in evidence),
        rca_stated=bool(rca_sentences), platform_signal=platform > 0,
        ms_messages=len(microsoft), customer_messages=len(customer), first_ms_hours=response_hours,
        follow_up=category in NEEDS_FOLLOW_UP)
    return ticket


# ---------------------------------------------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------------------------------------------

STOP = set("a an and are as at be by can cannot for from has have in into is issue issues it not of on or our the "
           "to unable vm vms with azure error errors failed failing failure request problem we after while when "
           "getting during please need help support".split())


def title_tokens(title):
    words = re.findall(r"[a-z][a-z0-9+#.-]{2,}", (title or "").lower())
    return {w.strip(".-") for w in words if w.strip(".-") not in STOP and not re.search(r"\d{3,}", w)}


def similar_title_clusters(history, period_ids, threshold=0.5):
    tokens = {t["id"]: title_tokens(t["title"]) for t in history}
    parent = {t["id"]: t["id"] for t in history}

    def root(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    ids = [t["id"] for t in history if len(tokens[t["id"]]) >= 2]
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            if a not in period_ids and b not in period_ids:
                continue
            union = tokens[a] | tokens[b]
            if union and len(tokens[a] & tokens[b]) / len(union) >= threshold:
                parent[root(a)] = root(b)
    groups = defaultdict(list)
    for t in history:
        groups[root(t["id"])].append(t)
    return [sorted(g, key=lambda t: t["created"]) for g in groups.values()
            if len(g) >= 2 and any(t["id"] in period_ids for t in g)]


def repeat_groups(history, period_ids, key, minimum=2):
    groups = defaultdict(list)
    for ticket in history:
        value = key(ticket)
        if value:
            groups[value].append(ticket)
    rows = []
    for value, items in groups.items():
        in_period = [t for t in items if t["id"] in period_ids]
        if in_period and len(items) >= minimum:
            rows.append((value, sorted(items, key=lambda t: t["created"]), in_period))
    return sorted(rows, key=lambda r: (-len(r[2]), -len(r[1]), str(r[0])))


def build_patterns(period, history):
    ids = {t["id"] for t in period}
    return {
        "resource": repeat_groups(history, ids, lambda t: t["resource_id"]),
        "resource_group": repeat_groups(history, ids, lambda t: (t["resource_subscription"], t["resource_group"])
                                        if t["resource_group"] else None),
        "subscription": repeat_groups(history, ids, lambda t: t["subscription"] or t["subscription_id"]),
        "issue_type": repeat_groups(history, ids, lambda t: (t["service"], t["problem"]) if t["service"] else None),
        "similar": sorted(similar_title_clusters(history, ids), key=lambda g: -len(g)),
    }


# ---------------------------------------------------------------------------------------------------------------
# Report rendering
# ---------------------------------------------------------------------------------------------------------------

def e(value):
    return html.escape("" if value is None else str(value))


def link(ticket_id):
    return '<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>' % (e(CASE_URL.format(ticket=ticket_id)),
                                                                              e(ticket_id))


def day(moment):
    return to_chicago(moment).strftime("%Y-%m-%d") if moment else ""


def median(values):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2


def fmt_hours(hours):
    if hours is None:
        return "n/a"
    return "%.1f h" % hours if hours < 48 else "%.1f days" % (hours / 24)


def table(headers, rows, label):
    head = "".join("<th scope=\"col\">%s</th>" % e(h) for h in headers)
    body = "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % cell for cell in row) for row in rows)
    if not rows:
        body = "<tr><td colspan=\"%d\" class=\"muted\">None found.</td></tr>" % len(headers)
    return ('<div class="table"><table aria-label="%s"><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>'
            % (e(label), head, body))


def ticket_list(items, period_ids):
    return ", ".join(("<strong>%s</strong>" if t["id"] in period_ids else "%s") % link(t["id"]) for t in items)


def resolution_mix(tickets):
    counts = Counter(t["resolution"] for t in tickets)
    return ", ".join("%s %d" % (e(c), counts[c]) for c in CATEGORIES if counts[c]) or "n/a"


def render(report):
    period, history, carry, patterns = report["period"], report["history"], report["carry"], report["patterns"]
    ids = {t["id"] for t in period}
    label = report["label"]
    total = len(period)
    open_now = [t for t in period if t["resolution"] == OPEN]
    closed = [t for t in period if t["resolution"] != OPEN]
    counts = Counter(t["resolution"] for t in period)
    rca = sum(t["rca_stated"] for t in closed)
    gaps = [c for c in report["coverage"] if c["status"] != "Scanned"]
    by_month = Counter(to_chicago(t["created"]).strftime("%Y-%m") for t in history if t["created"])
    months = sorted(by_month)
    month_avg = (sum(by_month[m] for m in months if m != label) / max(1, len([m for m in months if m != label])))

    kpis = [
        (total, "tickets opened in %s" % label),
        (len(open_now), "still open at report time"),
        ("%d of %d" % (rca, len(closed)) if closed else "0", "closed tickets with a stated root cause"),
        (counts[RCA_PLATFORM] + counts[MS_FIX], "attributed to or fixed by Azure / Microsoft"),
        (fmt_hours(median([t["first_ms_hours"] for t in period])), "median time to first Microsoft message"),
        (len(patterns["resource"]), "resources with repeat tickets"),
    ]
    kpi_html = "".join('<div class="kpi"><strong>%s</strong>%s</div>' % (e(v), e(k)) for v, k in kpis)

    findings = []
    if total:
        findings.append("%d tickets were opened in %s against a monthly average of %.1f over the lookback window."
                        % (total, label, month_avg))
    top_issue = patterns["issue_type"][:1]
    if top_issue:
        (service, problem), items, inside = top_issue[0]
        findings.append("Most repeated issue type: %s / %s (%d this month, %d in the lookback window)."
                        % (service, problem or "unclassified", len(inside), len(items)))
    if patterns["resource"]:
        value, items, inside = patterns["resource"][0]
        findings.append("Most repeated resource: %s (%d tickets in the lookback window, %d this month)."
                        % (items[0]["resource_name"] or value, len(items), len(inside)))
    if closed:
        findings.append("%d of %d closed tickets (%.0f%%) have no root cause stated in Microsoft's messages."
                        % (len(closed) - rca, len(closed), 100.0 * (len(closed) - rca) / len(closed)))
    if counts[RCA_PLATFORM] + counts[MS_FIX]:
        findings.append("%d tickets point to an Azure platform cause or a Microsoft-side fix; review them with the "
                        "Microsoft account team." % (counts[RCA_PLATFORM] + counts[MS_FIX]))
    if gaps:
        findings.append("Coverage is incomplete: %d tenant or subscription scans failed or were not accessible "
                        "(see Coverage)." % len(gaps))

    resolution_rows = []
    for category in CATEGORIES:
        items = [t for t in period if t["resolution"] == category]
        if items:
            resolution_rows.append((e(category), str(len(items)), "%.0f%%" % (100.0 * len(items) / total),
                                    ", ".join(link(t["id"]) for t in items)))

    service_rows = []
    for service, items in sorted(((s, [t for t in period if t["service"] == s]) for s in {t["service"] for t in period}),
                                 key=lambda x: -len(x[1])):
        service_rows.append((e(service or "(none)"), str(len(items)),
                             str(sum(t["rca_stated"] for t in items if t["resolution"] != OPEN)),
                             resolution_mix(items)))

    def group_rows(rows, describe):
        out = []
        for value, items, inside in rows:
            out.append(describe(value, items) + (str(len(inside)), str(len(items)), ticket_list(items, ids),
                                                 resolution_mix([t for t in items if "resolution" in t])))
        return out

    resource_rows = group_rows(patterns["resource"], lambda v, items: (
        e(items[0]["resource_name"] or v), e(items[0]["resource_type"]), e(items[0]["resource_group"]),
        e(items[0]["subscription"])))
    group_rows_html = group_rows(patterns["resource_group"], lambda v, items: (e(v[1]), e(items[0]["subscription"])))
    sub_rows = group_rows(patterns["subscription"], lambda v, items: (e(v), e(items[0]["tenant"])))
    issue_rows = group_rows(patterns["issue_type"], lambda v, items: (e(v[0]), e(v[1] or "(unclassified)")))
    similar_rows = []
    for items in patterns["similar"]:
        inside = [t for t in items if t["id"] in ids]
        similar_rows.append((e(items[-1]["title"]), str(len(inside)), str(len(items)),
                             str(len({t["resource_id"] for t in items if t["resource_id"]})), ticket_list(items, ids)))

    detail_rows = []
    for t in sorted(period, key=lambda t: t["created"]):
        detail_rows.append((link(t["id"]), e(day(t["created"])), e(t["severity"]), e(t["status"]),
                            e(t["subscription"]), e(t["resource_group"]), e(t["resource_name"]),
                            e(t["service"]) + '<br><span class="muted">' + e(t["problem"]) + "</span>",
                            e(t["title"]), "<strong>" + e(t["resolution"]) + "</strong><br>" + e(t["evidence"])
                            + (('<br><span class="warn">Messages unavailable: %s</span>' % e(t["comms_error"]))
                               if t.get("comms_error") else "")))

    open_rows = []
    for t in sorted([t for t in period + carry if t["resolution"] == OPEN], key=lambda t: t["created"]):
        age = (report["generated"] - t["created"]).days if t["created"] else ""
        open_rows.append((link(t["id"]), e(day(t["created"])), str(age), e(t["severity"]), e(t["subscription"]),
                          e(t["service"]), e(t["title"]), e(t["evidence"])))

    carry_rows = []
    for t in sorted(carry, key=lambda t: t["created"]):
        carry_rows.append((link(t["id"]), e(day(t["created"])), e(day(t["modified"])), e(t["status"]),
                           e(t["subscription"]), e(t["title"]),
                           "<strong>" + e(t["resolution"]) + "</strong><br>" + e(t["evidence"])))

    coverage_rows = [(e(c["tenant"]), e(c["subscription"]), e(c["status"]), str(c["tickets"]), e(c["detail"]))
                     for c in sorted(report["coverage"], key=lambda c: (c["status"] == "Scanned", c["tenant"],
                                                                         c["subscription"]))]
    trend_rows = [(e(m), str(by_month[m])) for m in months]

    sections = [
        ("summary", "Summary", "<ul>%s</ul>" % "".join("<li>%s</li>" % e(f) for f in findings)),
        ("resolution", "Resolution analysis",
         '<p class="muted">Each closed ticket is classified from Microsoft\'s case messages using keyword rules. '
         "The evidence column quotes the deciding sentence. Treat the classification as a triage aid and confirm "
         "it in the case before escalating.</p>"
         + table(("Resolution", "Tickets", "Share", "Tickets"), resolution_rows, "Resolution categories")
         + "<h3>By service</h3>"
         + table(("Service", "Tickets", "Closed with root cause", "Resolution mix"), service_rows, "By service")),
        ("patterns", "Repeat patterns",
         '<p class="muted">Each table lists groups with at least one ticket opened this month and at least two tickets '
         "in the %d-month lookback window. Bold ticket numbers were opened this month.</p>" % report["lookback"]
         + "<h3>Same resource</h3>"
         + table(("Resource", "Type", "Resource group", "Subscription", "This month", "Lookback", "Tickets",
                  "Resolution mix"), resource_rows, "Same resource")
         + "<h3>Same resource group</h3>"
         + table(("Resource group", "Subscription", "This month", "Lookback", "Tickets", "Resolution mix"),
                 group_rows_html, "Same resource group")
         + "<h3>Same subscription</h3>"
         + table(("Subscription", "Tenant", "This month", "Lookback", "Tickets", "Resolution mix"), sub_rows,
                 "Same subscription")
         + "<h3>Same issue type (Azure service and problem classification)</h3>"
         + table(("Service", "Problem classification", "This month", "Lookback", "Tickets", "Resolution mix"),
                 issue_rows, "Same issue type")
         + "<h3>Similar ticket titles</h3>"
         + table(("Latest title", "This month", "Lookback", "Distinct resources", "Tickets"), similar_rows,
                 "Similar titles")),
        ("open", "Open tickets",
         table(("Ticket", "Opened", "Age (days)", "Severity", "Subscription", "Service", "Title", "Latest Microsoft note"),
               open_rows, "Open tickets")),
        ("carry", "Earlier tickets updated this month",
         '<p class="muted">Tickets opened before %s that were still open or were updated during the month.</p>' % e(label)
         + table(("Ticket", "Opened", "Last updated", "Status", "Subscription", "Title", "Resolution"), carry_rows,
                 "Carry-over tickets")),
        ("details", "Ticket details",
         table(("Ticket", "Opened", "Severity", "Status", "Subscription", "Resource group", "Resource", "Service",
                "Title", "Resolution and evidence"), detail_rows, "Ticket details")),
        ("trend", "Monthly ticket volume", table(("Month opened", "Tickets"), trend_rows, "Monthly trend")),
        ("coverage", "Coverage",
         "<p>%d tickets were visible across %d scanned subscriptions. Tickets in subscriptions the job identity cannot "
         "read, or raised in Services Hub without an Azure subscription, are not included.</p>"
         % (report["visible"], sum(c["status"] == "Scanned" for c in report["coverage"]))
         + table(("Tenant", "Subscription", "Status", "Tickets", "Detail"), coverage_rows, "Coverage")),
        ("method", "Method and caveats",
         "<ul><li>Reporting month uses America/Chicago dates. Tickets are grouped by creation date.</li>"
         "<li>Closed tickets have no closure date in the Support API; age uses the last modified time.</li>"
         "<li>Messages are classified from Microsoft senders only. Quoted email history is removed first.</li>"
         "<li>Time to first Microsoft message can include automated acknowledgements.</li>"
         "<li>Ticket counts are not outage counts. Repeats on one resource can be follow-ups or duplicates.</li></ul>"),
    ]
    nav = "".join('<a href="#%s">%s</a>' % (key, e(title)) for key, title, _ in sections)
    body = "".join('<section id="%s"><h2>%s</h2>%s</section>' % (key, e(title), content)
                   for key, title, content in sections)
    warning = ('<section class="note"><strong>Coverage incomplete.</strong> %d scans failed or were not accessible. '
               'See <a href="#coverage">Coverage</a>.</section>' % len(gaps)) if gaps else ""
    return TEMPLATE % {
        "label": e(label), "generated": e(to_chicago(report["generated"]).strftime("%Y-%m-%d %H:%M") + " CT"),
        "nav": nav, "kpis": kpi_html, "warning": warning, "body": body}


TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Azure Support Ticket Resolution Report %(label)s</title>
<style>
* { box-sizing: border-box } body { margin: 0; background: #f4f6f9; color: #17283b; font: 15px/1.5 "Segoe UI", Arial, sans-serif }
header { background: #0a2540; color: #fff; padding: 1.6rem max(1.25rem, calc((100%% - 80rem)/2)) }
header h1 { margin: .1em 0; font-size: 2rem } header p { margin: .3rem 0; color: #d3e2f1 }
nav { display: flex; flex-wrap: wrap; gap: .4rem 1rem; margin-top: .8rem } nav a { color: #ffda84 }
main { max-width: 82rem; margin: auto; padding: 1.2rem 1.25rem 3rem } a { color: #0a59a3 }
section { background: #fff; border-radius: .6rem; padding: 1rem 1.15rem; margin-bottom: 1rem; box-shadow: 0 1px 3px #17283b17 }
.note { background: #fff3d4; border: 1px solid #e6ca82 } .warn { color: #9a3412 } .muted { color: #46596f; font-size: .9rem }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(12rem, 1fr)); gap: .8rem; margin-bottom: 1rem }
.kpi { background: #fff; border-left: .3rem solid #1e69b4; border-radius: .6rem; padding: .8rem 1rem; box-shadow: 0 1px 3px #17283b17 }
.kpi strong { display: block; font-size: 1.6rem } h2 { margin: 0 0 .4rem; font-size: 1.3rem } h3 { font-size: 1.02rem; margin: 1rem 0 .3rem }
.table { overflow-x: auto } table { width: 100%%; border-collapse: collapse; font-size: .9rem }
th, td { padding: .4rem .5rem; border-bottom: 1px solid #dfe6ef; text-align: left; vertical-align: top } thead { background: #edf3fa }
@media print { nav { display: none } section, .kpi { box-shadow: none; border: 1px solid #aaa } }
</style></head><body>
<header><p>Navitaire Azure support &middot; Internal</p><h1>Support Ticket Resolution Report</h1>
<p>Tickets opened in %(label)s &middot; Generated %(generated)s</p><nav aria-label="Sections">%(nav)s</nav></header>
<main>%(warning)s<div class="grid" aria-label="Key figures">%(kpis)s</div>%(body)s</main></body></html>
"""

CSV_FIELDS = ("id", "tenant", "subscription", "subscription_id", "resource_group", "resource_name", "resource_type",
              "resource_id", "service", "problem", "severity", "status", "created", "modified", "title", "resolution",
              "rca_stated", "platform_signal", "follow_up", "evidence", "first_ms_hours", "ms_messages",
              "customer_messages", "engineer", "comms_error", "scope")


def to_csv(tickets):
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS, extrasaction="ignore")
    writer.writeheader()
    for ticket in tickets:
        row = dict(ticket)
        for key in ("created", "modified"):
            row[key] = ticket[key].isoformat() if ticket.get(key) else ""
        if row.get("first_ms_hours") is not None:
            row["first_ms_hours"] = "%.2f" % row["first_ms_hours"]
        writer.writerow(row)
    return "\ufeff" + buffer.getvalue()


def to_json(report):
    def plain(ticket):
        out = {k: ticket.get(k) for k in CSV_FIELDS}
        out.update({k: ticket[k].isoformat() for k in ("created", "modified") if ticket.get(k)})
        return out

    return json.dumps({
        "period": report["label"], "generated": report["generated"].isoformat(), "lookback_months": report["lookback"],
        "visible_tickets": report["visible"], "coverage": report["coverage"],
        "tickets": [plain(t) for t in report["period"] + report["carry"]],
        "patterns": {name: [{"key": str(value), "tickets": [t["id"] for t in items],
                             "this_month": [t["id"] for t in inside]} for value, items, inside in report["patterns"][name]]
                     for name in ("resource", "resource_group", "subscription", "issue_type")},
    }, indent=1)


def upload(credentials, config, name, content, content_type):
    url = "https://%s.blob.core.windows.net/%s/%s" % (config["storage_account"], config["container"],
                                                      urllib.parse.quote(name))
    headers = {"Authorization": "Bearer " + credentials.token(config["home_tenant"], "https://storage.azure.com/"),
               "x-ms-version": "2023-11-03", "x-ms-blob-type": "BlockBlob",
               "x-ms-blob-content-type": content_type, "Content-Type": content_type}
    http("PUT", url, headers, content.encode("utf-8"), timeout=120)
    log("Uploaded " + name)


# ---------------------------------------------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------------------------------------------

def run(args, config):
    credentials = Credentials(args.auth, config)
    label, first_day, start, end = reporting_period(args.period)
    log("Reporting month %s (%s to %s UTC)" % (label, start.isoformat(), end.isoformat()))
    tickets, coverage = collect(credentials, config)
    if not any(c["status"] == "Scanned" for c in coverage):
        raise RuntimeError("No subscription could be scanned: " + json.dumps(coverage)[:800])
    lookback_start = chicago_midnight_utc(add_months(first_day, -config["lookback_months"]))
    period = [t for t in tickets if t["created"] and start <= t["created"] < end]
    carry = [t for t in tickets if t["created"] and t["created"] < start and
             (t["status"].lower() != "closed" or (t["modified"] and start <= t["modified"] < end))]
    history = [t for t in tickets if t["created"] and lookback_start <= t["created"] < end]
    log("%d tickets visible; %d opened in %s; %d carried over" % (len(tickets), len(period), label, len(carry)))
    fetch_communications(credentials, period + carry)
    for ticket in period + carry:
        analyse(ticket)
        ticket["scope"] = "opened this month" if ticket in period else "earlier ticket updated"
    now = dt.datetime.now(UTC)
    report = {"label": label, "period": period, "carry": carry, "history": history, "coverage": coverage,
              "patterns": build_patterns(period, history), "generated": now, "lookback": config["lookback_months"],
              "visible": len(tickets)}
    outputs = {
        "Azure-Support-Ticket-Report-%s.html" % label: (render(report), "text/html; charset=utf-8"),
        "Azure-Support-Ticket-Report-%s.csv" % label: (to_csv(period + carry), "text/csv; charset=utf-8"),
        "Azure-Support-Ticket-Report-%s.json" % label: (to_json(report), "application/json"),
    }
    if args.out_dir:
        os.makedirs(args.out_dir, exist_ok=True)
        for name, (content, _) in outputs.items():
            with open(os.path.join(args.out_dir, name), "w", encoding="utf-8", newline="") as stream:
                stream.write(content)
            log("Wrote " + os.path.join(args.out_dir, name))
    if not args.no_upload:
        if not config.get("storage_account"):
            raise RuntimeError("No storage account configured; use --no-upload with --out-dir.")
        for name, (content, content_type) in outputs.items():
            upload(credentials, config, "%s/%s" % (label, name), content, content_type)
        html_name = "Azure-Support-Ticket-Report-%s.html" % label
        upload(credentials, config, "latest/Azure-Support-Ticket-Report.html", outputs[html_name][0],
               outputs[html_name][1])
    gaps = [c for c in coverage if c["status"] != "Scanned"]
    log("Done. Resolution mix: %s. Coverage gaps: %d." % (dict(Counter(t["resolution"] for t in period)), len(gaps)))
    for gap in gaps:
        log("  Coverage gap - %s / %s: %s %s" % (gap["tenant"], gap["subscription"], gap["status"], gap["detail"]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--auth", choices=("msi", "cli"), default="msi")
    parser.add_argument("--period", help="Reporting month YYYY-MM (default: previous month, Chicago time)")
    parser.add_argument("--out-dir", help="Also write the reports to this folder")
    parser.add_argument("--no-upload", action="store_true", help="Do not upload to blob storage")
    # Automation passes runbook parameters as extra arguments; ignore anything unrecognised.
    args, _ = parser.parse_known_args(argv)
    run(args, load_config())


if __name__ == "__main__":
    main(sys.argv[1:])
