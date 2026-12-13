# registry api

the site-wide registry for casuconsulto.click. one record per
project, plus categories, stats, and now rows — readable by every
property on the site, writable by the record's owner. the hub is
consumer #1, not the landlord: its cards are one view over data
every other property can also pull. adding a project = adding a
record. no git commit, no deploy, no count bump, because counts are
computed and hand-bumped counts are how the hub went stale within a
day of being fixed (dec 2026, see SPEC.md).

live: https://api.casuconsulto.click/registry ·
preview: https://api.casuconsulto.click/registry-preview

## endpoints

reads are public, cors `*` (any property pulls), edge-cached
(`s-maxage` + `stale-while-revalidate`, ssr-kit contract), with
json/txt twins for dumb clients:

| route | what |
|---|---|
| `GET /registry` | manifest, html or json (`?format=json\|txt`) |
| `GET /registry/health` | ok + visible project count |
| `GET /registry/manifest.json` | manifest + endpoint map |
| `GET /registry/projects.json` / `.txt` | visible projects, computed counts |
| `GET /registry/projects/<id>.json` / `.txt` | one record, honest 404 |
| `GET /registry/github.json` / `.txt` | computed github rows (below) |
| `GET /registry/hub.json` | seed-shaped bundle `{updated, stats, categories, projects, now, githubOverrides, githubRows}` — the hub renderer eats this in one fetch |
| `GET /registry/categories.json` / `.txt` | the category set |
| `GET /registry/now.json` / `.txt` | the "right now" rows |
| `GET /registry/fragments/hub-cards.html` | ssr fragment: featured + cards, everything escaped |
| `GET /registry/v1/fragments/hub-cards.html` | versioned alias (the escape hatch) |
| `GET /registry/.deploy-token` | deployment driver token |

writes need `Authorization: Bearer <REGISTRY_WRITE_TOKEN>` and carry
no cors — they are server-side acts, not browser party tricks:

| route | what |
|---|---|
| `PUT /registry/projects/<id>` | upsert a record, schema-validated (required id/title/categories/status/summary, known categories only, http(s) urls only) |
| `DELETE /registry/projects/<id>` | soft-hide; the record survives, reads stop serving it |
| `PUT /registry/github-overrides/<repo>` | description/language override only — order is last activity, never an override |

## the github section is computed

public ozmos343 repos, minus repos linked from cards, minus
exclusions (`ozmos-343` superseded, `ozmos343` the profile readme),
newest push first. fetched server-side, cached 15 minutes in sqlite
(unauthenticated github allows 60 req/hr; we use about four), with
the last-good list retained past expiry: github down means stale
rows with `stale: true` stated in the payload, never a dead
registry. no snapshot at all + github down = empty rows + the error
stated, still 200. the records are the product; the computed section
degrades honestly or not at all.

## consumers

embed at render time, keep a last-good snapshot, serve stale on
registry error (ssr-kit contract). a registry outage should degrade
every property to yesterday's page, not a blank one. fragment markup
is the contract; pin the versioned url if you fear change, ride the
unversioned one if you trust us. (trust us.)

## running it

stdlib python 3 + sqlite. no dependencies, because dependencies are
just other people's outages with a package manager.

```
python3 app.py            # :8017, seeds data/registry.db from seed.json if empty
python3 -m unittest discover -s tests
```

env: `REGISTRY_PORT`, `REGISTRY_BASE`, `REGISTRY_DB`,
`REGISTRY_WRITE_TOKEN`, `REGISTRY_DEPLOY_TOKEN_FILE`,
`REGISTRY_SEED`, `REGISTRY_GITHUB_TTL`.

seeding is first-boot-only: if any record exists, `seed.json` is
ignored, so redeploys never clobber writes. the box db is the truth
after first boot; the seed is just the starter culture.

## deploying

through the deployment driver only (manifests in deploy-budget,
`registry` + `registry-preview`, service channel). a deployment
counts as successful when the driver-minted token is observed live
at `/.deploy-token`. preview instance first, always.
