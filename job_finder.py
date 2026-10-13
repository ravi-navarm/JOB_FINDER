#!/usr/bin/env python3
"""
job_finder.py - free software-developer job board for ~300 product companies (India).

Pulls live openings straight from companies' own public job boards
(Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Workday, Amazon) - no API
keys, no paid services, no LinkedIn scraping.

Keeps every software developer role (backend, frontend, full-stack, mobile, data,
ML, DevOps/SRE, QA/SDET, security, embedded) in India asking 2 years of experience
or less, drops support/sales/hardware roles, and builds a static website:

  <out>/index.html  - the job board page (filters, search, sort)
  <out>/jobs.csv    - same data for Excel / Google Sheets

State that makes re-runs fast is kept in <state>/ (which job platform each company
uses, cached job details, when each job was first seen).

Usage:
  pip install requests
  python job_finder.py                       # writes site/index.html
  python job_finder.py --out site --state state
  python job_finder.py --rediscover          # re-check every company's job platform

GitHub Actions runs this every 10 minutes and publishes site/ to GitHub Pages
(see .github/workflows/update.yml).
"""

import argparse
import csv
import html
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import requests
except ImportError:
    sys.exit("Missing dependency. Run:  pip install requests")

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # very old Python / no tz database
    IST = timezone(timedelta(hours=5, minutes=30))

# =============================================================================
# CONFIG - edit freely
# =============================================================================

# Skills used for the "Fit" score (sorting only - nothing is hidden by it).
SKILLS = {
    "python": 3, "c++": 2, "javascript": 2, "typescript": 1, "sql": 2, "java": 1,
    "rest": 3, "restful": 1, "api": 2, "microservice": 3, "distributed system": 3,
    "graphql": 2, "node.js": 2, "nodejs": 2, "express": 1,
    "django": 2, "flask": 2, "fastapi": 1, "backend": 2, "back-end": 2,
    "postgres": 3, "mongodb": 2, "nosql": 1, "relational database": 2,
    "schema design": 1, "query optimization": 1,
    "aws": 3, "ec2": 1, "s3": 1, "docker": 2, "linux": 1, "ci/cd": 2,
    "jenkins": 1, "git": 1,
    "data structures": 2, "algorithms": 2, "object-oriented": 2, "oop": 1,
    "design patterns": 1, "unit test": 1, "on-call": 2, "debugging": 1,
    "agile": 1, "fault toleran": 1, "real-time": 1,
    "react": 2, "next.js": 1, "full stack": 2, "full-stack": 2, "fullstack": 2,
}

MAX_YEARS_ALLOWED = 2     # keep only roles whose minimum experience asked is 2 years or less
KEEP_UNSTATED = True      # keep postings that don't say how many years (False = hide them)
YOUR_YEARS_EXPERIENCE = 1  # fit score is lowered a little for roles asking more

CITY_NAMES = {  # keyword in location text -> city shown on the page
    "bengaluru": "Bengaluru", "bangalore": "Bengaluru", "hyderabad": "Hyderabad",
    "pune": "Pune", "chennai": "Chennai", "gurgaon": "Gurugram", "gurugram": "Gurugram",
    "noida": "Noida", "mumbai": "Mumbai", "delhi": "Delhi", "kolkata": "Kolkata",
    "ahmedabad": "Ahmedabad", "trivandrum": "Thiruvananthapuram",
    "thiruvananthapuram": "Thiruvananthapuram", "kochi": "Kochi",
    "coimbatore": "Coimbatore", "jaipur": "Jaipur", "indore": "Indore",
    "chandigarh": "Chandigarh", "mysore": "Mysuru", "mysuru": "Mysuru",
}
LOCATION_KEYWORDS = ["india"] + list(CITY_NAMES)

# A title must look like software work...
SOFTWARE_TITLE = re.compile(
    r"software|developer|programmer|\bsde\b|\bswe\b|\bsdet\b|\bmts\b|"
    r"member of (the )?technical staff|back[- ]?end|front[- ]?end|full[- ]?stack|"
    r"\bmobile\b|android|\bios\b|flutter|react|node|\bjava\b|python|golang|\.net|"
    r"data engineer|big data|etl|analytics engineer|machine learning|\bml\b|\bai\b|"
    r"deep learning|\bllm|\bnlp\b|computer vision|devops|\bsre\b|site reliability|"
    r"platform engineer|cloud engineer|infrastructure engineer|security engineer|"
    r"application engineer|api engineer|product engineer|web engineer|ui engineer|"
    r"\bqa\b|quality engineer|test automation|automation engineer|test engineer|"
    r"embedded|firmware|systems? engineer|engineer\s*(i|ii|1|2)\b|engineer$", re.I)
# ...and must be a hands-on engineering role (not sales/support/hardware/management).
EXCLUDE_TITLE = re.compile(
    r"support|customer|help ?desk|service desk|solutions? (engineer|architect|consultant)|"
    r"\bsales\b|pre-?sales|field (engineer|application)|implementation|professional services|"
    r"technical account|escalation|consultant|\bcsm\b|onboarding specialist|"
    r"\bintern\b|internship|apprentice|trainee|co-?op\b|"
    r"manager|director|\bhead\b|\bvp\b|vice president|principal|(?<!technical )\bstaff\b|distinguished|"
    r"\bfellow\b|architect|\blead\b|\bleader\b|\biii\b|\biv\b|\bl[6-9]\b|"
    r"recruit|talent|writer|designer|product manager|program manager|analyst|scientist|"
    r"hardware|\basic\b|\brtl\b|analog|physical design|layout|silicon|mechanical|"
    r"electrical|design verification|\bdft\b|\bpcb\b|thermal|manufacturing|"
    r"network (engineer|administrator)|\bnoc\b|data entry|technician", re.I)
SENIOR_TITLE = re.compile(r"\bsenior\b|\bsr\.?\b", re.I)
LEVEL2_TITLE = re.compile(r"\bii\b|sde[- ]?2\b|engineer[- ]?2\b|\bmts[- ]?2\b|\bl5\b", re.I)

ROLE_CATEGORIES = [  # first match wins
    ("Mobile", r"\bmobile\b|android|\bios\b|flutter|react native|kotlin|swift"),
    ("QA / SDET", r"\bsdet\b|\bqa\b|quality|test"),
    ("ML / AI", r"machine learning|\bml\b|\bai\b|deep learning|\bllm|\bnlp\b|computer vision|genai"),
    ("Data", r"data engineer|big data|\betl\b|analytics engineer|data platform|data infra"),
    ("DevOps / SRE / Cloud", r"devops|\bsre\b|site reliability|cloud|infrastructure|kubernetes|release|build engineer|platform ops"),
    ("Security", r"security|appsec"),
    ("Embedded", r"embedded|firmware|driver|kernel"),
    ("Full-stack", r"full[- ]?stack"),
    ("Frontend", r"front[- ]?end|\bui\b|web developer|react developer|angular"),
    ("Backend", r"back[- ]?end|\bapi\b|server|java\b|golang|\bgo\b|node|python|\.net|platform"),
]

