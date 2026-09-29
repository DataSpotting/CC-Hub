"""News curator: collects articles, scores them with a local LLM, learns from ratings.

Runs on the operator's own machine, not the droplet -- see README.md and
CLAUDE.md at the repository root. Posting belongs to a separate app,
DataSpotting/CC-SocialPosting, on the droplet; this package shares no code
with it, so it installs on a Windows desktop with no MySQL or platform SDKs.
"""
