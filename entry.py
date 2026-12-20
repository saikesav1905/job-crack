"""
Automated Job-Hunting Workflow -> Streamlit app
(port of the n8n workflow). Click "Run now" to run the whole pipeline.
"""
import base64
import json
import re
import time
from urllib.parse import quote, quote_plus

import requests
import streamlit as st
from bs4 import BeautifulSoup
from google.auth.transport.requests import Request
from google.oauth2 import service_account

st.set_page_config(page_title="Job Hunter", page_icon="🤖", layout="wide")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
RESULT_HEADERS = ["Title", "Company", "Location", "Link", "Score", "Description", "Cover Letter"]

PROMPT = """You are an assistant that helps match candidates to job opportunities. Your task is to review my resume (attached as a PDF), then analyze both the resume and job description to calculate a job matching score (1-100). Additionally, create a cover letter based on my resume and the job description. The cover letter should contain at least 2 paragraphs and should exclude the name, address, and signature sections from the beginning and end.

When using special characters like quotation marks ("), ensure they are properly escaped with a backslash. The output must be formatted as valid JSON that can be parsed without errors.

For example your response should be like: {"score": 80, "coverLetter": "sample cover letter" }

job_description: %s
"""

S = st.secrets  # see .streamlit/secrets.toml.example


# ---------------------------------------------------------------- Google
@st.cache_resource(ttl=3000)
def google_headers():
    creds = service_account.Credentials.from_service_account_info(
        dict(S["gcp_service_account"]),
        scopes=["https://www.googleapis.com/auth/spreadsheets",
                "https://www.googleapis.com/auth/drive.readonly"])
    creds.refresh(Request())
    return {"Authorization": f"Bearer {creds.token}"}


def download_resume():
    r = requests.get(f"https://www.googleapis.com/drive/v3/files/{S['RESUME_FILE_ID']}?alt=media",
                     headers=google_headers(), timeout=60)
    r.raise_for_status()
    return r.content


def sheet_rows(tab):
    r = requests.get(f"https://sheets.googleapis.com/v4/spreadsheets/{S['SHEET_ID']}/values/{quote(tab)}",
                     headers=google_headers(), timeout=60)
    r.raise_for_status()
    values = r.json().get("values", [])
    if not values:
        return []
    head = values[0]
    return [{h: (row[i] if i < len(row) else "") for i, h in enumerate(head)} for row in values[1:]]


def sheet_append(tab, rows):
    if not rows:
        return
    values = [[r.get(h, "") for h in RESULT_HEADERS] for r in rows]
    url = (f"https://sheets.googleapis.com/v4/spreadsheets/{S['SHEET_ID']}/values/"
           f"{quote(tab)}!A:G:append?valueInputOption=RAW&insertDataOption=INSERT_ROWS")
    requests.post(url, headers=google_headers(), json={"values": values}, timeout=60).raise_for_status()


# ---------------------------------------------------------- Search URL
def build_search_url(p):
    g = lambda k: (p.get(k) or "").strip()
    url = "https://www.linkedin.com/jobs/search/?f_TPR=r86400"
    if g("Keyword"):
        url += f"&keywords={quote_plus(g('Keyword'))}"
    if g("Location"):
        url += f"&location={quote_plus(g('Location'))}"
    exp = {"Internship": "1", "Entry level": "2", "Associate": "3",
           "Mid-Senior level": "4", "Director": "5", "Executive": "6"}
    if g("Experience Level"):
        url += "&f_E=" + ",".join(c for c in (exp.get(x.strip(), "") for x in g("Experience Level").split(",")) if c)
    rem = {"On-Site": "1", "Remote": "2", "Hybrid": "3"}
    if g("Remote"):
        url += "&f_WT=" + ",".join(c for c in (rem.get(x.strip(), "") for x in g("Remote").split(",")) if c)
    if g("Job Type"):
        url += "&f_JT=" + ",".join(t.strip()[:1].upper() for t in g("Job Type").split(","))
    if g("Easy Apply"):
        url += "&f_EA=true"
    return url


# ------------------------------------------------------------ Scraping
def get_html(url):
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, timeout=30)
    r.raise_for_status()
    return r.text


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


