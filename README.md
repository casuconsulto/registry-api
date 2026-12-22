# registry-api

the project registry service for casuconsulto.click (a personal
site made of many small subdomains/projects). it holds one record
per project — title, summary, categories, status, links — plus
categories, stats, and "right now" rows, and serves them to every
page on the site that needs a project list. the site's hub page is
just one consumer of this data, not its owner. adding a project
means adding a record through the API; counts are computed from the
records, never maintained by hand.

live: https://api.casuconsulto.click/registry ·
preview (a separate test instance with its own database):
https://api.casuconsulto.click/registry-preview

## endpoints

reads are public, allow cross-origin requests from any site
(CORS `*`), and are edge-cached. most resources come in JSON and
plain-text twins, so simple clients without a JSON parser can still
read them:

| route | what |
|---|---|
| `GET /registry` | manifest, html or json (`?format=json\|txt`) |
| `GET /registry/health` | ok + visible project count |
| `GET /registry/manifest.json` | manifest + endpoint map |
| `GET /registry/projects.json` / `.txt` | visible projects, computed counts |
| `GET /registry/projects/<id>.json` / `.txt` | one record, honest 404 |
| `GET /registry/github.json` / `.txt` | computed github rows (below) |
| `GET /registry/hub.json` | one bundle `{updated, stats, categories, projects, now, githubOverrides, githubRows}` for the hub page renderer |
| `GET /registry/categories.json` / `.txt` | the category set |
| `GET /registry/now.json` / `.txt` | the "right now" rows |
| `GET /registry/fragments/hub-cards.html` | server-rendered html fragment: featured projects + cards, everything escaped |
| `GET /registry/v1/fragments/hub-cards.html` | versioned alias of the fragment |
| `GET /registry/.deploy-token` | deployment token (used to verify a deploy landed) |

writes require `Authorization: Bearer <REGISTRY_WRITE_TOKEN>` and
are meant to be made server-side:

| route | what |
|---|---|
| `PUT /registry/projects/<id>` | create/update a record, schema-validated (required id/title/categories/status/summary, known categories only, http(s) urls only) |
| `DELETE /registry/projects/<id>` | soft-hide; the record survives, reads stop serving it |
| `PUT /registry/github-overrides/<repo>` | description/language override only — ordering is always by last activity |

## the github section is computed

the registry also lists public GitHub repos (currently the
`ozmos343` account, named in `app.py`) that are not already linked
from a project record, newest push first. this list is computed at
request time and cached for 15 minutes in sqlite; if GitHub is
unreachable, the last good list is served with `stale: true` in the
payload instead of failing. with no cached list at all, the section
is empty and the error is stated in the payload — still a 200, so a
GitHub outage never takes the registry down.

## consuming it

pages that embed registry data should fetch at render time, keep a
last-good snapshot, and serve the snapshot if the registry errors —
an outage should degrade a page to yesterday's version, not a
blank one. the html fragment's markup is a contract; pin the
versioned `/v1/` url if you need it frozen.

## structure

- `app.py` — the whole service: Python 3 standard library + sqlite,
  no dependencies.
- `seed.json` — initial records, loaded only into an empty
  database.
- `SPEC.md` — design record: why the registry is site-wide, the
  decisions behind it, and the component contract.
- `tests/` — API tests.
- `registry.service`, `registry-preview.service` — systemd units
  for the live (port 8017) and preview (port 8018) instances.

## running it

```
python3 app.py            # port 8017, seeds data/registry.db from seed.json if empty
python3 -m unittest discover -s tests
```

environment variables: `REGISTRY_PORT`, `REGISTRY_BASE` (url
prefix, default `/registry`), `REGISTRY_DB`,
`REGISTRY_WRITE_TOKEN`, `REGISTRY_DEPLOY_TOKEN_FILE`,
`REGISTRY_SEED`, `REGISTRY_GITHUB_TTL`.

seeding is first-boot-only: if any record exists, `seed.json` is
ignored, so redeploys never overwrite records written through the
API. after first boot the database is the truth.

## deploying

the live instances are deployed with the site's own deployment
tooling (manifests live in the
[deploy-budget](https://github.com/casuconsulto/deploy-budget)
repo); a deploy counts as successful only when the new deploy
token is observed at `/.deploy-token`. the preview instance is
always updated before the live one.
