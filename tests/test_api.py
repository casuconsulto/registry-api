"""Contract tests for the registry api. stdlib unittest only.

translated from tests/spec/registry-api.ptest (tdd process, dec 13
2026). temp db seeded from the real seed.json, ephemeral port, dummy
token, stubbed github fetcher. never prod, never the network.
"""

import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app  # noqa: E402

TOKEN = "test-token-not-a-secret"

FAKE_REPOS = [
    {"name": "player", "description": "card-linked, must vanish",
     "language": "JavaScript", "url": "https://github.com/casuconsulto/player",
     "pushedAt": "2026-12-13T00:00:00Z", "visibility": "PUBLIC"},
    {"name": "ozmos-343", "description": "excluded",
     "language": "Python", "url": "https://github.com/casuconsulto/ozmos-343",
     "pushedAt": "2026-12-13T00:00:00Z", "visibility": "PUBLIC"},
    {"name": ".github", "description": "org profile repo, excluded",
     "language": None, "url": "https://github.com/casuconsulto/.github",
     "pushedAt": "2026-12-13T00:00:00Z", "visibility": "PUBLIC"},
    {"name": "older-repo", "description": "api description",
     "language": "Python", "url": "https://github.com/casuconsulto/older-repo",
     "pushedAt": "2026-01-01T00:00:00Z", "visibility": "PUBLIC"},
    {"name": "343-harness", "description": "api description, overridden",
     "language": "Go", "url": "https://github.com/casuconsulto/343-harness",
     "pushedAt": "2026-06-01T00:00:00Z", "visibility": "PUBLIC"},
    {"name": "secret-repo", "description": "private, must vanish",
     "language": "Python", "url": "https://github.com/casuconsulto/secret-repo",
     "pushedAt": "2026-12-13T00:00:00Z", "visibility": "PRIVATE"},
]


