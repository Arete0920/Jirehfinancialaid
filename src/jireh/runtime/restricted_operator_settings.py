"""Separate fictional operator profile; no customer routes or financial keys."""
from .restricted_config import read_restricted_config

_restricted = read_restricted_config(surface="operator")

from .settings import *  # noqa: F403,E402 — preserve ordinary runtime security defaults.
from .restricted_profiles import profile_settings  # noqa: E402

globals().update(profile_settings(_restricted))
