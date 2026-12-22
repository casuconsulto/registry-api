#!/usr/bin/env python3
"""registry api — the site-wide registry for casuconsulto.click.

one record per project, plus categories, stats, and now rows, served
to any property that wants to pull content or components from any
other project (SPEC.md; design settled dec 11, 2026 in
projects-hub/PROGRAMMATIC.md). the hub is consumer #1, not the owner:
its cards are one view over data every other property can also read.
adding a project = adding a record. counts are computed, never
stored, because hand-bumped counts are how we got here.

the github section is computed at request time (cached): public
casuconsulto repos minus repos linked from cards minus exclusions,
newest push first, description/language overrides applied. github
down means stale rows with the staleness stated, never a dead
registry — the records are the product, the computed section just
degrades honestly.

endpoints (BASE=/registry, preview BASE=/registry-preview):
  GET    /registry                          manifest (html/json)
  GET    /registry/health
  GET    /registry/manifest.json
  GET    /registry/projects.json|.txt       visible projects + counts
  GET    /registry/projects/<id>.json|.txt  one record, honest 404
  GET    /registry/github.json|.txt         computed github rows
  GET    /registry/hub.json                 seed-shaped bundle for hub
  GET    /registry/categories.json|.txt
  GET    /registry/now.json|.txt
  GET    /registry/fragments/hub-cards.html ssr fragment (escaped)
  GET    /registry/v1/fragments/hub-cards.html  versioned alias
  GET    /registry/.deploy-token            driver deploy token
  PUT    /registry/projects/<id>            upsert record (auth)
  DELETE /registry/projects/<id>            soft-hide record (auth)
  PUT    /registry/github-overrides/<repo>  copy override (auth)

env: REGISTRY_DB, REGISTRY_PORT (8017), REGISTRY_BASE (/registry),
REGISTRY_WRITE_TOKEN, REGISTRY_DEPLOY_TOKEN_FILE, REGISTRY_SEED,
REGISTRY_GITHUB_TTL (cache seconds, default 900).
stdlib only. the contract is the endpoints; the provider is a detail.
"""

import hmac
import html
import json
import os
import re
import sqlite3
import threading
import time
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

BASE = os.environ.get("REGISTRY_BASE", "/registry")
CENTRAL = ZoneInfo("America/Chicago")
VERSION = "1.0"
MAX_BODY_BYTES = 256 * 1024
GITHUB_USER = "casuconsulto"  # the org; /users/<org>/repos serves it
# repos deliberately kept off the hub: superseded + org profile repo.
GITHUB_EXCLUSIONS = ("ozmos-343", ".github")
# card records may still link pre-transfer ozmos343 urls (github
# redirects them to the org); both owners name the same repos, so
# card-linked subtraction and source detection accept either.
CARD_REPO_RE = re.compile(
    r"github\.com/(?:casuconsulto|ozmos343)/([^/?#]+)")
