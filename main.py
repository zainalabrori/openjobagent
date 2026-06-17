from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi import Request, Form
from apscheduler.schedulers.background import BackgroundScheduler
from openai import OpenAI
from dotenv import load_dotenv
import httpx
import os
import sqlite3
import uvicorn

load_dotenv()

client = OpenAI(
    api_key=os.getenv("OPENROUTER_API_KEY"),
    base_url="https://openrouter.ai/api/v1"
)

conn = sqlite3.connect(
    "jobs.db",
    check_same_thread=False
)

cur = conn.cursor()

cur.execute("""
CREATE TABLE IF NOT EXISTS jobs(
    id INTEGER PRIMARY KEY,
    title TEXT,
    company TEXT,
    source TEXT,
    url TEXT UNIQUE,
    description TEXT
)
""")
try:
    cur.execute("ALTER TABLE jobs ADD COLUMN description TEXT")
except sqlite3.OperationalError:
    pass
try:
    cur.execute("ALTER TABLE jobs ADD COLUMN saved INTEGER DEFAULT 0")
except sqlite3.OperationalError:
    pass
try:
    cur.execute("ALTER TABLE jobs ADD COLUMN status TEXT")
except sqlite3.OperationalError:
    pass

my_skills = [
    "Python",
    "Linux",
    "PostgreSQL"
]

job_text = """
Need Python,
Docker,
Linux
"""

HEADERS = {"User-Agent": "Mozilla/5.0"}

SCRAPERS = {}

def scraper(name):
    def wrapper(fn):
        SCRAPERS[name] = fn
        return fn
    return wrapper

@scraper("remoteok")
def scrape_remoteok():
    res = httpx.get("https://remoteok.com/remote-dev-jobs.json", headers=HEADERS)
    data = res.json()
    results = []
    for item in data:
        if not isinstance(item, dict) or "position" not in item:
            continue
        title = item.get("position")
        company = item.get("company")
        url = item.get("url") or item.get("apply_url")
        description = item.get("description", "")
        if title and company and url:
            results.append((title.strip(), company.strip(), "remoteok", url.strip(), description.strip()))
        if len(results) >= 10:
            break
    return results

@scraper("remotive")
def scrape_remotive():
    res = httpx.get("https://remotive.com/api/remote-jobs", headers=HEADERS)
    data = res.json()
    results = []
    for item in data.get("jobs", []):
        title = item.get("title")
        company = item.get("company_name")
        url = item.get("url")
        description = item.get("description", "")
        if title and company and url:
            results.append((title.strip(), company.strip(), "remotive", url.strip(), description.strip()))
        if len(results) >= 10:
            break
    return results

@scraper("jobicy")
def scrape_jobicy():
    res = httpx.get("https://jobicy.com/api/v2/remote-jobs?count=20", headers=HEADERS)
    data = res.json()
    results = []
    for item in data.get("jobs", []):
        title = item.get("jobTitle")
        company = item.get("companyName")
        url = item.get("url")
        description = item.get("jobDescription", "")
        if title and company and url:
            results.append((title.strip(), company.strip(), "jobicy", url.strip(), description.strip()))
        if len(results) >= 10:
            break
    return results

scheduler = BackgroundScheduler()

def scrape_all():
    all_jobs = []
    for name, fn in SCRAPERS.items():
        try:
            print(f"Scraping {name}...")
            jobs = fn()
            print(f"  got {len(jobs)} jobs")
            all_jobs.extend(jobs)
        except Exception as e:
            print(f"  error: {e}")
    return all_jobs

def job():
    print("Checking jobs")
    new_jobs = 0
    for title, company, source, url, description in scrape_all():
        existing = cur.execute("SELECT id, description FROM jobs WHERE url = ?", (url,)).fetchone()
        if not existing:
            cur.execute(
                "INSERT INTO jobs(title, company, source, url, description) VALUES(?, ?, ?, ?, ?)",
                (title, company, source, url, description),
            )
            new_jobs += 1
        elif existing[1] is None and description:
            cur.execute("UPDATE jobs SET description = ? WHERE id = ?", (description, existing[0]))
    conn.commit()
    print(f"Inserted {new_jobs} new jobs")

