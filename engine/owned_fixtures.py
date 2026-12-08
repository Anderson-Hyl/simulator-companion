"""Receipts for feature adapters working under the target device locks."""
import hashlib
import json
import os
from pathlib import Path
import tempfile

from screen_evidence import ObservationUnavailable


def _path(directory, resource):
    return Path(directory) / (hashlib.sha256(resource.encode()).hexdigest() + ".json")


def _write(path, receipt):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        json.dump(receipt, tmp)
    Path(tmp.name).replace(path)


def record_created(resource):
    """Call only after confirming creation of this uniquely identified test resource."""
    if not isinstance(resource, str) or not resource.strip():
        raise ValueError("The test resource needs a stable ID.")
    path = _path(os.environ["E2E_FIXTURE_DIR"], resource)
    if not path.exists():
        _write(path, {"resource": resource, "createdIn": Path(os.environ["RUN_DIR"]).name})


def reserve_resolution(directory, resource, operation):
    if not isinstance(resource, str) or not resource.strip():
        raise ObservationUnavailable("The conflicting resource has no stable identity.")
    path = _path(directory, resource)
    if not path.is_file():
        raise ObservationUnavailable("The conflicting resource has no creation receipt from this engine.")
    receipt = json.loads(path.read_text())
    if receipt.get("resource") != resource or not receipt.get("createdIn"):
        raise ObservationUnavailable("The conflicting resource does not match the engine's receipt.")
    if receipt.get("pending"):
        raise ObservationUnavailable("The previous cleanup has no confirmed outcome. No cleanup was repeated.")
    _write(path, dict(receipt, pending=operation))


def confirm_resolution(directory, resource):
    path = _path(directory, resource)
    receipt = json.loads(path.read_text())
    receipt.pop("pending", None)
    _write(path, receipt)