TONES = ("green", "amber", "plain")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    record_json TEXT NOT NULL,
    visible INTEGER NOT NULL DEFAULT 1,
    sort INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS github_overrides (
    repo TEXT PRIMARY KEY,
    description TEXT,
    language TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS github_cache (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    fetched_at REAL NOT NULL,
    repos_json TEXT NOT NULL
);
"""


def now_iso():
    """Current time in oz's timezone, isoformat with offset."""
    return datetime.now(CENTRAL).isoformat()


def db_path():
    env = os.environ.get("REGISTRY_DB")
    if env:
        return env
    return str(Path(__file__).resolve().parent / "data" / "registry.db")


def seed_path():
    env = os.environ.get("REGISTRY_SEED")
    if env:
        return env
    return str(Path(__file__).resolve().parent / "seed.json")


def connect(path=None):
    """Open the db, create schema, seed from seed.json if empty.

    seeding is first-boot-only: if any project record exists, the
    seed file is ignored, so redeploys never clobber writes. the box
    db is the truth after first boot; seed.json is just the starter
    culture.
    """
    path = path or db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.commit()
    _seed_if_empty(conn)
    return conn


def _seed_if_empty(conn):
    n = conn.execute("SELECT COUNT(*) c FROM projects").fetchone()["c"]
    if n:
        return
    p = Path(seed_path())
    if not p.is_file():
        return
    seed = json.loads(p.read_text())
    ts = now_iso()
    for key in ("categories", "stats", "now"):
        conn.execute("INSERT OR REPLACE INTO meta (key, value_json) "
                     "VALUES (?,?)", (key, json.dumps(seed.get(key) or [])))
    conn.execute("INSERT OR REPLACE INTO meta (key, value_json) "
                 "VALUES ('seed_updated',?)",
                 (json.dumps(seed.get("updated") or ""),))
    conn.execute("INSERT OR REPLACE INTO meta (key, value_json) "
                 "VALUES ('seeded_at',?)", (json.dumps(ts),))
    for i, rec in enumerate(seed.get("projects") or []):
        conn.execute(
            "INSERT INTO projects (id, record_json, visible, sort, "
            "created_at, updated_at) VALUES (?,?,1,?,?,?)",
            (rec["id"], json.dumps(rec), i, ts, ts))
    for repo, o in (seed.get("githubOverrides") or {}).items():
        conn.execute(
            "INSERT INTO github_overrides (repo, description, language, "
            "updated_at) VALUES (?,?,?,?)",
            (repo, o.get("description"), o.get("language"), ts))
    conn.commit()


def meta_get(conn, key, default=None):
    row = conn.execute("SELECT value_json FROM meta WHERE key=?",
                       (key,)).fetchone()
    return json.loads(row["value_json"]) if row else default


def visible_projects(conn):
    """Visible records in sort order, visible/sort fields attached."""
    rows = conn.execute(
        "SELECT * FROM projects WHERE visible=1 ORDER BY sort, id"
    ).fetchall()
    out = []
    for row in rows:
        rec = json.loads(row["record_json"])
        rec["visible"] = True
        rec["sort"] = row["sort"]
        out.append(rec)
    return out


def overrides_map(conn):
    rows = conn.execute("SELECT * FROM github_overrides").fetchall()
    return {r["repo"]: {"description": r["description"],
                        "language": r["language"]} for r in rows}


def card_links(rec):
    """A project's links as one list (mirror of hub cardLinks)."""
    if isinstance(rec.get("links"), list) and rec["links"]:
        return rec["links"]
    return [l for l in (rec.get("link"), rec.get("repo"))
            if l and l.get("url")]


def compute_github_rows(projects, overrides, repos):
    """Computed github rows; mirror of hub computeGithubRows.

    public repos minus card-linked minus exclusions, newest push
    first. overrides carry description/language only — order is last
    activity (oz, dec 13, 2026) and never an override's business.
    """
    card_repos = set()
    for rec in projects:
        for link in card_links(rec):
            m = CARD_REPO_RE.search(link.get("url") or "")
            if m:
                card_repos.add(m.group(1))
    rows = [r for r in repos
            if (not r.get("visibility") or r["visibility"] == "PUBLIC")
            and r["name"] not in card_repos
            and r["name"] not in GITHUB_EXCLUSIONS]
    rows.sort(key=lambda r: r.get("pushedAt") or "", reverse=True)
    out = []
    for r in rows:
        o = overrides.get(r["name"]) or {}
        language = o.get("language") or r.get("language")
        out.append({
            "name": r["name"],
            "language": str(language).upper() if language else "",
            "description": o.get("description") or r.get("description") or "",
            "url": r.get("url") or f"https://github.com/{GITHUB_USER}/{r['name']}",
            "pushedAt": r.get("pushedAt") or "",
        })
    return out


def fetch_github_repos():
    """Public repos from the github api, normalized to hub shape.

    unauthenticated: 60 req/hr. callers cache >=15min, so this runs
    at most ~4x/hr per instance and the limit is a rumor, not a wall.
    """
    url = (f"https://api.github.com/users/{GITHUB_USER}/repos"
           "?per_page=100&type=owner")
    repos = []
    while url:
        req = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "registry-api/1.0 (casuconsulto.click)",
        })
        with urllib.request.urlopen(req, timeout=10) as resp:
            page = json.loads(resp.read().decode())
            link = resp.headers.get("Link", "")
        for r in page:
            repos.append({
                "name": r["name"],
                "description": r.get("description"),
                "language": r.get("language"),
                "url": r.get("html_url"),
                "pushedAt": r.get("pushed_at") or "",
                "visibility": "PRIVATE" if r.get("private") else "PUBLIC",
            })
        m = re.search(r'<([^>]+)>;\s*rel="next"', link)
        url = m.group(1) if m else None
    return repos


