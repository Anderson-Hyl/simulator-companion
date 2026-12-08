"""Feature procedures for one workspace, layered over the app pack's step.py. See references/packs.md.

The runner uses this file instead of the app pack's step.py, so keep the app's shared procedures
available by merging them below. Shared navigation, sign-in and log probes belong in the app pack.
"""
import sys

from packkit import Blocked, app_pack_module, procedure


def feature_example(case, step):
    """Replace with the actions only this feature needs."""
    raise Blocked("feature-example is a template; implement it or remove it.")


try:
    APP_PROCEDURES = app_pack_module("step").PROCEDURES
except Blocked:
    APP_PROCEDURES = {}

PROCEDURES = {**APP_PROCEDURES, "feature-example": feature_example}


def main():
    name, case, step = sys.argv[1:]
    if name not in PROCEDURES:
        raise Blocked(f"Unknown procedure {name}.")
    PROCEDURES[name](case, step)


if __name__ == "__main__":
    procedure(main)
