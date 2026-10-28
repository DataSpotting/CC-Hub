# CC-CypherMetrics

Read-only analytics app; see README.md for the design decisions.

- Only this app writes to the metrics database. Other apps hand readings over HTTP.
- Schema changes are additive: new numbered file in `migrations/`, never edit an applied one.
- No JSON columns, no long-form metrics table.
- Conventions here were set without access to the curator's and posting app's
  CLAUDE.md files; reconcile with them when those are available.
- Tests: `pytest` (uses a throwaway MariaDB/MySQL server if installed).
