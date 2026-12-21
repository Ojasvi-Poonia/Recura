"""Recura - the open-source decision and compliance layer for failed payments.

From a source checkout (imported as `src`), importing the package loads `.env` so that the
setup the README documents takes effect; real environment variables still win (see
src/env.py). Installed from a wheel (imported as `recura`), importing it reads no file and
changes no environment variable: configure it through the environment.
"""

__version__ = "0.2.0.dev0"

if __name__ == "src":
    from .env import load_env as _load_env

    _load_env()
