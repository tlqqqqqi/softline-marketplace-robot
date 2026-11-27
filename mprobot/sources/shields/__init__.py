"""Deterministic JS-challenge solvers (pure Python, no network): hash/proof-of-work cookies only.

No logins, no CAPTCHAs. Each solver recognises its challenge page, computes the cookie the page's
script would set and raises a typed `TransportError` subclass when the page is not understood, so a
plugin solves once, retries once and otherwise fails the run with a clear error.
"""
