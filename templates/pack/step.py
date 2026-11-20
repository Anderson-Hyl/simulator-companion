"""Procedures for <project>: named actions that own their UI steps and evidence. See references/packs.md."""
import os
import sys

from packkit import Blocked, drive, has, procedure, tree, until


def go_home(case, step):
    """Bring the app forward and wait for its home screen."""
    drive("phone", "activate", bundleId=os.environ["PHONE_BUNDLE"])
    until(lambda: has(tree("phone"), "Settings"), 15, Blocked("The home screen did not appear."))


PROCEDURES = {"go-home": go_home}


def main():
    name, case, step = sys.argv[1:]
    if name not in PROCEDURES:
        raise Blocked(f"Unknown procedure {name}.")
    PROCEDURES[name](case, step)


if __name__ == "__main__":
    procedure(main)
