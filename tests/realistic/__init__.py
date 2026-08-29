"""Separate post-Alpha realistic 1C benchmark assets."""

from __future__ import annotations

import os

if os.environ.get("ONEC_REALISTIC_SOURCE_PROFILE") == "owner-real-cf":
    from .runtime_performance import install_realistic_runtime_performance

    install_realistic_runtime_performance()