# replaceable in tests; the network is not a test fixture.
github_fetcher = fetch_github_repos
_github_lock = threading.Lock()


def github_state(conn):
    """Repos + freshness: cache, last-good snapshot, or honest empty.

    returns {repos, stale, fetched_at, github_error?}. a fresh cache
    (< REGISTRY_GITHUB_TTL, default 900s) is served as-is; past that
    we refetch, and on failure the last-good list serves with
    stale=True. no snapshot + github down = empty + error stated.
    """
    ttl = int(os.environ.get("REGISTRY_GITHUB_TTL", "900"))
    row = conn.execute("SELECT * FROM github_cache WHERE id=1").fetchone()
    if row and time.time() - row["fetched_at"] < ttl:
        return {"repos": json.loads(row["repos_json"]), "stale": False,
                "fetched_at": row["fetched_at"]}
    with _github_lock:
        # another thread may have refreshed while we waited
        row = conn.execute(
            "SELECT * FROM github_cache WHERE id=1").fetchone()
        if row and time.time() - row["fetched_at"] < ttl:
            return {"repos": json.loads(row["repos_json"]), "stale": False,
                    "fetched_at": row["fetched_at"]}
        try:
            repos = github_fetcher()
        except Exception as exc:  # github down != registry down
            if row:
                return {"repos": json.loads(row["repos_json"]),
                        "stale": True, "fetched_at": row["fetched_at"],
                        "github_error": str(exc)}
            return {"repos": [], "stale": True, "fetched_at": None,
                    "github_error": str(exc)}
        fetched = time.time()
        conn.execute(
            "INSERT OR REPLACE INTO github_cache (id, fetched_at, "
            "repos_json) VALUES (1,?,?)", (fetched, json.dumps(repos)))
        conn.commit()
        return {"repos": repos, "stale": False, "fetched_at": fetched}


def github_payload(conn):
    """Computed rows + the freshness story, for json/txt/hub bundle."""
    projects = visible_projects(conn)
    state = github_state(conn)
    rows = compute_github_rows(projects, overrides_map(conn),
                               state["repos"])
    payload = {"rows": rows, "count": len(rows), "stale": state["stale"]}
    if state["fetched_at"]:
        payload["fetched_at"] = datetime.fromtimestamp(
            state["fetched_at"], CENTRAL).isoformat()
    if state.get("github_error"):
        payload["github_error"] = state["github_error"]
    return payload


def updated_label(conn):
    """Bundle `updated`: latest change date, seed format.

    the seed's own `updated` until a record actually changes after
    seeding; after that, the latest change date formatted the same
    way ("Dec 13, 2026") so consumers see one shape forever.
    """
    seeded_at = meta_get(conn, "seeded_at")
    latest = conn.execute(
        "SELECT MAX(updated_at) m FROM ("
        " SELECT updated_at FROM projects"
        " UNION ALL SELECT updated_at FROM github_overrides)"
    ).fetchone()["m"]
    if not latest or (seeded_at and latest <= seeded_at):
        return meta_get(conn, "seed_updated") or ""
    return datetime.fromisoformat(latest).strftime("%b %-d, %Y")


def hub_bundle(conn):
    """The seed-shaped bundle the hub renderer consumes in one fetch."""
    gh = github_payload(conn)
    return {
        "updated": updated_label(conn),
        "stats": meta_get(conn, "stats", []),
        "categories": meta_get(conn, "categories", []),
        "projects": visible_projects(conn),
        "now": meta_get(conn, "now", []),
        "githubOverrides": overrides_map(conn),
        "githubRows": gh["rows"],
        "githubStale": gh["stale"],
    }


# -- validation ---------------------------------------------------------

def _req_str(rec, key, max_len):
    v = rec.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ValueError(f"{key} is required")
    if len(v) > max_len:
        raise ValueError(f"{key} too long (max {max_len})")
    return v


def _check_link(link, where):
    if not isinstance(link, dict):
        raise ValueError(f"{where} must be an object with label and url")
    _req_str(link, "label", 200)
    url = _req_str(link, "url", 1000)
    if not re.match(r"^https?://", url):
        raise ValueError(f"{where}.url must be http(s), got {url!r}")


