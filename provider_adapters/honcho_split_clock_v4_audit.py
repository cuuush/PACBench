"""Read-only verifier for the historical Honcho split-clock v4 condition."""
import json
from pacbench.provider_clock import LEGACY_LIBRARY_SHA256 as LIBRARY_SHA256
VERSION='honcho-wall-clock-v4'
SUPPORTED=(VERSION,)
CONFIG='provider-clock.json'
START_TOLERANCE_S=5

def load(root):
    config=json.loads((root/CONFIG).read_text())
    if config['version']!=VERSION or config['library_sha256']!=LIBRARY_SHA256:
        raise RuntimeError('Unrecognized historical split clock')
    return None,config

def verify_adoption(root, value, *, role):
    from .honcho_clock import _check_adoption
    _, config = load(root)
    return _check_adoption(root, config, value, role)


def audit_evidence(root, declared):
    from .honcho_clock import audit_evidence as verify_clock
    if declared != VERSION:
        return ['Honcho clock condition/version mismatch']
    return verify_clock(root, declared)