# --- ~300 product companies with engineering teams in India --------------------
# Auto-discovered across Greenhouse / Lever / Ashby / SmartRecruiters / Workable.
# Format: "Name|board-name|another-board-name" (extra names are just guesses to try).
PRODUCT_COMPANIES = """
Stripe|stripe
Databricks|databricks
Coinbase|coinbase
Cloudflare|cloudflare
Rubrik|rubrik
Okta|okta
Samsara|samsara
Twilio|twilio
Pure Storage|purestorage
MongoDB|mongodb
ThoughtSpot|thoughtspot
Airbnb|airbnb
Dropbox|dropbox
Pinterest|pinterest
Reddit|reddit
GitLab|gitlab
Elastic|elastic
Datadog|datadog
Figma|figma
Robinhood|robinhood
Discord|discord
Postman|postman
Confluent|confluent
Lyft|lyft
OpenAI|openai
Anthropic|anthropic
Notion|notion
Ramp|ramp
Linear|linear
Perplexity|perplexity
Palantir|palantir
Spotify|spotify
Plaid|plaid
Rippling|rippling
Deel|deel
Snowflake|snowflake|snowflakecomputing
Atlassian|atlassian
Uber|uber
LinkedIn|linkedin
Intuit|intuit
ServiceNow|servicenow
Visa|visa
Nutanix|nutanix
Cohesity|cohesity
Zscaler|zscaler
Palo Alto Networks|paloaltonetworks
Fortinet|fortinet
Splunk|splunk
New Relic|newrelic
Dynatrace|dynatrace
Zendesk|zendesk
HubSpot|hubspot
Freshworks|freshworks
Druva|druva
BrowserStack|browserstack
Chargebee|chargebee
Hasura|hasura
Sprinklr|sprinklr
Harness|harness|harnessinc
Gojek|gojek|gotogroup
Grab|grab
Agoda|agoda
Booking.com|booking|bookingcom
Expedia|expedia|expediagroup
eBay|ebay
Wayfair|wayfair
DoorDash|doordash|doordashusa
Instacart|instacart
Tekion|tekion
Innovaccer|innovaccer
Icertis|icertis
HighRadius|highradius
Amagi|amagi
Gupshup|gupshup
CleverTap|clevertap
MoEngage|moengage
WebEngage|webengage
Netcore Cloud|netcore|netcorecloud
Capillary Technologies|capillary|capillarytech
Whatfix|whatfix
Mindtickle|mindtickle
LeadSquared|leadsquared
Darwinbox|darwinbox
Atlan|atlan
Hevo Data|hevodata|hevo
Uniphore|uniphore
Yellow.ai|yellowai
Haptik|haptik
Observe.AI|observeai
Sarvam AI|sarvam|sarvamai
Krutrim|krutrim
Zeta|zeta|zetaglobal|zetasuite
M2P Fintech|m2p|m2pfintech
Setu|setu
Perfios|perfios
Juspay|juspay
Razorpay|razorpay
PhonePe|phonepe
Paytm|paytm
CRED|cred|dreamplug
Groww|groww
Zerodha|zerodha
Upstox|upstox
Jupiter|jupiter|jupitermoney
Slice|slice|sliceit
Pine Labs|pinelabs
Cashfree|cashfree|cashfreepayments
BharatPe|bharatpe
MobiKwik|mobikwik
PolicyBazaar|policybazaar|pbfintech
Acko|acko
Go Digit|godigit|digit
Flipkart|flipkart
Myntra|myntra
Meesho|meesho
Swiggy|swiggy|bundltechnologies
Zomato|zomato|eternal
Zepto|zepto|zeptonow
Blinkit|blinkit
BigBasket|bigbasket
Nykaa|nykaa
Lenskart|lenskart
Urban Company|urbancompany|urbanclap
Ola|ola|olacabs|olaelectric
Rapido|rapido
Udaan|udaan
Delhivery|delhivery
Licious|licious
Dream11|dream11|dreamsports
MPL|mpl|mobilepremierleague
Games24x7|games24x7
ShareChat|sharechat|mohalla
InMobi|inmobi
Glance|glance
Dailyhunt|dailyhunt|versein
Unacademy|unacademy
upGrad|upgrad
PhysicsWallah|physicswallah|pw
Eruditus|eruditus
Practo|practo
PharmEasy|pharmeasy
HealthifyMe|healthifyme
MakeMyTrip|makemytrip
Cleartrip|cleartrip
OYO|oyo|oyorooms
ixigo|ixigo
Cars24|cars24
Spinny|spinny
CarDekho|cardekho|girnarsoft
NoBroker|nobroker
Info Edge|infoedge|naukri
Simplilearn|simplilearn
Media.net|medianet
Arcesium|arcesium
D. E. Shaw|deshaw
Tower Research|towerresearchcapital|towerresearch
Sumo Logic|sumologic
Couchbase|couchbase
Redis|redis
HashiCorp|hashicorp
Grafana Labs|grafanalabs
Miro|miro|realtimeboard
Canva|canva
Zoom|zoom
Twitch|twitch
Roblox|roblox
Epic Games|epicgames
Electronic Arts|ea|electronicarts
Unity|unity|unity3d
Qualys|qualys
Rapid7|rapid7
Tenable|tenable
SentinelOne|sentinelone
Netskope|netskope
Arista Networks|arista|aristanetworks
Juniper Networks|juniper|junipernetworks
Synopsys|synopsys
Cadence|cadence|cadencedesign
Akamai|akamai
Box|box|boxinc
Brex|brex
Chime|chime
Clari|clari
Commvault|commvault
Coupa|coupa|coupasoftware
DocuSign|docusign
Duolingo|duolingo
Etsy|etsy
GoDaddy|godaddy
Gusto|gusto
HackerRank|hackerrank
Informatica|informatica
JFrog|jfrog
Klaviyo|klaviyo
Marqeta|marqeta
Mixpanel|mixpanel
Nium|nium
Outreach|outreach
PagerDuty|pagerduty
Pegasystems|pegasystems|pega
Procore|procore|procoretechnologies
PubMatic|pubmatic
Qualtrics|qualtrics
Rakuten|rakuten
Remitly|remitly
Shopify|shopify
Skyscanner|skyscanner
Smartsheet|smartsheet
Snap|snap|snapchat
Block (Square)|block|square
SurveyMonkey|surveymonkey|momentive
Toast|toast
Tripadvisor|tripadvisor
Truecaller|truecaller
Veeva Systems|veeva|veevasystems
Verkada|verkada
Wix|wix
Yugabyte|yugabyte
Zillow|zillow
Zuora|zuora
Zinnia|zinnia
Zapier|zapier
Asana|asana
Airtable|airtable
Vercel|vercel
Supabase|supabase
Sentry|sentry|getsentry
Mozilla|mozilla
Benchling|benchling
Gainsight|gainsight
Kong|kong|konghq
Algolia|algolia
Contentstack|contentstack
ClickUp|clickup
MathWorks|mathworks
Optiver|optiver
Graviton Research|graviton|gravitonresearchcapital
Quadeye|quadeye
Exotel|exotel
Plivo|plivo
Kissflow|kissflow
Zluri|zluri
Rocketlane|rocketlane
Signzy|signzy
HyperVerge|hyperverge
IDfy|idfy
Pixis|pixis
Wingify (VWO)|wingify|vwo
LambdaTest|lambdatest
Appsmith|appsmith
DevRev|devrev
Ultrahuman|ultrahuman
Ather Energy|atherenergy|ather
Cult.fit|cultfit|curefit
Dunzo|dunzo
FamPay|fampay|famapp
Fi Money|fimoney|epifi
Khatabook|khatabook
OkCredit|okcredit
Vedantu|vedantu
BYJU'S|byjus
Classplus|classplus
Testbook|testbook
Scaler|scaler|interviewbit
Pocket FM|pocketfm
Kuku FM|kukufm|kuku
Rebel Foods|rebelfoods
Shiprocket|shiprocket
Ninjacart|ninjacart
Jar|jar|changejarapp
Fibe|fibe|earlysalary
KreditBee|kreditbee
Navi|navi|navitechnologies
InCred|incred
smallcase|smallcase
INDmoney|indmoney|finzoom
Cogoport|cogoport
Zetwerk|zetwerk
OfBusiness|ofbusiness
Moglix|moglix
Livspace|livspace
DealShare|dealshare
Purplle|purplle
Honasa (Mamaearth)|honasa|mamaearth
boAt|boat|imaginemarketing
FirstCry|firstcry|brainbees
Tata 1mg|1mg|tata1mg
Pristyn Care|pristyncare
Apna|apna|apnatime
Leap Scholar|leap|leapscholar
Gameskraft|gameskraft
Nazara|nazara
WinZO|winzo
Junglee Games|jungleegames
Porter|porter|theporter
Park+|parkplus
""".strip()