def backfill_descriptions():
    missing = cur.execute("SELECT id, url FROM jobs WHERE description IS NULL").fetchall()
    if not missing:
        return
    print(f"Backfilling {len(missing)} job descriptions...")
    for name, fn in SCRAPERS.items():
        try:
            for title, company, source, url, description in fn():
                if description and url in {u for _, u in missing}:
                    cur.execute("UPDATE jobs SET description = ? WHERE url = ?", (description, url))
        except Exception as e:
            print(f"  backfill {name} error: {e}")
    conn.commit()
    print("Backfill complete")

@asynccontextmanager
async def lifespan(app: FastAPI):
    backfill_descriptions()
    scheduler.start()
    scheduler.add_job(
        job,
        "interval",
        minutes=1
    )
    yield
    conn.close()

app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

@app.get("/")
def root():
    return {"status": "ok"}

@app.get("/dashboard")
def dashboard(request: Request, q: str | None = None, source: str | None = None, saved: str | None = None, status: str | None = None):
    query = "SELECT id, title, company, source, url, saved, status FROM jobs"
    params = []
    conditions = []
    if q:
        conditions.append("(title LIKE ? OR company LIKE ?)")
        params.extend([f"%{q}%", f"%{q}%"])
    if source:
        conditions.append("source = ?")
        params.append(source)
    if saved == "1":
        conditions.append("saved = 1")
    if status:
        if status == "none":
            conditions.append("(status IS NULL OR status = '')")
        else:
            conditions.append("status = ?")
            params.append(status)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY id DESC"

    rows = cur.execute(query, params).fetchall()
    jobs = [{"id": i, "title": t, "company": c, "source": s, "url": u, "saved": bool(sv), "status": st or ""} for i, t, c, s, u, sv, st in rows]
    sources = cur.execute("SELECT DISTINCT source FROM jobs ORDER BY source").fetchall()
    return templates.TemplateResponse(request, "jobs.html", {"jobs": jobs, "sources": [s[0] for s in sources], "q": q or "", "selected_source": source or "", "saved_filter": saved or "", "status_filter": status or ""})

@app.post("/dashboard/{job_id}/status")
def update_status(job_id: int, status: str = Form(""), next: str = Form("/dashboard")):
    status_val = status if status else None
    cur.execute("UPDATE jobs SET status = ? WHERE id = ?", (status_val, job_id))
    conn.commit()
    from starlette.responses import RedirectResponse
    return RedirectResponse(url=next, status_code=303)

@app.post("/dashboard/{job_id}/save")
def toggle_save(job_id: int, next: str = Form("/dashboard")):
    cur.execute("UPDATE jobs SET saved = CASE WHEN saved THEN 0 ELSE 1 END WHERE id = ?", (job_id,))
    conn.commit()
    from starlette.responses import RedirectResponse
    return RedirectResponse(url=next, status_code=303)

@app.get("/dashboard/{job_id}")
def job_detail(request: Request, job_id: int):
    row = cur.execute("SELECT id, title, company, source, url, description, saved, status FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        return templates.TemplateResponse(request, "job_detail.html", {"job": None, "error": "Job not found"}, status_code=404)
    job = {"id": row[0], "title": row[1], "company": row[2], "source": row[3], "url": row[4], "description": row[5], "saved": bool(row[6]), "status": row[7] or ""}
    return templates.TemplateResponse(request, "job_detail.html", {"job": job})

@app.get("/jobs")
def list_jobs():
    rows = cur.execute("SELECT title, company, source, url FROM jobs ORDER BY id DESC").fetchall()
    return [{"title": t, "company": c, "source": s, "url": u} for t, c, s, u in rows]

@app.get("/match")
def match():
    score = 0
    for skill in my_skills:
        if skill.lower() in job_text.lower():
            score += 1
    return {"score": score, "total": len(my_skills)}

if __name__ == "__main__":
    jobs = scrape_all()
    for title, company, source, url, _ in jobs:
        print(f"[{source}] {title} @ {company}")

    score = 0

    for skill in my_skills:
        if skill.lower() in job_text.lower():
            score += 1

    print(score)

    response = client.chat.completions.create(
        model="openrouter/free",
        messages=[
            {
                "role": "user",
                "content": "Say hello from OpenRouter"
            }
        ]
    )

    print(response.choices[0].message.content)

    uvicorn.run(app)