def validate_project(rec, path_id, known_categories):
    """Validate the governed fields; editorial extras pass through.

    schema is governed centrally, content is owned per project — so
    unknown fields ride along, but required fields, known categories,
    and http(s)-only urls are checked at the door, every time.
    """
    if not isinstance(rec, dict) or not rec:
        raise ValueError("record must be a json object")
    rid = _req_str(rec, "id", 100)
    if not ID_RE.match(rid):
        raise ValueError(f"id must be a slug, got {rid!r}")
    if rid != path_id:
        raise ValueError(f"id {rid!r} does not match path id {path_id!r}")
    _req_str(rec, "title", 300)
    _req_str(rec, "status", 300)
    _req_str(rec, "summary", 4000)
    cats = rec.get("categories")
    if not isinstance(cats, list) or not cats or not all(
            isinstance(c, str) for c in cats):
        raise ValueError("categories is required (non-empty list)")
    unknown = [c for c in cats if c not in known_categories]
    if unknown:
        raise ValueError(
            f"unknown categories {unknown}; known: {known_categories}")
    if rec.get("tone") is not None and rec["tone"] not in TONES:
        raise ValueError(f"tone must be one of {TONES}")
    for key in ("details", "tags"):
        v = rec.get(key)
        if v is not None and (not isinstance(v, list) or not all(
                isinstance(i, str) for i in v)):
            raise ValueError(f"{key} must be a list of strings")
    for key in ("link", "repo"):
        if rec.get(key) is not None:
            _check_link(rec[key], key)
    if rec.get("links") is not None:
        if not isinstance(rec["links"], list):
            raise ValueError("links must be a list")
        for i, link in enumerate(rec["links"]):
            _check_link(link, f"links[{i}]")
    for key in ("featured", "visible"):
        if rec.get(key) is not None and not isinstance(rec[key], bool):
            raise ValueError(f"{key} must be a boolean")
    if rec.get("sort") is not None and (
            isinstance(rec["sort"], bool)
            or not isinstance(rec["sort"], int)):
        raise ValueError("sort must be an integer")
    if rec.get("searchText") is not None and not isinstance(
            rec["searchText"], str):
        raise ValueError("searchText must be a string")
    return rec


def validate_override(payload):
    """Description/language only. order never sneaks back in here."""
    if not isinstance(payload, dict) or not payload:
        raise ValueError("override must be a json object")
    extra = set(payload) - {"description", "language"}
    if extra:
        raise ValueError(
            f"overrides carry description/language only, not {sorted(extra)}")
    out = {}
    for key, cap in (("description", 1000), ("language", 100)):
        v = payload.get(key)
        if v is not None:
            if not isinstance(v, str) or len(v) > cap:
                raise ValueError(f"{key} must be a string (max {cap})")
            out[key] = v
    if not out:
        raise ValueError("nothing to override")
    return out


# -- rendering ----------------------------------------------------------

def esc(s):
    """escapeHtml, ssr-kit contract: no field is 'probably fine'."""
    return html.escape("" if s is None else str(s), quote=True)


ARROW_SVG = ('<svg width="15" height="15" viewBox="0 0 24 24" fill="none" '
             'stroke="currentColor" stroke-width="2.4" '
             'stroke-linecap="round" stroke-linejoin="round" '
             'aria-hidden="true"><path d="M7 17 17 7"/>'
             '<path d="M9 7h8v8"/></svg>')


def _cat_labels(categories, rec):
    labels = {c["id"]: c["label"] for c in categories}
    return [labels.get(c, c) for c in rec.get("categories") or []]


def _search_text(categories, rec):
    if rec.get("searchText"):
        return rec["searchText"]
    links = card_links(rec)
    parts = [rec.get("title"), rec.get("status"), rec.get("summary")]
    parts += rec.get("details") or []
    parts += rec.get("tags") or []
    parts += _cat_labels(categories, rec)
    if links:
        parts.append(links[0].get("label"))
    if any(CARD_REPO_RE.search(l.get("url") or "") for l in links):
        parts.append("source github")
    return " ".join(p for p in parts if p).lower()