# Workday sites (host, tenant, site). Wrong ones are skipped and noted on the page.
WORKDAY = {
    "NVIDIA": ("nvidia.wd5.myworkdayjobs.com", "nvidia", "NVIDIAExternalCareerSite"),
    "Salesforce": ("salesforce.wd12.myworkdayjobs.com", "salesforce", "External_Career_Site"),
    "Adobe": ("adobe.wd5.myworkdayjobs.com", "adobe", "external_experienced"),
    "Intel": ("intel.wd1.myworkdayjobs.com", "intel", "External"),
    "Walmart Global Tech": ("walmart.wd5.myworkdayjobs.com", "walmart", "WalmartExternal"),
    "Workday": ("workday.wd5.myworkdayjobs.com", "workday", "Workday"),
    "PayPal": ("paypal.wd1.myworkdayjobs.com", "paypal", "jobs"),
    "Mastercard": ("mastercard.wd1.myworkdayjobs.com", "mastercard", "CorporateCareers"),
    "Autodesk": ("autodesk.wd1.myworkdayjobs.com", "autodesk", "Ext"),
    "Dell": ("dell.wd1.myworkdayjobs.com", "dell", "External"),
    "HP": ("hp.wd5.myworkdayjobs.com", "hp", "ExternalCareerSite"),
    "HPE": ("hpe.wd5.myworkdayjobs.com", "hpe", "Jobsathpe"),
    "CrowdStrike": ("crowdstrike.wd5.myworkdayjobs.com", "crowdstrike", "crowdstrikecareers"),
    "Micron": ("micron.wd1.myworkdayjobs.com", "micron", "External"),
    "Target": ("target.wd5.myworkdayjobs.com", "target", "targetcareers"),
    "Broadcom / VMware": ("broadcom.wd1.myworkdayjobs.com", "broadcom", "External_Career"),
    "Motorola Solutions": ("motorolasolutions.wd5.myworkdayjobs.com", "motorolasolutions", "Careers"),
    "NetApp": ("netapp.wd1.myworkdayjobs.com", "netapp", "NetAppCareers"),
    "Analog Devices": ("analogdevices.wd1.myworkdayjobs.com", "analogdevices", "External"),
    "Thomson Reuters": ("thomsonreuters.wd5.myworkdayjobs.com", "thomsonreuters", "External_Career_Site"),
    "Red Hat": ("redhat.wd5.myworkdayjobs.com", "redhat", "jobs"),
    "KLA": ("kla.wd1.myworkdayjobs.com", "kla", "Search"),
}
INCLUDE_AMAZON = True
AMAZON_QUERIES = ["software development engineer", "front end engineer", "data engineer",
                  "machine learning engineer", "systems development engineer",
                  "quality assurance engineer", "support engineer"]  # support filtered out later

# No free public job feed -> pre-filtered search links (hidden if auto-discovery finds them).
MANUAL_LINKS = {
    "Google": "https://www.google.com/about/careers/applications/jobs/results/?q=software%20engineer&location=India&target_level=EARLY&target_level=MID",
    "Microsoft": "https://jobs.careers.microsoft.com/global/en/search?q=software%20engineer&lc=India&exp=Experienced%20professionals",
    "Meta": "https://www.metacareers.com/jobs?q=software%20engineer&offices[0]=Bangalore%2C%20India",
    "Apple": "https://jobs.apple.com/en-in/search?search=software%20engineer&location=india-INDC",
    "Uber": "https://www.uber.com/global/en/careers/list/?query=software%20engineer&location=IND--Bangalore",
    "Atlassian": "https://www.atlassian.com/company/careers/all-jobs?team=Engineering&location=India",
    "LinkedIn": "https://www.linkedin.com/jobs/search/?keywords=software%20engineer&location=India&f_C=1337",
    "Intuit": "https://jobs.intuit.com/search-jobs/software%20engineer/India/27595/1/2/1269750/20/77/50/2",
    "Oracle": "https://careers.oracle.com/jobs/#en/sites/jobsearch/requisitions?keyword=software%20developer&location=India",
    "SAP": "https://jobs.sap.com/search/?q=developer&locationsearch=India",
    "Cisco": "https://jobs.cisco.com/jobs/SearchJobs/software%20engineer?21178=%5B169482%5D&21178_format=6020",
    "Qualcomm": "https://careers.qualcomm.com/careers?query=software%20engineer&location=India",
    "AMD": "https://careers.amd.com/careers-home/jobs?keywords=software%20engineer&location=India",
    "Texas Instruments": "https://careers.ti.com/search-jobs/software/India",
    "Flipkart": "https://www.flipkartcareers.com/#!/joblist",
    "Zomato / Eternal": "https://www.zomato.com/careers",
    "Swiggy": "https://careers.swiggy.com/#/",
    "Zoho": "https://www.zoho.com/careers/",
    "Expedia": "https://careers.expediagroup.com/jobs/?keyword=software&location=India",
    "Goldman Sachs": "https://higher.gs.com/results?search=software%20engineer&location=Bengaluru",
    "Netflix": "https://explore.jobs.netflix.net/careers?query=software%20engineer&location=India",
}

DISCOVERY_RECHECK_DAYS = 14   # re-try companies we couldn't find after this many days
NEW_HOURS = 24                # "NEW" badge = first seen within this many hours
MAX_NEW_DETAILS_PER_COMPANY = 80  # detail pages fetched per company per run (cached after)

# =============================================================================
# Plumbing
# =============================================================================

HEADERS = {"User-Agent": "personal-job-board/3.0 (+github actions; low frequency)",
           "Accept": "application/json"}
TIMEOUT = 20
WARNINGS = []
DETAILS = {}                  # url-key -> {"d": description, "l": location, "u": url, "t": iso}
_DETAILS_LOCK = threading.Lock()
NOW = datetime.now(timezone.utc)


def http_get(url, **kw):
    for attempt in range(3):
        try:
            r = requests.get(url, headers=HEADERS, timeout=TIMEOUT, **kw)
            if r.status_code == 429:
                time.sleep(2 * (attempt + 1)); continue
            return r
        except requests.RequestException:
            time.sleep(1 + attempt)
    return None


def http_post(url, payload):
    for attempt in range(3):
        try:
            r = requests.post(url, json=payload, timeout=TIMEOUT,
                              headers={**HEADERS, "Content-Type": "application/json"})
            if r.status_code == 429:
                time.sleep(2 * (attempt + 1)); continue
            return r
        except requests.RequestException:
            time.sleep(1 + attempt)
    return None


def get_json(url, **kw):
    r = http_get(url, **kw)
    if r is None or r.status_code != 200:
        return None
    try:
        return r.json()
    except Exception:
        return None


def post_json(url, payload):
    r = http_post(url, payload)
    if r is None or r.status_code != 200:
        return None
    try:
        return r.json()
    except Exception:
        return None


def strip_html(s):
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def parse_posted(v):
    """Turn the many date formats job boards use into YYYY-MM-DD (or '')."""
    if v in (None, ""):
        return ""
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000, timezone.utc).strftime("%Y-%m-%d")
    s = str(v).strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    today = NOW.astimezone(IST).date()
    low = s.lower()
    if "today" in low or "just" in low:
        return today.isoformat()
    if "yesterday" in low:
        return (today - timedelta(days=1)).isoformat()
    m = re.search(r"(\d+)\+?\s*days?\s*ago", low)
    if m:
        return (today - timedelta(days=int(m.group(1)))).isoformat()
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return ""