# -------------------------------------------------------------- Gemini
def evaluate(resume_b64, description):
    model = S.get("GEMINI_MODEL", "gemini-2.5-flash")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "contents": [{"parts": [
            {"text": PROMPT % description[:12000]},
            {"inline_data": {"mime_type": "application/pdf", "data": resume_b64}},
        ]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.4},
    }
    for attempt in range(3):
        r = requests.post(url, headers={"x-goog-api-key": S["GEMINI_API_KEY"]}, json=body, timeout=120)
        if r.status_code == 429:
            time.sleep(5 * (attempt + 1))
            continue
        r.raise_for_status()
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        out = json.loads(re.sub(r"```(?:json)?", "", text).strip())
        return int(float(out.get("score", 0))), out.get("coverLetter", "")
    raise RuntimeError("Gemini rate-limited")


# ------------------------------------------------------------ Telegram
def telegram(row):
    text = (f"Title: {row['Title']}\nCompany: {row['Company']}\nLocation: {row['Location']}\n"
            f"Job Score: {row['Score']}\nApply: {row['Link']}\n"
            f"Copy Cover Letter from here: {row['Cover Letter']}")[:4000]
    requests.post(f"https://api.telegram.org/bot{S['TELEGRAM_BOT_TOKEN']}/sendMessage",
                  json={"chat_id": S["TELEGRAM_CHAT_ID"], "text": text}, timeout=30)


# ------------------------------------------------------------------ UI
st.title("🤖 Automated Job Hunter")
st.caption("LinkedIn → Gemini score + cover letter → Google Sheet → Telegram")

with st.sidebar:
    max_jobs = st.slider("Max jobs per run", 1, 60, 15)
    delay = st.number_input("Wait between jobs (sec)", 0.0, 30.0, 2.0)
    min_score = st.slider("Telegram if score >", 0, 100, 50)
    send_tg = st.checkbox("Send Telegram alerts", value=True)
    up = st.file_uploader("Resume PDF (optional, overrides Drive)", type="pdf")

if st.button("▶️ Run now", type="primary"):
    try:
        with st.status("Running…", expanded=True) as status:
            resume = up.getvalue() if up else download_resume()
            resume_b64 = base64.b64encode(resume).decode()
            st.write("✅ Resume loaded")

            prefs = sheet_rows(S["FILTER_TAB"])
            if not prefs:
                st.error("Filter sheet has no rows.")
                st.stop()
            search_url = build_search_url(prefs[0])
            st.write("🔎 Search URL:", search_url)

            links = extract_links(get_html(search_url))
            st.write(f"📋 Found {len(links)} jobs")
            if not links:
                st.warning("No jobs found. LinkedIn may be blocking this server's IP (see notes).")

            already = {r.get("Link") for r in sheet_rows(S["RESULT_TAB"])}
            saved, bar = [], st.progress(0.0)
            todo = links[:max_jobs]

            for i, link in enumerate(todo, 1):
                try:
                    time.sleep(delay)
                    job = parse_job(get_html(link), link)
                    if not job["description"] or job["applyLink"] in already:
                        st.write(f"⏭️ Skipped {job['title'] or link[:50]}")
                        continue
                    score, cover = evaluate(resume_b64, job["description"])
                    row = {"Title": job["title"], "Company": job["company"], "Location": job["location"],
                           "Link": job["applyLink"], "Score": score,
                           "Description": job["description"][:45000], "Cover Letter": cover}
                    saved.append(row)
                    already.add(row["Link"])
                    st.write(f"{'🟢' if score > min_score else '⚪'} {score} — {row['Title']} @ {row['Company']}")
                    if send_tg and score > min_score:
                        telegram(row)
                except Exception as e:
                    st.write(f"❌ {link[:60]}… {e}")
                bar.progress(i / len(todo))

            sheet_append(S["RESULT_TAB"], saved)
            status.update(label=f"Done — {len(saved)} new jobs saved", state="complete")

        if saved:
            st.dataframe([{k: v for k, v in r.items() if k not in ("Description",)} for r in saved],
                         use_container_width=True)
    except Exception as e:
        st.exception(e)
