import os as _os
from pathlib import Path as _Path

__version__ = "2.12.1"

# Beta builds ship a `beta` marker file next to the package (see build.yml); developers set CHC_BETA=1.
# Features that are not ready for everyone (Auto-chart) exist only when this is on.
BETA = _os.environ.get("CHC_BETA") == "1" or _Path(__file__).with_name("beta").is_file()

# A beta build is a separate app that runs next to the stable one: its own name, data folder, secret store and port,
# no update checks and no usage statistics. (build.yml gives the installers the same names.)
PRODUCT_NAME = "Clone Hero Companion Beta" if BETA else "Clone Hero Companion"
APP_ID = "CloneHeroCompanionBeta" if BETA else "CloneHeroCompanion"      # folders, secret service, window class
DEFAULT_PORT = 47833 if BETA else 47823      # outside the ten ports the stable app may fall back to (47823-47832)
DISPLAY_VERSION = __version__ + "-beta" if BETA and "-beta" not in __version__ else __version__


def brand(text: str) -> str:
    """User-visible text with the product's name; unchanged in stable builds."""
    if not BETA:
        return text
    return text.replace("Clone Hero Companion Beta", "Clone Hero Companion").replace("Clone Hero Companion", PRODUCT_NAME)
