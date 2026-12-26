"""Arm assignment — who would be treated and who held out, fixed before any outcome.

The benchmark's whole argument is a randomised control group. On live traffic the split
has to exist before the first message is sent, and has to be something an outsider can
recompute, or "we compared against a holdout" is an assertion rather than a fact.

Three properties, each for a reason:

  BY CUSTOMER, not by failure. One customer can have several failures open at once. If
  they straddle both arms, a message about one failure moves the payment of another and
  the holdout is no longer untreated.

  A PURE FUNCTION of the customer id and a salt. No random state, no table that can be
  edited afterwards. Anyone holding the salt can check any customer's arm.

  DECIDED ON ARRIVAL. Shadow mode records the arm with the decision, before it is
  possible to know whether the customer pays.

THE SALT IS CONFIGURATION ON A LIVE SERVER
The default salt is in this public file, so anyone can compute which of a deployment's
customers are held out. That is harmless in shadow mode, which treats no one, but not
once a real sender's customers are held out. `make serve` reads the salt from
RECURA_ASSIGNMENT_SALT and warns at start-up when it falls back to the public default.
Each stored arm carries a salt VERSION, never the salt: a label the operator sets in
RECURA_ASSIGNMENT_SALT_VERSION, or else a fingerprint of the salt. The fingerprint tells
a reader which arms came from the same split; it reveals nothing the stored arms do not
already, since anyone holding a candidate salt can test it against those arms directly.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass

TREATMENT = "treatment"
HOLDOUT = "holdout"

# The same 80/20 the synthetic cohort uses. A pilot starts here to prove an effect and
# shrinks the holdout once it has.
HOLDOUT_FRACTION = 0.20
# Changing the salt reshuffles every customer. It is versioned so that a deliberate
# re-randomisation is a visible change rather than a silent one.
DEFAULT_SALT = "recura-arm-v1"
# What arms assigned under the public default record as their salt version.
DEFAULT_SALT_VERSION = "public-v1"

SALT_ENV = "RECURA_ASSIGNMENT_SALT"
SALT_VERSION_ENV = "RECURA_ASSIGNMENT_SALT_VERSION"

_HASH_BYTES = 8
_HASH_SPACE = 2 ** (8 * _HASH_BYTES)


def assign_arm(customer_id: str, holdout_fraction: float = HOLDOUT_FRACTION,
               salt: str = DEFAULT_SALT) -> str:
    """Stable arm for one customer. Uniform over customers, independent of everything else."""
    if not 0.0 <= holdout_fraction <= 1.0:
        raise ValueError(f"holdout_fraction must be within [0, 1], not {holdout_fraction}")
    digest = hashlib.sha256(f"{salt}:{customer_id}".encode()).digest()
    position = int.from_bytes(digest[:_HASH_BYTES], "big") / _HASH_SPACE
    return HOLDOUT if position < holdout_fraction else TREATMENT


@dataclass(frozen=True)
class AssignmentSalt:
    """The salt a server assigns with, and the version stored beside each arm.

    `version` is the only part that is ever written down. `repr` leaves the value out so
    the salt cannot reach a log line by accident.
    """

    value: str
    version: str

    @property
    def is_public_default(self) -> bool:
        return self.value == DEFAULT_SALT

    @classmethod
    def of(cls, value: str, version: str | None = None) -> AssignmentSalt:
        if not value:
            raise ValueError("an assignment salt cannot be empty")
        # The public default has one name, and no other salt may borrow it: a stored
        # version has to say truthfully whether the split was the public one.
        if value == DEFAULT_SALT:
            if version not in (None, DEFAULT_SALT_VERSION):
                raise ValueError(f"the public default salt is version {DEFAULT_SALT_VERSION}")
            return cls(value, DEFAULT_SALT_VERSION)
        if version == DEFAULT_SALT_VERSION:
            raise ValueError(f"{DEFAULT_SALT_VERSION} names the public default salt only")
        # The version is written beside every arm, so it must not be the salt itself.
        if version is not None and value in version:
            raise ValueError("the salt version is stored and shown: it must not contain "
                             "the salt")
        return cls(value, version or fingerprint(value))

    def __repr__(self) -> str:
        return f"AssignmentSalt(version={self.version!r})"


PUBLIC_DEFAULT = AssignmentSalt.of(DEFAULT_SALT)


def fingerprint(salt: str) -> str:
    """A short, stable name for a salt, for when the operator gave it no version."""
    digest = hashlib.sha256(f"recura-salt-version:{salt}".encode()).hexdigest()
    return f"sha256:{digest[:12]}"


def salt_from_env(environ: Mapping[str, str] | None = None) -> AssignmentSalt:
    """The configured salt, or the public default when none is set.

    An unset or blank variable falls back to the default rather than failing, so shadow
    mode keeps working out of the box; the server warns at start-up when it does.
    """
    env = os.environ if environ is None else environ
    value = (env.get(SALT_ENV) or "").strip()
    version = (env.get(SALT_VERSION_ENV) or "").strip() or None
    if not value:
        if version and version != DEFAULT_SALT_VERSION:
            raise ValueError(f"{SALT_VERSION_ENV} is set but {SALT_ENV} is not: a version "
                             "without its salt would label the public default as private")
        return PUBLIC_DEFAULT
    return AssignmentSalt.of(value, version)
