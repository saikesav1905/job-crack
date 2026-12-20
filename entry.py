"""
Automated Job-Hunting Workflow -> Cloudflare Python Worker
Port of the n8n workflow "Job_Application_Workflow.json".

Flow (same as n8n):
  Cron -> download resume (Drive) -> read prefs (Sheet "Filter")
       -> build LinkedIn search URL -> scrape job links
       -> for each job: fetch page -> parse -> Gemini (score + cover letter)
       -> save to Sheet "Result" -> if score > 50 send Telegram message
"""
import asyncio
import base64
import json
import re
import time
from urllib.parse import quote, quote_plus

from bs4 import BeautifulSoup
from js import Object, Uint8Array, crypto
from pyodide.ffi import to_js
from pyodide.http import pyfetch
from workers import Response, WorkerEntrypoint

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

RESULT_HEADERS = ["Title", "Company", "Location", "Link", "Score", "Description", "Cover Letter"]

PROMPT = """You are an assistant that helps match candidates to job opportunities. Your task is to review my resume (attached as a PDF), then analyze both the resume and job description to calculate a job matching score (1-100). Additionally, create a cover letter based on my resume and the job description. The cover letter should contain at least 2 paragraphs and should exclude the name, address, and signature sections from the beginning and end.

When using special characters like quotation marks ("), ensure they are properly escaped with a backslash. The output must be formatted as valid JSON that can be parsed without errors.

For example your response should be like: {"score": 80, "coverLetter": "sample cover letter" }

job_description: %s
"""


# ----------------------------------------------------------------------------
# Small HTTP helper (pyfetch = JS fetch under the hood)
# ----------------------------------------------------------------------------
async def http(method, url, headers=None, json_body=None, data=None):
    kwargs = {"method": method, "headers": headers or {}}
    if json_body is not None:
        kwargs["body"] = json.dumps(json_body)
        kwargs["headers"] = {**kwargs["headers"], "Content-Type": "application/json"}
    elif data is not None:
        kwargs["body"] = data
    return await pyfetch(url, **kwargs)


# ----------------------------------------------------------------------------
# Google auth (service account JWT signed with Web Crypto)
# ----------------------------------------------------------------------------
def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