def _badge(rec, indent):
    symbol = ("● " if rec.get("tone") == "green"
              else "◆ " if rec.get("tone") == "amber" else "◇ ")
    cls = ("badge" + (" amber" if rec.get("tone") == "amber"
                      else " plain" if rec.get("tone") == "plain" else ""))
    return f'{indent}<span class="{cls}">{esc(symbol + (rec.get("status") or ""))}</span>'


def _tags(rec, indent):
    lines = [indent + '<div class="tags">']
    for t in rec.get("tags") or []:
        lines.append(f'{indent}  <span class="tag">{esc(t)}</span>')
    lines.append(indent + "</div>")
    return lines


def _link(link, indent):
    if not link or not link.get("url"):
        return None
    return (f'{indent}<a class="proj-link" href="{esc(link["url"])}" '
            f'target="_blank" rel="noopener">{ARROW_SVG}'
            f'{esc(link.get("label"))}</a>')


def render_card(categories, rec, num):
    """One grid card; markup mirrors the hub renderer's renderCard."""
    lines = [
        f'      <article class="card" data-card="" '
        f'data-cat="{esc(" ".join(rec.get("categories") or []))}" '
        f'data-search="{esc(_search_text(categories, rec))}">',
        '        <div class="card-top">',
        _badge(rec, "          "),
        f'          <span class="num">{num:02d}</span>',
        "        </div>",
        f'        <h3>{esc(rec.get("title"))}</h3>',
        f'        <p>{esc(rec.get("summary"))}</p>',
        '        <div class="detail">',
    ]
    for d in rec.get("details") or []:
        lines.append(f"          <p>{esc(d)}</p>")
    for link in card_links(rec):
        rendered = _link(link, "          ")
        if rendered:
            lines.append(rendered)
    lines += _tags(rec, "          ")
    lines += ["        </div>", "      </article>"]
    return lines


def render_featured(categories, rec):
    """The featured article; mirrors the hub renderer's shape."""
    lines = [
        f'      <article class="featured" data-card="" '
        f'data-cat="{esc(" ".join(rec.get("categories") or []))}" '
        f'data-search="{esc(_search_text(categories, rec))}">',
        "        <div>",
        _badge(rec, "          "),
        f'          <h3>{esc(rec.get("title"))}</h3>',
        f'          <p>{esc(rec.get("summary"))}</p>',
    ]
    for d in rec.get("details") or []:
        lines.append(f"          <p>{esc(d)}</p>")
    for link in card_links(rec):
        rendered = _link(link, "          ")
        if rendered:
            lines.append(rendered)
    lines += _tags(rec, "          ")
    lines += [
        "        </div>",
        "        <div>",
        '          <ul class="fact-list" aria-label="Project facts">',
        f'            <li><b>Status</b><span>{esc(rec.get("status"))}</span></li>',
        f'            <li><b>Filed under</b><span>'
        f'{esc(", ".join(_cat_labels(categories, rec)))}</span></li>',
        f'            <li><b>Contains</b><span>'
        f'{esc(" · ".join(rec.get("tags") or []))}</span></li>',
        "          </ul>",
        "        </div>",
        "      </article>",
    ]
    return lines


def hub_cards_fragment(conn):
    """The hub-cards fragment: featured + grid, all fields escaped.

    fragment markup is the contract (dec 11): consumers embed this
    at render time and keep a last-good snapshot for when we are
    down. data endpoints are linked at the foot, per ssr-kit.
    """
    categories = meta_get(conn, "categories", [])
    projects = visible_projects(conn)
    lines = [
        '<section class="registry-hub-cards" '
        'data-registry-fragment="hub-cards" data-version="1">',
    ]
    for i, rec in enumerate(projects):
        if rec.get("featured"):
            lines += render_featured(categories, rec)
        else:
            lines += render_card(categories, rec, i + 1)
    lines.append(
        f'  <p><small>from the <a href="{BASE}">registry</a> · '
        f'<a href="{BASE}/projects.json">projects json</a> · '
        f'<a href="{BASE}/projects.txt">projects txt</a> · '
        f'<a href="{BASE}/hub.json">hub bundle</a></small></p>')
    lines.append("</section>")
    return "\n".join(lines) + "\n"


