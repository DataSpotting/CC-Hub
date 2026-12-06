# CC-Hub

The operator's posting app, news curator and metrics app, merged into one repository
on the way to becoming one app (`docs/hub-plan.md`).

| Part | Code | Was | What it does |
|---|---|---|---|
| Posting | `hub/posting/` | CC-SocialPosting | Posts to Bluesky, Mastodon, Facebook, Instagram, Threads and Reddit on a schedule, and reads each post's numbers back |
| Curator | `hub/curator/` | CC-NewsCurator | Collects news, scores it with Ollama on the operator's PC, and drafts posts |
| Metrics | `hub/metrics/` | CC-CypherMetrics | YouTube and posting analytics: dashboards, the weekly brief, A/B lessons |

**Status: phase 1 of the plan.** The three parts share a repository and a package layout but
still run separately, as before. Their deploy files are kept in `legacy/` for reference, and
the running servers still deploy from the original repositories. The parts' own READMEs are
in `docs/<part>/README.md`.

Development: see `CLAUDE.md`.
