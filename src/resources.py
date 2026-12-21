"""Where Recura's reference files are: a source checkout, or the installed package.

From a checkout (`git clone`, `make install`) the contract, the config and the transcribed
code lists are read where they are committed, at the repository root, so editing
`policy.yaml` takes effect at once. An installed wheel (`pip install recura`) carries
copies of the same files inside the package, under `_bundled/`, put there at build time
by setup.py. Nothing here reads the environment or writes anything.
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path

_CHECKOUT = Path(__file__).resolve().parents[1]
BUNDLE_DIR = "_bundled"


def _is_checkout(root: Path) -> bool:
    return (root / "policy.yaml").is_file() and (root / "config").is_dir()


def data_root() -> Path:
    """The directory holding policy.yaml, config/ and data/."""
    if _is_checkout(_CHECKOUT):
        return _CHECKOUT
    return Path(str(files(__package__) / BUNDLE_DIR))


def data_path(*parts: str) -> Path:
    return data_root().joinpath(*parts)