def projects_txt(projects):
    lines = [f"registry projects — {len(projects)} visible", ""]
    for rec in projects:
        lines.append(f"{rec['title']} [{rec['id']}]")
        lines.append(f"  {rec.get('status') or ''} · "
                     f"{', '.join(rec.get('categories') or [])}")
        lines.append(f"  {rec.get('summary') or ''}")
        for link in card_links(rec):
            lines.append(f"  {link.get('label')}: {link.get('url')}")
        lines.append("")
    return "\n".join(lines)


def project_txt(rec):
    return projects_txt([rec])


def github_txt(payload):
    lines = [f"github rows — {payload['count']} computed"
             + (" (stale: last-good snapshot)" if payload["stale"] else ""),
             ""]
    for r in payload["rows"]:
        lines.append(f"{r['name']} [{r['language']}] {r['pushedAt']}")
        if r["description"]:
            lines.append(f"  {r['description']}")
        lines.append(f"  {r['url']}")
    return "\n".join(lines) + "\n"


# -- http ---------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "registry-api/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        import sys
        sys.stderr.write("%s %s\n" % (self.command,
                                      urlparse(self.path).path))

    def _send(self, code, body, content_type, cache=False, cors=False):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if cors:
            # public reads: any property pulls (dec 11). writes get
            # no cors header at all; they are server-side acts.
            self.send_header("Access-Control-Allow-Origin", "*")
        if cache:
            # ssr-kit edge contract: cdn holds the copy, stale
            # absorbs short outages. errors never take this path.
            self.send_header(
                "Cache-Control",
                "public, max-age=60, s-maxage=300, "
                "stale-while-revalidate=600")
        else:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, code, obj, cache=False, cors=True):
        self._send(code, json.dumps(obj, ensure_ascii=False, indent=1),
                   "application/json; charset=utf-8",
                   cache=cache, cors=cors)

    def _err(self, code, msg):
        # honest failure, no-store: yesterday's fire, never in amber.
        self._json(code, {"error": msg,
                          "manifest": f"{BASE}/manifest.json"})

    def _authed(self):
        """True/False, or None when writes are not configured."""
        token = os.environ.get("REGISTRY_WRITE_TOKEN")
        if not token:
            return None
        auth = self.headers.get("Authorization", "")
        supplied = auth[7:] if auth.startswith("Bearer ") else ""
        return bool(supplied) and hmac.compare_digest(supplied, token)

    def _require_auth(self):
        authed = self._authed()
        if authed is None:
            self._err(503, "writes not configured")
            return False
        if not authed:
            self._err(401, "bearer token required")
            return False
        return True

    def _body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length > MAX_BODY_BYTES:
            raise ValueError("body too large")
        raw = self.rfile.read(length) if length else b""
        return json.loads(raw or b"{}")

    # -- reads ---------------------------------------------------------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)
        conn = connect()
        try:
            self._get(conn, path, qs)
        finally:
            conn.close()

    def _manifest(self, conn):
        projects = visible_projects(conn)
        return {
            "service": "registry",
            "version": VERSION,
            "description": "the site-wide registry for "
                           "casuconsulto.click: one record per "
                           "project, readable by every property, "
                           "writable by its owner. the hub is "
                           "consumer #1, not the landlord.",
            "projects": len(projects),
            "categories": [c["id"] for c in
                           meta_get(conn, "categories", [])],
            "updated": updated_label(conn),
            "endpoints": {
                "projects_json": f"{BASE}/projects.json",
                "projects_txt": f"{BASE}/projects.txt",
                "project_json": f"{BASE}/projects/<id>.json",
                "project_txt": f"{BASE}/projects/<id>.txt",
                "github_json": f"{BASE}/github.json",
                "github_txt": f"{BASE}/github.txt",
                "hub_json": f"{BASE}/hub.json",
                "categories_json": f"{BASE}/categories.json",
                "now_json": f"{BASE}/now.json",
                "hub_cards_fragment": f"{BASE}/fragments/hub-cards.html",
                "hub_cards_fragment_v1":
                    f"{BASE}/v1/fragments/hub-cards.html",
                "health": f"{BASE}/health",
            },
        }

    def _get(self, conn, path, qs):
        fmt = qs.get("format", [""])[0]
        if path == f"{BASE}/.deploy-token":
            token_file = (os.environ.get("REGISTRY_DEPLOY_TOKEN_FILE")
                          or str(Path(__file__).resolve().parent
                                 / ".deploy-token"))
            p = Path(token_file)
            if p.is_file():
                return self._send(200, p.read_text().strip() + "\n",
                                  "text/plain; charset=utf-8", cors=True)
            return self._err(404, "no deploy token")
        if path == f"{BASE}/health":
            n = conn.execute(
                "SELECT COUNT(*) c FROM projects WHERE visible=1"
            ).fetchone()["c"]
            return self._json(200, {"ok": True, "service": "registry",
                                    "projects": n})
        if path in (BASE, f"{BASE}/manifest.json"):
            manifest = self._manifest(conn)
            wants_html = ("text/html" in self.headers.get("Accept", "")
                          and path == BASE and fmt not in ("json", "txt"))
            if wants_html:
                links = "\n".join(
                    f'<li><a href="{esc(v.split(" ")[0])}">{esc(k)}</a></li>'
                    for k, v in manifest["endpoints"].items())
                page = (
                    "<!doctype html><html><head><meta charset=utf-8>"
                    "<title>registry</title>"
                    f'<link rel="alternate" type="application/json" '
                    f'href="{BASE}/manifest.json">'
                    f'<link rel="alternate" type="text/plain" '
                    f'href="{BASE}/projects.txt"></head><body>'
                    "<h1>registry</h1>"
                    f"<p>{esc(manifest['description'])}</p>"
                    f"<p>{manifest['projects']} projects, updated "
                    f"{esc(manifest['updated'])}. counts computed, "
                    "never hand-bumped; we have seen where that road "
                    "goes and it goes stale within a day.</p>"
                    f"<ul>{links}</ul></body></html>")
                return self._send(200, page, "text/html; charset=utf-8",
                                  cache=True, cors=True)
            if fmt == "txt":
                body = (f"registry — {manifest['description']}\n"
                        f"{manifest['projects']} projects, updated "
                        f"{manifest['updated']}\n\n" + "\n".join(
                            f"{k}: {v}" for k, v in
                            manifest["endpoints"].items()) + "\n")
                return self._send(200, body, "text/plain; charset=utf-8",
                                  cache=True, cors=True)
            return self._json(200, manifest, cache=True)
        if path in (f"{BASE}/projects.json", f"{BASE}/projects.txt",
                    f"{BASE}/projects"):
            projects = visible_projects(conn)
            if path.endswith(".txt") or fmt == "txt":
                return self._send(200, projects_txt(projects),
                                  "text/plain; charset=utf-8",
                                  cache=True, cors=True)
            counts = {}
            for rec in projects:
                for c in rec.get("categories") or []:
                    counts[c] = counts.get(c, 0) + 1
            return self._json(200, {
                "projects": projects,
                "count": len(projects),
                "category_counts": counts,
                "updated": updated_label(conn),
            }, cache=True)
        m = re.fullmatch(rf"{BASE}/projects/([a-z0-9][a-z0-9-]*)\.(json|txt)",
                         path)
        if m:
            pid, ext = m.groups()
            row = conn.execute(
                "SELECT * FROM projects WHERE id=? AND visible=1",
                (pid,)).fetchone()
            if row is None:
                return self._err(404, f"no such project: {pid}")
            rec = json.loads(row["record_json"])
            rec["visible"] = True
            rec["sort"] = row["sort"]
            if ext == "txt" or fmt == "txt":
                return self._send(200, project_txt(rec),
                                  "text/plain; charset=utf-8",
                                  cache=True, cors=True)
            return self._json(200, rec, cache=True)
        if path in (f"{BASE}/github.json", f"{BASE}/github.txt",
                    f"{BASE}/github"):
            payload = github_payload(conn)
            if path.endswith(".txt") or fmt == "txt":
                return self._send(200, github_txt(payload),
                                  "text/plain; charset=utf-8",
                                  cache=True, cors=True)
            return self._json(200, payload, cache=True)
        if path == f"{BASE}/hub.json":
            return self._json(200, hub_bundle(conn), cache=True)
        if path in (f"{BASE}/categories.json", f"{BASE}/categories.txt",
                    f"{BASE}/categories"):
            cats = meta_get(conn, "categories", [])
            if path.endswith(".txt") or fmt == "txt":
                body = "\n".join(f"{c['id']}: {c['label']}" for c in cats)
                return self._send(200, body + "\n",
                                  "text/plain; charset=utf-8",
                                  cache=True, cors=True)
            return self._json(200, {"categories": cats}, cache=True)
        if path in (f"{BASE}/now.json", f"{BASE}/now.txt", f"{BASE}/now"):
            now = meta_get(conn, "now", [])
            if path.endswith(".txt") or fmt == "txt":
                body = "\n\n".join(
                    f"{r.get('label', '')}: {r.get('title', '')}\n"
                    f"{r.get('text', '')}" for r in now)
                return self._send(200, body + "\n",
                                  "text/plain; charset=utf-8",
                                  cache=True, cors=True)
            return self._json(200, {"now": now}, cache=True)
        if path in (f"{BASE}/fragments/hub-cards.html",
                    f"{BASE}/v1/fragments/hub-cards.html"):
            return self._send(200, hub_cards_fragment(conn),
                              "text/html; charset=utf-8",
                              cache=True, cors=True)
        return self._err(404, "no such route")

    # -- writes --------------------------------------------------------
    def do_PUT(self):
        self._write("PUT")

    def do_DELETE(self):
        self._write("DELETE")

    def _write(self, method):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if not self._require_auth():
            return
        payload = {}
        if method == "PUT":
            try:
                payload = self._body()
            except (ValueError, json.JSONDecodeError) as exc:
                return self._err(400, str(exc))
        conn = connect()
        try:
            self._write_inner(conn, method, path, payload)
        except ValueError as exc:
            conn.rollback()
            self._err(400, str(exc))
        finally:
            conn.close()

    def _write_inner(self, conn, method, path, payload):
        m = re.fullmatch(rf"{BASE}/projects/([a-z0-9][a-z0-9-]*)", path)
        if m and method == "PUT":
            pid = m.group(1)
            known = [c["id"] for c in meta_get(conn, "categories", [])]
            rec = validate_project(payload, pid, known)
            row = conn.execute("SELECT * FROM projects WHERE id=?",
                               (pid,)).fetchone()
            ts = now_iso()
            sort = rec.get("sort")
            if sort is None:
                sort = row["sort"] if row else conn.execute(
                    "SELECT COALESCE(MAX(sort),-1)+1 n FROM projects"
                ).fetchone()["n"]
            visible = 0 if rec.get("visible") is False else 1
            stored = {k: v for k, v in rec.items()
                      if k not in ("visible", "sort")}
            conn.execute(
                "INSERT INTO projects (id, record_json, visible, sort, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET record_json=excluded."
                "record_json, visible=excluded.visible, "
                "sort=excluded.sort, updated_at=excluded.updated_at",
                (pid, json.dumps(stored), visible, sort,
                 row["created_at"] if row else ts, ts))
            conn.commit()
            out = dict(stored, visible=bool(visible), sort=sort)
            return self._json(201 if row is None else 200, {
                "recorded": out,
                "confirmation": f"project {pid} recorded",
            }, cors=False)
        if m and method == "DELETE":
            pid = m.group(1)
            cur = conn.execute(
                "UPDATE projects SET visible=0, updated_at=? WHERE id=?",
                (now_iso(), pid))
            conn.commit()
            if cur.rowcount == 0:
                return self._err(404, f"no such project: {pid}")
            return self._json(200, {
                "confirmation": f"project {pid} hidden (soft delete; "
                                "the record survives)",
            }, cors=False)
        m = re.fullmatch(rf"{BASE}/github-overrides/({REPO_RE.pattern[1:-1]})",
                         path)
        if m and method == "PUT":
            repo = m.group(1)
            override = validate_override(payload)
            row = conn.execute(
                "SELECT * FROM github_overrides WHERE repo=?",
                (repo,)).fetchone()
            description = override.get(
                "description", row["description"] if row else None)
            language = override.get(
                "language", row["language"] if row else None)
            conn.execute(
                "INSERT OR REPLACE INTO github_overrides (repo, "
                "description, language, updated_at) VALUES (?,?,?,?)",
                (repo, description, language, now_iso()))
            conn.commit()
            return self._json(200, {
                "recorded": {"repo": repo, "description": description,
                             "language": language},
                "confirmation": f"github override for {repo} recorded",
            }, cors=False)
        return self._err(404, "no such route")


def main():
    port = int(os.environ.get("REGISTRY_PORT", "8017"))
    connect().close()  # schema + seed before first request
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