def valid_record(rid="test-widget", **over):
    rec = {
        "id": rid, "title": "test widget", "categories": ["systems"],
        "status": "Live — a test", "tone": "green",
        "summary": "a widget that exists to be tested.",
        "details": [], "tags": ["test"],
        "link": {"label": "open it", "url": "https://example.com/widget"},
        "featured": False,
    }
    rec.update(over)
    return rec


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = str(Path(cls.tmp.name) / "test.db")
        os.environ["REGISTRY_DB"] = cls.db
        os.environ["REGISTRY_WRITE_TOKEN"] = TOKEN
        app.github_fetcher = lambda: [dict(r) for r in FAKE_REPOS]
        app.connect().close()  # first boot: seeds
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.tmp.cleanup()

    def req(self, method, path, payload=None, token=None, headers=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(payload).encode() if payload is not None else None
        r = urllib.request.Request(url, data=data, method=method)
        if data:
            r.add_header("Content-Type", "application/json")
        if token:
            r.add_header("Authorization", f"Bearer {token}")
        for k, v in (headers or {}).items():
            r.add_header(k, v)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.headers, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read().decode()

    def jreq(self, method, path, payload=None, token=None, headers=None):
        code, hdrs, body = self.req(method, path, payload, token, headers)
        return code, hdrs, json.loads(body) if body else {}

    # seed ------------------------------------------------------------
    def test_seed_lands_once_and_never_clobbers(self):
        code, _h, data = self.jreq("GET", "/registry/projects.json")
        self.assertEqual(code, 200)
        self.assertGreaterEqual(data["count"], 36)
        code, _h, cats = self.jreq("GET", "/registry/categories.json")
        self.assertEqual(len(cats["categories"]), 6)
        # change a record, reboot (connect again), change survives
        code, _h, _b = self.jreq(
            "PUT", "/registry/projects/test-widget",
            valid_record(summary="changed by hand"), token=TOKEN)
        self.assertIn(code, (200, 201))
        app.connect().close()
        code, _h, rec = self.jreq("GET", "/registry/projects/test-widget.json")
        self.assertEqual(rec["summary"], "changed by hand")
        self.jreq("DELETE", "/registry/projects/test-widget", token=TOKEN)

    # manifest ----------------------------------------------------------
    def test_manifest_html_links_twins_and_json_negotiation(self):
        code, hdrs, body = self.req(
            "GET", "/registry", headers={"Accept": "text/html"})
        self.assertEqual(code, 200)
        self.assertIn("text/html", hdrs.get_content_type())
        self.assertIn('rel="alternate"', body)
        self.assertIn("/registry/manifest.json", body)
        code, _h, data = self.jreq("GET", "/registry?format=json")
        self.assertEqual(data["service"], "registry")
        self.assertIn("projects_json", data["endpoints"])
        code, _h, health = self.jreq("GET", "/registry/health")
        self.assertTrue(health["ok"])

    # projects ----------------------------------------------------------
    def test_projects_counts_computed_and_txt_twin(self):
        code, _h, data = self.jreq("GET", "/registry/projects.json")
        self.assertEqual(data["count"], len(data["projects"]))
        for cat, n in data["category_counts"].items():
            expect = sum(1 for p in data["projects"]
                         if cat in p["categories"])
            self.assertEqual(n, expect, cat)
        code, hdrs, body = self.req("GET", "/registry/projects.txt")
        self.assertEqual(code, 200)
        self.assertIn(data["projects"][0]["title"], body)

    def test_one_project_and_honest_404(self):
        code, _h, data = self.jreq("GET", "/registry/projects.json")
        pid = data["projects"][0]["id"]
        code, _h, rec = self.jreq("GET", f"/registry/projects/{pid}.json")
        self.assertEqual((code, rec["id"]), (200, pid))
        code, hdrs, err = self.jreq("GET", "/registry/projects/nope.json")
        self.assertEqual(code, 404)
        self.assertIn("manifest", err)
        self.assertIn("no-store", hdrs.get("Cache-Control", ""))

    # hub bundle --------------------------------------------------------
    def test_hub_bundle_seed_shaped(self):
        code, _h, bundle = self.jreq("GET", "/registry/hub.json")
        self.assertEqual(code, 200)
        for key in ("updated", "stats", "categories", "projects", "now",
                    "githubOverrides", "githubRows"):
            self.assertIn(key, bundle)
        self.assertRegex(bundle["updated"],
                         r"^[A-Z][a-z]{2} \d{1,2}, \d{4}$")
        self.assertGreaterEqual(len(bundle["projects"]), 36)
        self.assertGreaterEqual(len(bundle["githubOverrides"]), 17)
        pushed = [r["pushedAt"] for r in bundle["githubRows"]]
        self.assertEqual(pushed, sorted(pushed, reverse=True))

    # github ------------------------------------------------------------
    def test_github_rows_computed_overrides_copy_only(self):
        code, _h, data = self.jreq("GET", "/registry/github.json")
        names = [r["name"] for r in data["rows"]]
        self.assertNotIn("player", names)       # card-linked (seed card still links the
        # pre-transfer ozmos343 url; subtraction accepts either owner)
        self.assertNotIn("ozmos-343", names)    # exclusion
        self.assertNotIn(".github", names)      # exclusion
        self.assertNotIn("secret-repo", names)  # private
        self.assertEqual(names, ["343-harness", "older-repo"])
        harness = data["rows"][0]
        self.assertNotEqual(harness["description"],
                            "api description, overridden")
        self.assertEqual(harness["language"], "RUST")  # seeded override
        code, _h, body = self.req("GET", "/registry/github.txt")
        self.assertIn("343-harness", body)

    def test_github_down_serves_last_good_then_honest_empty(self):
        # warm the cache, then expire it and break the fetcher
        self.jreq("GET", "/registry/github.json")
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE github_cache SET fetched_at=?",
                     (time.time() - 100000,))
        conn.commit()
        conn.close()
        real = app.github_fetcher

        def boom():
            raise RuntimeError("github is having a day")
        app.github_fetcher = boom
        try:
            code, _h, data = self.jreq("GET", "/registry/github.json")
            self.assertEqual(code, 200)
            self.assertTrue(data["stale"])
            self.assertEqual([r["name"] for r in data["rows"]],
                             ["343-harness", "older-repo"])
            conn = sqlite3.connect(self.db)
            conn.execute("DELETE FROM github_cache")
            conn.commit()
            conn.close()
            code, _h, data = self.jreq("GET", "/registry/github.json")
            self.assertEqual(code, 200)
            self.assertEqual(data["rows"], [])
            self.assertIn("github_error", data)
            code, _h, projects = self.jreq("GET", "/registry/projects.json")
            self.assertGreaterEqual(projects["count"], 36)
        finally:
            app.github_fetcher = real

    # fragment ----------------------------------------------------------
    def test_fragment_escaped_cacheable_versioned(self):
        self.jreq("PUT", "/registry/projects/test-widget",
                  valid_record(summary="<script>alert(1)</script>"),
                  token=TOKEN)
        try:
            code, hdrs, body = self.req(
                "GET", "/registry/fragments/hub-cards.html")
            self.assertEqual(code, 200)
            self.assertIn("&lt;script&gt;", body)
            self.assertNotIn("<script>alert", body)
            cache = hdrs.get("Cache-Control", "")
            self.assertIn("s-maxage", cache)
            self.assertIn("stale-while-revalidate", cache)
            _c, _h, data = self.jreq("GET", "/registry/projects.json")
            self.assertEqual(body.count("data-card"), data["count"])
            code, _h, v1 = self.req(
                "GET", "/registry/v1/fragments/hub-cards.html")
            self.assertEqual((code, v1), (200, body))
        finally:
            self.jreq("DELETE", "/registry/projects/test-widget",
                      token=TOKEN)

    # writes ------------------------------------------------------------
    def test_writes_need_token(self):
        code, _h, _e = self.jreq("PUT", "/registry/projects/test-widget",
                                 valid_record())
        self.assertEqual(code, 401)
        code, _h, _e = self.jreq("DELETE", "/registry/projects/test-widget")
        self.assertEqual(code, 401)
        code, _h, _e = self.jreq("PUT", "/registry/projects/test-widget",
                                 valid_record(), token="wrong")
        self.assertEqual(code, 401)

    def test_upsert_validation(self):
        bad = valid_record()
        del bad["summary"]
        code, _h, err = self.jreq("PUT", "/registry/projects/test-widget",
                                  bad, token=TOKEN)
        self.assertEqual(code, 400)
        self.assertIn("summary", err["error"])
        code, _h, err = self.jreq(
            "PUT", "/registry/projects/test-widget",
            valid_record(categories=["nope"]), token=TOKEN)
        self.assertEqual(code, 400)
        code, _h, err = self.jreq(
            "PUT", "/registry/projects/test-widget",
            valid_record(link={"label": "x", "url": "javascript:alert(1)"}),
            token=TOKEN)
        self.assertEqual(code, 400)
        code, _h, err = self.jreq(
            "PUT", "/registry/projects/other-id", valid_record(), token=TOKEN)
        self.assertEqual(code, 400)  # id must match path
        code, hdrs, data = self.jreq(
            "PUT", "/registry/projects/test-widget", valid_record(),
            token=TOKEN)
        self.assertIn(code, (200, 201))
        self.assertIsNone(hdrs.get("Access-Control-Allow-Origin"))
        code, _h, rec = self.jreq("GET", "/registry/projects/test-widget.json")
        self.assertEqual(rec["title"], "test widget")
        self.jreq("DELETE", "/registry/projects/test-widget", token=TOKEN)

    def test_delete_soft_hides_reput_unhides(self):
        self.jreq("PUT", "/registry/projects/test-widget", valid_record(),
                  token=TOKEN)
        code, _h, _d = self.jreq("DELETE", "/registry/projects/test-widget",
                                 token=TOKEN)
        self.assertEqual(code, 200)
        code, _h, _e = self.jreq("GET", "/registry/projects/test-widget.json")
        self.assertEqual(code, 404)
        _c, _h, data = self.jreq("GET", "/registry/projects.json")
        self.assertNotIn("test-widget", [p["id"] for p in data["projects"]])
        self.jreq("PUT", "/registry/projects/test-widget", valid_record(),
                  token=TOKEN)
        code, _h, _r = self.jreq("GET", "/registry/projects/test-widget.json")
        self.assertEqual(code, 200)
        self.jreq("DELETE", "/registry/projects/test-widget", token=TOKEN)

    def test_override_refuses_non_copy_fields(self):
        code, _h, err = self.jreq(
            "PUT", "/registry/github-overrides/older-repo",
            {"description": "x", "sort": 1}, token=TOKEN)
        self.assertEqual(code, 400)
        code, _h, _d = self.jreq(
            "PUT", "/registry/github-overrides/older-repo",
            {"description": "hand copy wins", "language": "PYTHON"},
            token=TOKEN)
        self.assertEqual(code, 200)
        code, _h, data = self.jreq("GET", "/registry/github.json")
        row = [r for r in data["rows"] if r["name"] == "older-repo"][0]
        self.assertEqual(row["description"], "hand copy wins")

    # cors + misc reads ---------------------------------------------------
    def test_public_reads_cors_star(self):
        for path in ("/registry/projects.json", "/registry/hub.json",
                     "/registry/github.json", "/registry/categories.json",
                     "/registry/now.json",
                     "/registry/fragments/hub-cards.html"):
            code, hdrs, _b = self.req("GET", path)
            self.assertEqual(code, 200, path)
            self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "*",
                             path)

    def test_categories_and_now(self):
        code, _h, cats = self.jreq("GET", "/registry/categories.json")
        self.assertEqual([c["id"] for c in cats["categories"]],
                         ["systems", "music", "games", "builds",
                          "service", "writing"])
        code, _h, now = self.jreq("GET", "/registry/now.json")
        self.assertGreaterEqual(len(now["now"]), 1)
        self.assertIn("title", now["now"][0])


if __name__ == "__main__":
    unittest.main()
