# Pages for Google's OAuth consent screen

Google will not let an app go to production without a homepage and a privacy policy on a
domain you own (and has an optional terms page). These three static pages are those:

- `index.html`   the homepage (also links the other two)
- `privacy.html` the privacy policy
- `terms.html`   the terms of service
- `style.css`    shared styling; no scripts, no external requests

Before uploading: replace `[CONTACT EMAIL]` (once per page) with an address you are happy to
show publicly. Host all four files in one folder on the domain you register as the
authorized domain, so the three URLs share it. These describe the app as it is built:
read-only, one user, data kept in the owner's private database. If that changes, change
the pages first.