def job(company, title, location, url, description="", posted="", source="", apply_url=None):
    return {"company": company, "title": re.sub(r"\s+", " ", title or "").strip(),
            "location": (location or "").strip(), "url": url,
            "description": description or "", "posted": parse_posted(posted),
            "source": source, "apply_url": apply_url or url}


def cached_detail(key, fetch):
    """Return cached {"d","l","u"} for a job, fetching it once if missing."""
    with _DETAILS_LOCK:
        hit = DETAILS.get(key)
    if hit:
        hit["t"] = NOW.isoformat(timespec="seconds")
        return hit
    got = fetch()
    if got is None:
        return None
    got["t"] = NOW.isoformat(timespec="seconds")
    with _DETAILS_LOCK:
        DETAILS[key] = got
    return got


class Budget:
    """Caps how many *new* detail pages one company can cost per run."""
    def __init__(self, n=MAX_NEW_DETAILS_PER_COMPANY):
        self.n = n

    def take(self, key):
        with _DETAILS_LOCK:
            if key in DETAILS:
                return True
        if self.n <= 0:
            return False
        self.n -= 1
        return True


def maybe_india(loc):
    l = (loc or "").lower()
    return (in_location(l, True) or not l or "multiple" in l or "locations" in l
            or "anywhere" in l or "global" in l)


# =============================================================================
# Fetchers - return a list of jobs, or None if the board doesn't exist
# =============================================================================

def fetch_greenhouse(company, token):
    data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs")
    if not isinstance(data, dict) or "jobs" not in data:
        return None
    out, budget = [], Budget()
    for j in data["jobs"]:
        title = j.get("title", "")
        loc = (j.get("location") or {}).get("name", "")
        jb = job(company, title, loc, j.get("absolute_url"), "",
                 j.get("first_published") or j.get("updated_at", ""), "Greenhouse",
                 f"https://job-boards.greenhouse.io/embed/job_app?for={token}&token={j.get('id')}")
        jb["board_company"] = j.get("company_name", "")
        key = f"gh:{token}:{j.get('id')}"
        if title_ok(title) and maybe_india(loc) and budget.take(key):
            def fetch(jid=j.get("id")):
                d = get_json(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{jid}")
                if not isinstance(d, dict):
                    return None
                offices = [o.get("name", "") for o in d.get("offices", []) or []]
                return {"d": strip_html(d.get("content")), "l": " | ".join(filter(None, offices))}
            det = cached_detail(key, fetch)
            if det:
                jb["description"] = det["d"]
                if det.get("l"):
                    jb["location"] = " | ".join(filter(None, [loc, det["l"]]))
        out.append(jb)
    return out


def fetch_ashby(company, name):
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{name}")
    if not isinstance(data, dict) or "jobs" not in data:
        return None
    out = []
    for j in data["jobs"]:
        locs = [j.get("location", "")]
        for s in j.get("secondaryLocations", []) or []:
            locs.append(s.get("location", ""))
        country = (((j.get("address") or {}).get("postalAddress") or {})
                   .get("addressCountry", ""))
        if country:
            locs.append(country)
        out.append(job(company, j.get("title"), " | ".join(filter(None, locs)),
                       j.get("jobUrl"), j.get("descriptionPlain", ""),
                       j.get("publishedAt", ""), "Ashby",
                       j.get("applyUrl") or (j.get("jobUrl") or "") + "/application"))
    return out


def fetch_lever(company, name):
    data = get_json(f"https://api.lever.co/v0/postings/{name}", params={"mode": "json"})
    if not isinstance(data, list):
        return None
    out = []
    for j in data:
        cats = j.get("categories") or {}
        locs = [cats.get("location", "")] + list(cats.get("allLocations") or [])
        if j.get("country"):
            locs.append("India" if j["country"] == "IN" else j["country"])
        desc = j.get("descriptionPlain", "") or ""
        for lst in j.get("lists", []) or []:
            desc += " " + strip_html(lst.get("content", ""))
        desc += " " + (j.get("additionalPlain") or "")
        out.append(job(company, j.get("text"), " | ".join(dict.fromkeys(filter(None, locs))),
                       j.get("hostedUrl"), desc, j.get("createdAt"), "Lever",
                       j.get("applyUrl") or (j.get("hostedUrl") or "").rstrip("/") + "/apply"))
    return out


def fetch_smartrecruiters(company, cid):
    base = f"https://api.smartrecruiters.com/v1/companies/{cid}/postings"
    listing, offset = [], 0
    while offset < 2000:
        data = get_json(base, params={"limit": 100, "offset": offset})
        if not isinstance(data, dict) or "content" not in data:
            if offset == 0:
                return None
            break
        listing.extend(data["content"])
        offset += 100
        if offset >= data.get("totalFound", 0):
            break
    if not listing:
        return None
    out, budget = [], Budget()
    for p in listing:
        loc = p.get("location") or {}
        country = (loc.get("country") or "").lower()
        locstr = " | ".join(filter(None, [loc.get("fullLocation") or loc.get("city", ""),
                                          "India" if country == "in" else country.upper()]))
        jb = job(company, p.get("name"), locstr,
                 f"https://jobs.smartrecruiters.com/{cid}/{p.get('id')}",
                 "", p.get("releasedDate", ""), "SmartRecruiters")
        jb["board_company"] = (p.get("company") or {}).get("name", "")
        key = f"sr:{cid}:{p.get('id')}"
        if title_ok(jb["title"]) and in_location(locstr, True) and budget.take(key):
            def fetch(pid=p.get("id")):
                dd = get_json(f"{base}/{pid}")
                if not isinstance(dd, dict):
                    return None
                secs = ((dd.get("jobAd") or {}).get("sections") or {})
                return {"d": " ".join(strip_html((v or {}).get("text", ""))
                                      for v in secs.values() if isinstance(v, dict)),
                        "u": dd.get("postingUrl") or ""}
            det = cached_detail(key, fetch)
            if det:
                jb["description"] = det["d"]
                if det.get("u"):
                    jb["url"] = jb["apply_url"] = det["u"]
        out.append(jb)
    return out


def fetch_workable(company, slug):
    url = f"https://apply.workable.com/api/v3/accounts/{slug}/jobs"
    results, token = [], None
    for _ in range(10):
        body = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
        if token:
            body["token"] = token
        data = post_json(url, body)
        if not isinstance(data, dict) or "results" not in data:
            if not results:
                return None
            break
        results.extend(data["results"])
        token = data.get("nextPage")
        if not token:
            break
    if not results:
        return None
    out, budget = [], Budget()
    for p in results:
        loc = p.get("location") or {}
        locs = [loc.get("city", ""), loc.get("region", ""), loc.get("country", "")]
        for l in p.get("locations", []) or []:
            locs += [l.get("city", ""), l.get("country", "")]
        page = f"https://apply.workable.com/{slug}/j/{p.get('shortcode')}/"
        jb = job(company, p.get("title"), " | ".join(dict.fromkeys(filter(None, locs))),
                 page, "", p.get("published", ""), "Workable", page + "apply/")
        key = f"wk:{slug}:{p.get('shortcode')}"
        if title_ok(jb["title"]) and in_location(jb["location"], True) and budget.take(key):
            def fetch(sc=p.get("shortcode")):
                dd = get_json(f"https://apply.workable.com/api/v2/accounts/{slug}/jobs/{sc}")
                if not isinstance(dd, dict):
                    return None
                return {"d": strip_html(" ".join(str(dd.get(k, "")) for k in
                                                 ("description", "requirements")))}
            det = cached_detail(key, fetch)
            if det:
                jb["description"] = det["d"]
        out.append(jb)
    return out


def _find_india_facet(node, param=None):
    """Walk Workday's facet tree looking for a value named 'India'."""
    if isinstance(node, dict):
        param = node.get("facetParameter", param)
        values = node.get("values", [])
    else:
        values = node
    for v in values or []:
        if not isinstance(v, dict):
            continue
        if v.get("descriptor", "").strip().lower() == "india" and v.get("id"):
            return param, v["id"]
        if v.get("values"):
            hit = _find_india_facet(v, v.get("facetParameter", param))
            if hit:
                return hit
    return None


def fetch_workday(company, cfg, max_pages=40):
    host, tenant, site = cfg
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    body = {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""}
    first = post_json(f"{base}/jobs", body)
    if not isinstance(first, dict):
        WARNINGS.append(f"{company}: Workday careers site not reachable")
        return []
    hit = None
    for f in first.get("facets", []) or []:
        hit = _find_india_facet(f)
        if hit:
            break
    if hit:   # use the site's own country filter: every India job, any title
        body["appliedFacets"] = {hit[0]: [hit[1]]}
    else:     # no country filter on this site: search by keyword instead
        body["searchText"] = "software"
    first = post_json(f"{base}/jobs", body) or {}
    listing = list(first.get("jobPostings", []) or [])
    total = first.get("total", 0) or 0
    offset = 20
    while offset < total and offset < max_pages * 20:
        body["offset"] = offset
        data = post_json(f"{base}/jobs", body)
        if not isinstance(data, dict) or not data.get("jobPostings"):
            break
        listing.extend(data["jobPostings"])
        offset += 20

    out, budget = [], Budget()
    for p in listing:
        title, loc_text = p.get("title", ""), p.get("locationsText", "")
        if not title_ok(title):
            continue
        if not hit and not maybe_india(loc_text):
            continue
        path = p.get("externalPath", "")
        page = f"https://{host}/en-US/{site}{path}"
        key = f"wd:{host}:{path}"
        loc, desc = loc_text, ""
        if budget.take(key):
            def fetch(path=path):
                dd = get_json(f"{base}{path}")
                if not isinstance(dd, dict):
                    return None
                info = dd.get("jobPostingInfo", {}) or {}
                locs = [info.get("location", "")] + list(info.get("additionalLocations") or [])
                if isinstance(info.get("country"), dict):
                    locs.append(info["country"].get("descriptor", ""))
                return {"d": strip_html(info.get("jobDescription", "")),
                        "l": " | ".join(filter(None, locs)), "u": info.get("externalUrl") or ""}
            det = cached_detail(key, fetch)
            if det:
                desc, loc = det["d"], det.get("l") or loc
                page = det.get("u") or page
        if hit and not in_location(loc, False):
            loc = (loc + " | India").strip(" |")
        out.append(job(company, title, loc, page, desc, p.get("postedOn", ""), "Workday"))
    return out


def fetch_amazon(max_per_query=600):
    out, seen = [], set()
    for q in AMAZON_QUERIES:
        offset = 0
        while offset < max_per_query:
            data = get_json("https://www.amazon.jobs/en/search.json", params={
                "base_query": q, "loc_query": "India", "country": "IND",
                "result_limit": 100, "offset": offset, "sort": "recent"})
            if not isinstance(data, dict):
                if offset == 0 and not out:
                    WARNINGS.append("Amazon: amazon.jobs search not reachable")
                break
            jobs = data.get("jobs", []) or []
            for j in jobs:
                path = j.get("job_path", "")
                if path in seen:
                    continue
                seen.add(path)
                desc = " ".join(strip_html(j.get(k, "")) for k in
                                ("description", "basic_qualifications", "preferred_qualifications"))
                out.append(job("Amazon", j.get("title"),
                               f"{j.get('location', '')} | {j.get('city', '')} | India",
                               "https://www.amazon.jobs" + path, desc,
                               j.get("posted_date", ""), "amazon.jobs"))
            if len(jobs) < 100:
                break
            offset += 100
    return out


ATS_FETCHERS = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "smartrecruiters": fetch_smartrecruiters,
    "workable": fetch_workable,
}

