"""Fetchers for each kind of source. Each returns plain dataclasses; storing
them is ``curator.ingest``'s job, so a collector can be tested with nothing
but an ``httpx.MockTransport``."""
