"""News curator: collects articles, scores them with a local LLM, learns from ratings.

Runs on the operator's own machine, not the droplet -- see README.md here and
the "News curator" section of the repository's CLAUDE.md. Nothing in this
package imports from ``app`` or ``services``: it has to install on a Windows
desktop that has neither MySQL nor the posting app's platform SDKs.
"""