# =============================================================================
# Auto-discovery: which job platform does each company use?
# =============================================================================

def parse_companies(text):
    out = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split("|") if p.strip()]
        if not parts:
            continue
        name = parts[0]
        slugs = list(dict.fromkeys(parts[1:] + [norm(name)]))
        out.append((name, [s for s in slugs if s]))
    return out


_SUFFIX = re.compile(r"(inc|llc|ltd|limited|pvt|private|technologies|technology|tech|labs|"
                     r"group|global|india|software|systems|corporation|corp|company|hq)+$")


def _core(n):
    c = _SUFFIX.sub("", n)
    return c if len(c) >= 4 else n


def same_company(a, b):
    """'Snowflake' == 'Snowflake Inc.', but 'Slice' != 'Slice Pizza Co'."""
    if a == b:
        return True
    a, b = _core(a), _core(b)
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 6 and long_.startswith(short)


def board_matches(company, jobs, slugs):
    """Guard against a board name belonging to a different company."""
    names = {norm(j.get("board_company", "")) for j in jobs if j.get("board_company")}
    if names:
        wants = {norm(company)} | {norm(s) for s in slugs}
        return any(same_company(w, n) for n in names if n for w in wants)
    # No company name in the feed (Lever/Ashby/Workable): only trust boards that
    # actually hire in India, which is what we care about anyway.
    return any(in_location(j["location"], False) for j in jobs)


def discover(name, slugs):
    for ats, fetch in ATS_FETCHERS.items():
        tried = set()
        for slug in slugs:
            s = slug if ats == "smartrecruiters" else slug.lower()
            if s in tried:
                continue
            tried.add(s)
            jobs = fetch(name, s)
            if jobs and board_matches(name, jobs, slugs):
                return {"ats": ats, "slug": s}, jobs
    return None, []


def collect(cache, rediscover, workers=24):
    companies = parse_companies(PRODUCT_COMPANIES)
    all_jobs, found = [], set()

    def run_company(name, slugs):
        entry = cache.get(name) or {}
        checked = entry.get("checked", "2000-01-01T00:00:00+00:00")
        try:
            age = NOW - datetime.fromisoformat(checked).astimezone(timezone.utc)
        except ValueError:
            age = timedelta(days=999)
        if entry.get("ats") and not rediscover:
            jobs = ATS_FETCHERS[entry["ats"]](name, entry["slug"])
            if jobs is not None:
                return name, entry, jobs
        elif entry and not rediscover and age < timedelta(days=DISCOVERY_RECHECK_DAYS):
            return name, entry, []
        hit, jobs = discover(name, slugs)
        return name, {**(hit or {"ats": None}), "checked": NOW.isoformat(timespec="seconds")}, jobs

    tasks = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for name, slugs in companies:
            tasks.append(ex.submit(run_company, name, slugs))
        for c, cfg in WORKDAY.items():
            tasks.append(ex.submit(lambda c=c, cfg=cfg: (c, None, fetch_workday(c, cfg))))
        if INCLUDE_AMAZON:
            tasks.append(ex.submit(lambda: ("Amazon", None, fetch_amazon())))
        for i, fut in enumerate(as_completed(tasks), 1):
            try:
                name, entry, jobs = fut.result()
                if entry is not None:
                    cache[name] = entry
                if jobs:
                    found.add(name)
                    all_jobs.extend(jobs)
            except Exception as exc:  # one bad board never kills the run
                WARNINGS.append(f"fetch error: {exc!r}")
            if sys.stdout.isatty():
                print(f"\r  checked {i}/{len(tasks)} companies ({len(all_jobs)} postings)",
                      end="", flush=True)
    print()
    missing = sorted(n for n, _ in companies if not (cache.get(n) or {}).get("ats"))
    return all_jobs, found, missing, len(tasks)


# =============================================================================
# Filtering & scoring
# =============================================================================

