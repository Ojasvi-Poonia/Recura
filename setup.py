"""Build configuration that pyproject.toml cannot express on its own.

The code lives in `src/` and is imported as `src` from a checkout, so `make eval` and the
tests run as they always have. The wheel installs the same directory under the name
`recura`, which works because every import inside it is relative.

The reference files the runtime reads (the contract, config/, the transcribed code
lists) live at the repository root. `BuildWithData` copies them into the wheel under
`recura/_bundled/`, where src/resources.py finds them when there is no checkout.
"""

import shutil
from pathlib import Path

from setuptools import find_packages, setup
from setuptools.command.build_py import build_py

ROOT = Path(__file__).resolve().parent
BUNDLE = (
    "policy.yaml",
    "config",
    "data/razorpay_error_reasons.csv",
    "data/stripe_decline_codes.csv",
    "data/psp_codes",
    "data/samples",
)


class BuildWithData(build_py):
    def run(self):
        super().run()
        target = Path(self.build_lib) / "recura" / "_bundled"
        for item in BUNDLE:
            source = ROOT / item
            dest = target / item
            dest.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, dest, dirs_exist_ok=True)
            else:
                shutil.copy2(source, dest)


setup(
    package_dir={"recura": "src"},
    packages=["recura"] + [f"recura.{p}" for p in find_packages("src")],
    package_data={"recura": ["decide/prompts/*.md"]},
    cmdclass={"build_py": BuildWithData},
)
