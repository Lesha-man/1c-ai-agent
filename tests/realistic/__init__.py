"""Private-CF realistic benchmark package."""

from __future__ import annotations

import sys

from . import private_source as _private_source
from . import private_tasks as _private_tasks

# Compatibility aliases keep the already-reviewed runner independent of the removed
# public-source files. No pack/provenance file is present in the repository.
sys.modules[f"{__name__}.pack"] = _private_tasks
sys.modules[f"{__name__}.provenance"] = _private_source