def title_ok(title):
    t = title or ""
    return bool(SOFTWARE_TITLE.search(t)) and not EXCLUDE_TITLE.search(t)


def in_location(loc, allow_remote):
    l = (loc or "").lower()
    if any(k in l for k in LOCATION_KEYWORDS):
        return True
    return allow_remote and "remote" in l and not re.search(
        r"\b(us|usa|united states|canada|uk|europe|emea|latam|americas)\b", l)


def cities(loc):
    l = (loc or "").lower()
    found = list(dict.fromkeys(c for k, c in CITY_NAMES.items() if k in l))
    if not found and "remote" in l:
        return ["Remote (India)"]
    return found or ["India (city not listed)"]


YEARS_RE = re.compile(
    r"(\d{1,2})\s*(?:\+|plus)?\s*(?:-|–|to)?\s*(\d{1,2})?\s*\+?\s*(?:years?|yrs?)", re.I)


TITLE_YEARS_RE = re.compile(
    r"(\d{1,2})\s*\+?\s*(?:-|–|to)?\s*(?:\d{1,2})?\s*\+?\s*(?:years?|yrs?)", re.I)


def years_asked(title, description):
    """Minimum years asked: a figure in the title wins, else the description."""
    m = TITLE_YEARS_RE.search(title or "")
    if m:
        return int(m.group(1))
    return min_years_required(description)


def min_years_required(text):
    """Smallest 'N years' figure mentioned near experience wording, else None."""
    found = []
    for m in YEARS_RE.finditer(text or ""):
        window = text[max(0, m.start() - 60): m.end() + 80].lower()
        if "experience" in window or "industry" in window or "professional" in window:
            n = int(m.group(1))
            if 0 <= n <= 20:
                found.append(n)
    return min(found) if found else None


def category_of(title):
    for name, pat in ROLE_CATEGORIES:
        if re.search(pat, title, re.I):
            return name
    return "Software Engineer"


def level_of(title):
    t = title.lower()
    if re.search(r"new grad|graduate|university|early career|entry|\bassociate\b|"
                 r"\bsde[- ]?i\b(?!i)|\bi$|\b1\b|\bl3\b|\bl4\b|\bswe[- ]?1\b|junior|\bjr\b", t):
        return "Entry / SDE-1"
    if SENIOR_TITLE.search(t):
        return "Senior (low years asked)"
    if re.search(r"\bii\b|\b2\b|sde[- ]?2|\bl5\b", t):
        return "SDE-2"
    return "Not specified"


def _skill_pattern(k):
    # Short words need whole-word matches ("rest" must not hit "interest");
    # longer stems may take suffixes ("microservice" -> "microservices").
    tail = r"\w*" if len(k) > 6 else r"s?(?![a-z0-9])"
    return re.compile(r"(?<![a-z0-9])" + re.escape(k) + tail)


SKILL_PATTERNS = {k: _skill_pattern(k) for k in SKILLS}


def score(j):
    text = f"{j['title']} {j['description']}".lower()
    matched = sorted({k for k, p in SKILL_PATTERNS.items() if p.search(text)},
                     key=lambda k: -SKILLS[k])
    s = min(60, sum(SKILLS[k] for k in matched) * 4)
    if j["category"] in ("Backend", "Full-stack"):
        s += 10
    elif j["category"] == "Software Engineer":
        s += 6
    if re.search(r"software engineer|sde|software development engineer", j["title"], re.I):
        s += 8
    s += {"Entry / SDE-1": 12, "Not specified": 6, "SDE-2": 4,
          "Senior (low years asked)": 0}[j["level"]]
    yrs = j["years"]
    if yrs is not None and yrs > YOUR_YEARS_EXPERIENCE + 1:
        s -= 6 * (yrs - YOUR_YEARS_EXPERIENCE - 1)
    if not j["description"]:
        s = max(s, 35)                 # title-only match, details unknown
    j["score"] = max(0, min(100, round(s)))
    j["skills"] = ", ".join(matched[:8])
    return j


def filter_jobs(jobs, allow_remote):
    kept, seen = [], set()
    for j in jobs:
        key = j["url"] or j["apply_url"]
        if not key or key in seen:
            continue
        if not title_ok(j["title"]) or not in_location(j["location"], allow_remote):
            continue
        yrs = years_asked(j["title"], j["description"])
        if yrs is not None and yrs > MAX_YEARS_ALLOWED:
            continue
        if yrs is None:
            if not KEEP_UNSTATED:
                continue
            # Senior / level-2 titles that don't state years almost always want 3+.
            if SENIOR_TITLE.search(j["title"]) or LEVEL2_TITLE.search(j["title"]):
                continue
        seen.add(key)
        j["years"] = yrs
        j["category"] = category_of(j["title"])
        j["level"] = level_of(j["title"])
        j["cities"] = cities(j["location"])
        kept.append(score(j))
    return kept


# =============================================================================
# Output
# =============================================================================

def exp_bucket(y):
    if y is None:
        return "ns"
    return "0-1" if y <= 1 else "2"


