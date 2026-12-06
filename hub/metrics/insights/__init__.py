"""The analysis behind the Posts and Weekly brief pages (moved from the posting app).

``text`` (tone, words, a post's features, "what works", reasons) and ``emotions`` (the NRC read)
are pure functions; ``posts`` loads the posting app's posts from this database and does the
per-platform scoring; ``brief`` builds a week's summary on demand.
"""