async def google_token(env) -> str:
    sa = json.loads(env.GOOGLE_SERVICE_ACCOUNT)
    now = int(time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = _b64url(json.dumps({
        "iss": sa["client_email"],
        "scope": "https://www.googleapis.com/auth/spreadsheets "
                 "https://www.googleapis.com/auth/drive.readonly",
        "aud": "https://oauth2.googleapis.com/token",
        "iat": now,
        "exp": now + 3600,
    }).encode())
    signing_input = f"{header}.{claims}".encode()

    pem = re.sub(r"-----[A-Z ]+-----|\s", "", sa["private_key"])
    der = base64.b64decode(pem)

    algo = to_js({"name": "RSASSA-PKCS1-v1_5", "hash": "SHA-256"}, dict_converter=Object.fromEntries)
    key = await crypto.subtle.importKey(
        "pkcs8", Uint8Array.new(to_js(list(der))), algo, False, to_js(["sign"])
    )
    sig = await crypto.subtle.sign(algo, key, Uint8Array.new(to_js(list(signing_input))))
    signature = _b64url(bytes(Uint8Array.new(sig).to_py()))

    body = (
        "grant_type=" + quote("urn:ietf:params:oauth:grant-type:jwt-bearer")
        + "&assertion=" + f"{header}.{claims}.{signature}"
    )
    r = await http("POST", "https://oauth2.googleapis.com/token",
                   headers={"Content-Type": "application/x-www-form-urlencoded"}, data=body)
    j = await r.json()
    if "access_token" not in j:
        raise RuntimeError(f"Google auth failed: {j}")
    return j["access_token"]


# ----------------------------------------------------------------------------
# Google Drive / Sheets
# ----------------------------------------------------------------------------
async def download_resume(token, file_id) -> bytes:
    r = await http("GET", f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media",
                   headers={"Authorization": f"Bearer {token}"})
    if not r.ok:
        raise RuntimeError(f"Drive download failed {r.status}: {await r.string()}")
    return await r.bytes()


async def sheet_rows(token, sheet_id, tab):
    r = await http("GET",
                   f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{quote(tab)}",
                   headers={"Authorization": f"Bearer {token}"})
    j = await r.json()
    values = j.get("values", [])
    if not values:
        return []
    head = values[0]
    return [{h: (row[i] if i < len(row) else "") for i, h in enumerate(head)} for row in values[1:]]


async def sheet_append(token, sheet_id, tab, rows):
    if not rows:
        return
    values = [[r.get(h, "") for h in RESULT_HEADERS] for r in rows]
    url = (f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/"
           f"{quote(tab)}!A:G:append?valueInputOption=RAW&insertDataOption=INSERT_ROWS")
    r = await http("POST", url, headers={"Authorization": f"Bearer {token}"},
                   json_body={"values": values})
    if not r.ok:
        print("Sheet append failed", r.status, await r.string())


# ----------------------------------------------------------------------------
# "Create Search URL" node (ported from the n8n Code node)
# ----------------------------------------------------------------------------
def build_search_url(p: dict) -> str:
    g = lambda k: (p.get(k) or "").strip()
    url = "https://www.linkedin.com/jobs/search/?f_TPR=r86400"

    if g("Keyword"):
        url += f"&keywords={quote_plus(g('Keyword'))}"
    if g("Location"):
        url += f"&location={quote_plus(g('Location'))}"

    exp_map = {"Internship": "1", "Entry level": "2", "Associate": "3",
               "Mid-Senior level": "4", "Director": "5", "Executive": "6"}
    if g("Experience Level"):
        codes = [exp_map.get(x.strip(), "") for x in g("Experience Level").split(",")]
        url += "&f_E=" + ",".join(c for c in codes if c)

    remote_map = {"On-Site": "1", "Remote": "2", "Hybrid": "3"}
    if g("Remote"):
        codes = [remote_map.get(x.strip(), "") for x in g("Remote").split(",")]
        url += "&f_WT=" + ",".join(c for c in codes if c)

    if g("Job Type"):
        url += "&f_JT=" + ",".join(t.strip()[:1].upper() for t in g("Job Type").split(","))

    if g("Easy Apply"):
        url += "&f_EA=true"
    return url


# ----------------------------------------------------------------------------
# LinkedIn scraping
# ----------------------------------------------------------------------------
async def get_html(url):
    r = await http("GET", url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    if not r.ok:
        raise RuntimeError(f"HTTP {r.status} for {url[:80]}")
    return await r.string()


def extract_links(html):
    soup = BeautifulSoup(html, "html.parser")
    links = [a.get("href") for a in soup.select('ul.jobs-search__results-list li div a[class*="base-card"]')]
    return [l for l in links if l]


def _txt(soup, sel):
    el = soup.select_one(sel)
    return el.get_text(" ", strip=True) if el else ""


def parse_job(html, url):
    soup = BeautifulSoup(html, "html.parser")
    desc = re.sub(r"\s+", " ", _txt(soup, "div.description__text.description__text--rich"))
    urn = soup.select_one("a[data-item-type='semaphore']")
    jobid = (urn.get("data-semaphore-content-urn", "") if urn else "").split(":")[-1]
    if not jobid:
        m = re.search(r"-(\d{6,})\?", url) or re.search(r"/view/(\d+)", url)
        jobid = m.group(1) if m else ""
    return {
        "title": _txt(soup, "div h1"),
        "company": _txt(soup, "div span a"),
        "location": _txt(soup, "div span[class*='topcard__flavor topcard__flavor--bullet']"),
        "description": desc,
        "applyLink": f"https://www.linkedin.com/jobs/view/{jobid}" if jobid else url,
    }


# ----------------------------------------------------------------------------
# Gemini "AI Agent"
# ----------------------------------------------------------------------------
async def evaluate(env, resume_b64, description):
    model = getattr(env, "GEMINI_MODEL", None) or "gemini-2.5-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "contents": [{"parts": [
            {"text": PROMPT % description[:12000]},
            {"inline_data": {"mime_type": "application/pdf", "data": resume_b64}},
        ]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.4},
    }
    for attempt in range(3):
        r = await http("POST", url, headers={"x-goog-api-key": env.GEMINI_API_KEY}, json_body=body)
        if r.status == 429:
            await asyncio.sleep(5 * (attempt + 1))
            continue
        j = await r.json()
        try:
            text = j["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError):
            raise RuntimeError(f"Gemini error: {j}")
        text = re.sub(r"```(?:json)?", "", text).strip()   # same cleanup as "Edit Fields1"
        out = json.loads(text)
        return int(float(out.get("score", 0))), out.get("coverLetter", "")
    raise RuntimeError("Gemini rate-limited")


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------
async def telegram(env, row):
    text = (f"Title: {row['Title']}\nCompany: {row['Company']}\nLocation: {row['Location']}\n"
            f"Job Score: {row['Score']}\nApply: {row['Link']}\n"
            f"Copy Cover Letter from here: {row['Cover Letter']}")[:4000]
    await http("POST", f"https://api.telegram.org/bot{env.TELEGRAM_BOT_TOKEN}/sendMessage",
               json_body={"chat_id": env.TELEGRAM_CHAT_ID, "text": text})


# ----------------------------------------------------------------------------
# The whole workflow
# ----------------------------------------------------------------------------
async def run_workflow(env):
    max_jobs = int(getattr(env, "MAX_JOBS", None) or 15)
    delay = float(getattr(env, "WAIT_SECONDS", None) or 2)
    min_score = int(getattr(env, "MIN_SCORE", None) or 50)

    token = await google_token(env)

    resume = await download_resume(token, env.RESUME_FILE_ID)
    resume_b64 = base64.b64encode(resume).decode()

    prefs = await sheet_rows(token, env.SHEET_ID, env.FILTER_TAB)
    if not prefs:
        return {"error": "No rows in Filter sheet"}
    search_url = build_search_url(prefs[0])          # n8n used $input.first()

    links = extract_links(await get_html(search_url))
    already = {r.get("Link") for r in await sheet_rows(token, env.SHEET_ID, env.RESULT_TAB)}

    stats = {"search_url": search_url, "found": len(links), "processed": 0, "notified": 0, "errors": 0}
    to_save = []

    for link in links[:max_jobs]:
        try:
            await asyncio.sleep(delay)                                   # Wait node
            job = parse_job(await get_html(link), link)
            if not job["description"] or job["applyLink"] in already:
                continue
            score, cover = await evaluate(env, resume_b64, job["description"])
            row = {"Title": job["title"], "Company": job["company"], "Location": job["location"],
                   "Link": job["applyLink"], "Score": score, "Description": job["description"][:45000],
                   "Cover Letter": cover}
            to_save.append(row)
            already.add(row["Link"])
            stats["processed"] += 1
            if score > min_score:                                        # If node
                await telegram(env, row)
                stats["notified"] += 1
        except Exception as e:                                           # keep looping like n8n
            stats["errors"] += 1
            print("job failed:", link[:80], repr(e))

    await sheet_append(token, env.SHEET_ID, env.RESULT_TAB, to_save)
    print(json.dumps(stats))
    return stats


class Default(WorkerEntrypoint):
    # Cron trigger (see wrangler.jsonc)
    async def scheduled(self, controller, env, ctx):
        await run_workflow(self.env)

    # Manual trigger:  GET https://<worker>.workers.dev/?key=<RUN_KEY>
    async def fetch(self, request):
        if request.url.split("key=")[-1] != self.env.RUN_KEY:
            return Response("Unauthorized", status=401)
        stats = await run_workflow(self.env)
        return Response(json.dumps(stats, indent=2), headers={"Content-Type": "application/json"})