def write_csv(jobs, path):
    cols = ["new", "score", "company", "title", "category", "level", "years",
            "cities", "location", "skills", "posted", "first_seen", "url", "apply_url"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for j in jobs:
            w.writerow({**j, "new": "NEW" if j.get("new") else "",
                        "years": "" if j["years"] is None else f"{j['years']}+",
                        "cities": ", ".join(j["cities"])})


PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>India SWE Job Board</title>
<meta name="description" content="Software developer roles asking 1–2 years of experience at ~300 product companies in India. Refreshed every 10 minutes.">
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><rect width='32' height='32' rx='7' fill='%232f5d50'/><text x='16' y='22' font-size='16' text-anchor='middle' fill='white' font-family='monospace'>&lt;/&gt;</text></svg>">
<style>
:root{--bg:#f6f5f1;--fg:#1c1c1a;--mut:#67665f;--line:#e2e0d8;--card:#fff;--chip:#efede6;--acc:#2f5d50;--acc-fg:#fff;--hi:#2f7d4f;--mid:#a8730f;--lo:#8a8981;--new:#c2410c;--fit-fg:#fff}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#141412;--fg:#ecebe5;--mut:#a09e95;--line:#2b2a26;--card:#1d1c19;--chip:#26251f;--acc:#7cc4ad;--acc-fg:#10201b;--hi:#5cc48a;--mid:#e0a93a;--lo:#7a7871;--new:#fb923c;--fit-fg:#111}}
:root[data-theme="dark"]{--bg:#141412;--fg:#ecebe5;--mut:#a09e95;--line:#2b2a26;--card:#1d1c19;--chip:#26251f;--acc:#7cc4ad;--acc-fg:#10201b;--hi:#5cc48a;--mid:#e0a93a;--lo:#7a7871;--new:#fb923c;--fit-fg:#111}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:1160px;margin:0 auto;padding:28px 16px 60px}
header h1{margin:0;font-size:clamp(22px,4vw,30px);letter-spacing:-.01em}
.sub{color:var(--mut);margin-top:6px}
.stats{display:flex;flex-wrap:wrap;gap:10px;margin:18px 0 6px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px;min-width:120px}
.stat b{display:block;font-size:22px;font-variant-numeric:tabular-nums}
.stat span{color:var(--mut);font-size:12px}
.controls{background:var(--bg);padding:12px 0 10px;border-bottom:1px solid var(--line);margin-bottom:10px}
@media (min-width:641px){.controls{position:sticky;top:0;z-index:5}}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.row+.row{margin-top:8px}
input[type=search],select{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:9px 10px;font:inherit;min-width:0}
input[type=search]{flex:1 1 260px}
select{flex:0 1 auto;max-width:100%}
.chip{border:1px solid var(--line);background:var(--chip);color:var(--fg);border-radius:999px;padding:5px 11px;font:inherit;font-size:13px;cursor:pointer}
.chip[aria-pressed="true"]{background:var(--acc);color:var(--acc-fg);border-color:var(--acc)}
.chip small{opacity:.7;margin-left:3px}
label.tog{display:inline-flex;gap:6px;align-items:center;font-size:14px;cursor:pointer}
.count{color:var(--mut);font-size:13px;margin:6px 0 10px}
.list{display:flex;flex-direction:column;gap:8px}
.job{display:grid;grid-template-columns:52px 1fr auto;gap:4px 14px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px}
.fit{grid-row:span 2;align-self:start;text-align:center;border-radius:8px;padding:6px 0;font-weight:700;color:var(--fit-fg);font-variant-numeric:tabular-nums}
.fit small{display:block;font-weight:500;font-size:10px;opacity:.85;letter-spacing:.04em}
.hi{background:var(--hi)}.mid{background:var(--mid)}.lo{background:var(--lo)}
.t{font-weight:600;font-size:16px;color:var(--fg);text-decoration:none}
.t:hover{text-decoration:underline}
.co{color:var(--mut);font-size:14px;margin-top:1px}
.co b{color:var(--fg);font-weight:600}
.meta{grid-column:2/4;display:flex;flex-wrap:wrap;gap:6px;font-size:12px}
.tag{background:var(--chip);border-radius:6px;padding:2px 7px;color:var(--mut)}
.tag.cat{color:var(--fg)}
.new{color:var(--new);font-weight:700;font-size:11px;letter-spacing:.05em;margin-right:6px}
.act{display:flex;gap:6px;align-items:start}
.btn{display:inline-block;background:var(--acc);color:var(--acc-fg);text-decoration:none;border-radius:8px;padding:7px 12px;font-size:13px;font-weight:600;white-space:nowrap}
.btn.ghost{background:transparent;color:var(--acc);border:1px solid var(--line)}
.sk{grid-column:2/4;color:var(--mut);font-size:12px}
.empty{padding:40px;text-align:center;color:var(--mut)}
section.more{margin-top:28px}
section.more h2{font-size:16px;margin:0 0 8px}
.links{display:flex;flex-wrap:wrap;gap:8px}
.links a{border:1px solid var(--line);background:var(--card);border-radius:999px;padding:5px 12px;color:var(--fg);text-decoration:none;font-size:13px}
details{margin-top:14px;color:var(--mut);font-size:13px}
details p{margin:8px 0}
footer{margin-top:28px;color:var(--mut);font-size:12px;border-top:1px solid var(--line);padding-top:14px}
.theme{float:right;background:none;border:1px solid var(--line);color:var(--mut);border-radius:8px;padding:5px 9px;cursor:pointer;font:inherit;font-size:12px}
@media (max-width:640px){
  .job{grid-template-columns:44px 1fr}
  .act{grid-column:1/3;order:5}
  .act .btn{flex:1;text-align:center}
  .meta,.sk{grid-column:1/3}
  .stats{gap:8px}
  .stat{flex:1 1 40%;padding:8px 10px;min-width:0}
  .stat b{font-size:17px}
  select{flex:1 1 45%}
}
</style></head><body><div class="wrap">
<header>
  <button class="theme" id="theme" type="button">Theme</button>
  <h1>Software developer jobs in India</h1>
  <div class="sub">Roles asking up to 2 years of experience at ~__NCOMP__ product companies, straight from their own careers pages. Support, sales and hardware roles are left out.</div>
  <div class="stats">
    <div class="stat"><b id="sTotal">0</b><span>open roles</span></div>
    <div class="stat"><b id="sCos">0</b><span>companies hiring</span></div>
    <div class="stat"><b id="sNew">0</b><span>new in last 24h</span></div>
    <div class="stat"><b>__UPDATED__</b><span>last updated (IST)</span></div>
  </div>
</header>
<div class="controls">
  <div class="row">
    <input type="search" id="q" placeholder="Search title, company, skill, city…" aria-label="Search">
    <select id="sort" aria-label="Sort"><option value="fit">Best fit first</option><option value="new">Newest first</option><option value="co">Company A–Z</option></select>
  </div>
  <div class="row" id="cats" role="group" aria-label="Role type"></div>
  <div class="row">
    <select id="exp" aria-label="Experience asked"><option value="">Any experience</option><option value="0-1">Asks 0–1 yrs</option><option value="2">Asks 2 yrs</option><option value="ns">Not stated</option></select>
    <select id="city" aria-label="City"><option value="">All cities</option></select>
    <select id="co" aria-label="Company"><option value="">All companies</option></select>
    <label class="tog"><input type="checkbox" id="onlyNew"> New only</label>
  </div>
</div>
<div class="count" id="count"></div>
<div class="list" id="list"></div>
<section class="more">
  <h2>Check these by hand</h2>
  <div class="sub" style="margin:0 0 10px">These companies don't publish a free job feed. Each link opens their careers search already filtered to software roles in India.</div>
  <div class="links" id="manual"></div>
  __MISSING__
  __WARN__
</section>
<footer>
  Refreshed automatically every ~10 minutes by GitHub Actions. <a href="jobs.csv" style="color:var(--acc)">Download as CSV</a>.
  Fit = how well a posting's text matches a backend / full-stack Python skill set, plus title and level fit. It only sets the sort order; nothing is hidden by it.
  Experience is read from the posting text and can be wrong, so check the posting before applying.
</footer>
</div>
<script>
const DATA = __DATA__;
const $ = id => document.getElementById(id);
const S = {q:"", sort:"fit", cats:new Set(), exp:"", city:"", co:"", onlyNew:false};
function load(){try{Object.assign(S, JSON.parse(localStorage.getItem("jb-filters")||"{}")); S.cats=new Set(S.cats||[]);}catch(e){S.cats=new Set();}}
function save(){try{localStorage.setItem("jb-filters", JSON.stringify({...S, cats:[...S.cats], q:""}));}catch(e){}}
const esc = s => String(s??"").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const J = DATA.jobs;
function opts(sel, values){ for(const v of values){ const o=document.createElement("option"); o.value=v[0]; o.textContent=`${v[0]} (${v[1]})`; sel.appendChild(o);} }
function counts(key){ const m=new Map(); for(const j of J){ for(const v of [].concat(j[key])) m.set(v,(m.get(v)||0)+1);} return [...m.entries()]; }
function init(){
  load();
  $("sTotal").textContent=J.length; $("sCos").textContent=new Set(J.map(j=>j.c)).size; $("sNew").textContent=J.filter(j=>j.n).length;
  const cats=counts("cat").sort((a,b)=>b[1]-a[1]);
  for(const [c,n] of cats){ const b=document.createElement("button"); b.type="button"; b.className="chip"; b.dataset.cat=c; b.innerHTML=`${esc(c)}<small>${n}</small>`; b.setAttribute("aria-pressed", S.cats.has(c)); b.onclick=()=>{S.cats.has(c)?S.cats.delete(c):S.cats.add(c); b.setAttribute("aria-pressed",S.cats.has(c)); go();}; $("cats").appendChild(b); }
  opts($("city"), counts("ci").sort((a,b)=>b[1]-a[1]));
  opts($("co"), counts("c").sort((a,b)=>a[0].localeCompare(b[0])));
  for(const [k,el] of [["sort","sort"],["exp","exp"],["city","city"],["co","co"]]){ const e=$(el); if([...e.options].some(o=>o.value===S[k])) e.value=S[k]; else S[k]= k==="sort"?"fit":""; e.onchange=()=>{S[k]=e.value; go();}; }
  $("onlyNew").checked=!!S.onlyNew; $("onlyNew").onchange=e=>{S.onlyNew=e.target.checked; go();};
  let t; $("q").oninput=e=>{clearTimeout(t); t=setTimeout(()=>{S.q=e.target.value.trim().toLowerCase(); go();},120);};
  $("manual").innerHTML=DATA.manual.map(([n,u])=>`<a href="${esc(u)}" target="_blank" rel="noopener">${esc(n)} ↗</a>`).join("");
  const th=$("theme"); let cur=null; try{cur=localStorage.getItem("jb-theme");}catch(e){}
  if(cur) document.documentElement.dataset.theme=cur;
  th.onclick=()=>{const dark=matchMedia("(prefers-color-scheme: dark)").matches; const now=document.documentElement.dataset.theme||(dark?"dark":"light"); const nx=now==="dark"?"light":"dark"; document.documentElement.dataset.theme=nx; try{localStorage.setItem("jb-theme",nx);}catch(e){}};
  go();
}
function go(){
  save();
  let r=J.filter(j=>(!S.cats.size||S.cats.has(j.cat)) && (!S.exp||j.e===S.exp) && (!S.city||j.ci.includes(S.city)) && (!S.co||j.c===S.co) && (!S.onlyNew||j.n) && (!S.q||j.s.includes(S.q)));
  if(S.sort==="new") r.sort((a,b)=>(b.p||b.f).localeCompare(a.p||a.f)||b.f.localeCompare(a.f));
  else if(S.sort==="co") r.sort((a,b)=>a.c.localeCompare(b.c)||b.sc-a.sc);
  else r.sort((a,b)=>b.sc-a.sc||(b.p||"").localeCompare(a.p||""));
  $("count").textContent=`Showing ${r.length} of ${J.length} roles`;
  const out=r.slice(0,1500).map(j=>{
    const cls=j.sc>=70?"hi":j.sc>=50?"mid":"lo";
    const yrs=j.y===null?"Experience not stated":`Asks ${j.y}+ yrs`;
    return `<article class="job"><div class="fit ${cls}">${j.sc}<small>FIT</small></div>
<div><a class="t" href="${esc(j.u)}" target="_blank" rel="noopener">${j.n?'<span class="new">NEW</span>':''}${esc(j.t)}</a><div class="co"><b>${esc(j.c)}</b> · ${esc(j.ci.join(", "))}</div></div>
<div class="act"><a class="btn" href="${esc(j.a)}" target="_blank" rel="noopener">Apply</a></div>
<div class="meta"><span class="tag cat">${esc(j.cat)}</span><span class="tag">${esc(yrs)}</span>${j.l!=="Not specified"?`<span class="tag">${esc(j.l)}</span>`:""}${j.p?`<span class="tag">Posted ${esc(j.p)}</span>`:""}</div>
${j.k?`<div class="sk">Matches: ${esc(j.k)}</div>`:""}</article>`;}).join("");
  $("list").innerHTML=out||'<div class="empty">No roles match these filters.</div>';
}
init();
</script></body></html>"""


def write_site(jobs, out, missing, found, n_companies):
    e = html.escape
    data_jobs = []
    for j in jobs:
        data_jobs.append({
            "sc": j["score"], "c": j["company"], "t": j["title"], "cat": j["category"],
            "l": j["level"], "y": j["years"], "e": exp_bucket(j["years"]),
            "ci": j["cities"], "k": j["skills"], "p": j["posted"],
            "f": j["first_seen"], "n": bool(j.get("new")), "u": j["url"],
            "a": j["apply_url"] or j["url"],
            "s": " ".join([j["title"], j["company"], j["category"], j["skills"],
                           " ".join(j["cities"]), j["location"]]).lower(),
        })
    manual = [[n, u] for n, u in MANUAL_LINKS.items() if n.split(" ")[0] not in found]
    data = {"jobs": data_jobs, "manual": manual}
    miss = [m for m in missing if m not in MANUAL_LINKS]
    plural = lambda n, w: f"{n} {w}{'' if n == 1 else 's'}"
    miss_html = ("<details><summary>%s with no public job feed we could find</summary>"
                 "<p>%s</p></details>" % (plural(len(miss), "company").replace("companys", "companies"),
                                          e(", ".join(miss)))) if miss else ""
    warns = sorted(set(WARNINGS))
    warn_html = ("<details><summary>%s unreachable this run</summary><p>%s</p></details>"
                 % (plural(len(warns), "source"), e("; ".join(warns)))) if warns else ""
    page = (PAGE.replace("__NCOMP__", str(round(n_companies + len(MANUAL_LINKS), -1)))
                .replace("__UPDATED__", NOW.astimezone(IST).strftime("%d %b, %I:%M %p"))
                .replace("__MISSING__", miss_html).replace("__WARN__", warn_html)
                .replace("__DATA__", json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                         .replace("</", "<\\/")))
    (out / "index.html").write_text(page, encoding="utf-8")
    (out / ".nojekyll").write_text("")


# =============================================================================
# Main
# =============================================================================

def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def main():
    ap = argparse.ArgumentParser(description="Free SWE job board for India product companies")
    ap.add_argument("--out", default="site", help="folder for the website (index.html, jobs.csv)")
    ap.add_argument("--state", default="state", help="folder for cached state between runs")
    ap.add_argument("--remote", action="store_true", help="also include remote roles open to India")
    ap.add_argument("--rediscover", action="store_true", help="re-check every company's job platform")
    args = ap.parse_args()

    out, state = Path(args.out), Path(args.state)
    out.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)

    cache = load_json(state / "ats_cache.json", {})
    DETAILS.update(load_json(state / "details_cache.json", {}))
    seen = load_json(state / "seen_jobs.json", {})
    if isinstance(seen, list):     # older format
        seen = {u: [NOW.isoformat(timespec="seconds")] * 2 for u in seen}
    meta = load_json(state / "meta.json", {})
    baseline = meta.setdefault("first_run", NOW.isoformat(timespec="seconds"))

    print("First run: discovering each company's job board (a few minutes)…" if not cache
          else "Fetching live openings…")
    raw, found, missing, n_companies = collect(cache, args.rediscover)
    jobs = filter_jobs(raw, args.remote)

    # A job is NEW if it appeared after the very first scan and within NEW_HOURS.
    now_s = NOW.isoformat(timespec="seconds")
    for j in jobs:
        first, _ = seen.get(j["url"], [now_s, now_s])
        seen[j["url"]] = [first, now_s]
        j["first_seen"] = first[:10]
        age = NOW - datetime.fromisoformat(first)
        j["new"] = first > baseline and age < timedelta(hours=NEW_HOURS)
    # forget jobs not seen for a week, and cached details not used for a week
    week_ago = (NOW - timedelta(days=7)).isoformat(timespec="seconds")
    seen = {u: v for u, v in seen.items() if v[1] >= week_ago}
    details = {k: v for k, v in DETAILS.items() if v.get("t", "") >= week_ago}

    jobs.sort(key=lambda j: (-j["score"], j["company"]))
    (state / "ats_cache.json").write_text(json.dumps(cache, indent=1, sort_keys=True))
    (state / "details_cache.json").write_text(json.dumps(details, ensure_ascii=False))
    (state / "seen_jobs.json").write_text(json.dumps(seen))
    (state / "meta.json").write_text(json.dumps(meta))
    write_csv(jobs, out / "jobs.csv")
    write_site(jobs, out, missing, found, n_companies)

    print(f"Scanned {len(raw)} postings from {len(found)} companies.")
    print(f"{len(jobs)} matching roles at {len({j['company'] for j in jobs})} companies "
          f"({sum(1 for j in jobs if j['new'])} new in the last {NEW_HOURS}h).")
    for j in jobs[:10]:
        print(f"  {j['score']:>3}  {j['company']:<22} {j['title'][:60]}")
    if WARNINGS:
        print(f"{len(WARNINGS)} sources unreachable (listed on the page).")
    print(f"Website: {(out / 'index.html').resolve()}")


if __name__ == "__main__":
    main()