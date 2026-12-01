"""Match 4 web retrieval agent."""
import os
import sys

# Extra Python packages are shipped in their own image layer, outside the base image's
# site-packages, so the mandated base stays byte-for-byte untouched.
_EXTRA = os.environ.get("M4_SITE", "/opt/m4/site")
if os.path.isdir(_EXTRA) and _EXTRA not in sys.path:
    sys.path.append(_EXTRA)      # after the base image's own packages, so those always win
