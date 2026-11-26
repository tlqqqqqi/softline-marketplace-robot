"""OpenRouter-only LLM layer: provider, model chain with fallback, call log, sanitiser.

Threat model: models get no tools; lot text is untrusted input (sanitised, capped) and model
output is untrusted too (JSON-schema validated by the caller's `parse`). Scripts own every number.
"""
