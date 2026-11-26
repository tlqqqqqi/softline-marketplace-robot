"""One module per platform. Each defines `DESCRIPTOR = SourceDescriptor(...)`; the registry finds it.

Modules whose name starts with `_` are helpers and are not scanned.
"""
