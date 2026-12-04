"""Source identity of the isolated current-provider cohort, never old run labels."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile

MEMCAL_REVISION = 'e67b8d912484b5b4317dafcff4d60fc975194d8e'
MEMCAL_VERSION = '0.8.11'
MEMCAL_WEEK_CONDITION = 'pizza-week-0.8.12-f9f8b96'
MEMCAL_WEEK_REVISION = 'f9f8b96c72625febe6677cf73a94702e024d171d'
MEMCAL_WEEK_TREE = '048234bec3fa206abc0c4b68a92413ad2ec0c521'
MEMCAL_WEEK_VERSION = '0.8.12'
MEMCAL_REVIEW_CONDITION = 'wiki-supersession-review-da58057-v1'
MEMCAL_REVIEW_REVISION = 'da58057eb00f79082dfcf8f59baa264267c83ca1'
MEMCAL_CONTEXT_CONDITION = 'wiki-context-review-dac7214-v1'
MEMCAL_CONTEXT_REVISION = 'dac7214006b84ec364ecbcd9472daca7db588a25'
MEMCAL_OPERATIONS_CONDITION = 'wiki-preference-operations-review-c19d216-v1'
MEMCAL_OPERATIONS_REVISION = 'c19d216a7e5dd3913f69ab79c24d2d339bacef16'
LEGACY_MEMOS_MODEL_CACHE = Path('/workspace/shared/pacbench-memos-models')
HINDSIGHT_PG0_INSTALLATION = Path('vendor/venv-hindsight/share/pg0-0.16.1')


def memcal_pin():
    condition=os.environ.get('PACBENCH_MEMCAL_CONDITION','stable-0.8.11')
    if condition=='stable-0.8.11':
        return condition,MEMCAL_REVISION,MEMCAL_VERSION
    if condition==MEMCAL_WEEK_CONDITION:
        return condition,MEMCAL_WEEK_REVISION,MEMCAL_WEEK_VERSION
    if condition==MEMCAL_REVIEW_CONDITION:
        return condition,MEMCAL_REVIEW_REVISION,'0.8.12'
    if condition==MEMCAL_CONTEXT_CONDITION:
        return condition,MEMCAL_CONTEXT_REVISION,'0.8.12'
    if condition==MEMCAL_OPERATIONS_CONDITION:
        return condition,MEMCAL_OPERATIONS_REVISION,'0.8.12'
    raise RuntimeError('Unknown Memcal source condition')


def memcal_week_pin():
    selected = memcal_pin()
    if selected[1] not in (MEMCAL_REVISION, MEMCAL_WEEK_REVISION):
        raise ValueError('MemCal Week requires a qualified product revision')
    return selected


def memcal_source(repo: Path) -> Path:
    override = os.environ.get('PACBENCH_MEMCAL_SRC', '').strip()
    if override:
        return Path(override).expanduser().resolve()
    local = repo / 'vendor/memcal'
    if os.path.lexists(local):
        return local
    legacy = repo.parent / 'memcal-stable-20261113'
    if (legacy / '.git').exists():
        revision = subprocess.run(['git', '-C', str(legacy), 'rev-parse', 'HEAD'],
                                  capture_output=True, text=True, check=False)
        if revision.returncode == 0 and revision.stdout.strip() == memcal_pin()[1]:
            return legacy
    return local


def verify_memcal_source(repo: Path) -> dict:
    condition,revision,version=memcal_pin()
    root = memcal_source(repo)
    top = subprocess.check_output(['git', '-C', str(root), 'rev-parse', '--show-toplevel'], text=True).strip()
    actual = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
    if Path(top).resolve() != root.resolve() or actual != revision:
        raise RuntimeError('Memcal source differs from the selected stable release')
    if subprocess.check_output(['git', '-C', str(root), 'status', '--porcelain'], text=True).strip():
        raise RuntimeError('Selected Memcal release has working tree changes')
    if revision == MEMCAL_WEEK_REVISION:
        tree = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD^{tree}'], text=True).strip()
        if tree != MEMCAL_WEEK_TREE:
            raise RuntimeError('MemCal Week source tree differs from its reviewed product tree')
    if not (root / 'integrations/hermes/memcal/__init__.py').is_file():
        raise RuntimeError('Selected Memcal native Hermes integration is missing')
    return {'revision': actual, 'version': version, 'source': str(root), 'working_tree_changes': False,
            'condition':condition}


def memos_model_cache(repo: Path) -> Path:
    override = os.environ.get('PACBENCH_MEMOS_MODEL_CACHE', '').strip()
    if override:
        return Path(override).expanduser().resolve()
    if LEGACY_MEMOS_MODEL_CACHE.is_dir():
        return LEGACY_MEMOS_MODEL_CACHE
    legacy = repo.parent / 'shared/pacbench-memos-models'
    if legacy.is_dir():
        return legacy
    return repo / 'vendor/memos-models'


def huggingface_model_cache(repo: Path) -> Path:
    """Resolve native Hub cache paths before assigning isolated homes."""
    for name in ('HF_HUB_CACHE', 'HUGGINGFACE_HUB_CACHE'):
        if value := os.environ.get(name):
            return Path(os.path.expandvars(value)).expanduser().resolve()
    if home := os.environ.get('HF_HOME'):
        return Path(os.path.expandvars(home)).expanduser().resolve() / 'hub'
    if cache := os.environ.get('XDG_CACHE_HOME'):
        return Path(os.path.expandvars(cache)).expanduser().resolve() / 'huggingface/hub'
    return repo / 'vendor/huggingface-models'


def hindsight_model_cache(repo: Path) -> Path:
    if value := os.environ.get('SENTENCE_TRANSFORMERS_HOME'):
        return Path(os.path.expandvars(value)).expanduser().resolve()
    return huggingface_model_cache(repo)


def verify_memos_package(repo: Path) -> tuple[Path, dict]:
    """Verify the official archive and every shipped file before loading native JS.

    Installation may add node_modules and a dependency lock; it cannot rewrite
    files supplied in the verified release. No vendor source patches are allowed.
    """
    pin = json.loads((repo / 'vendor/MEMOS_LOCAL_PIN.json').read_text())
    root = repo / 'vendor/memos-local-plugin'
    archive = root / 'release.tgz'
    if hashlib.sha256(archive.read_bytes()).hexdigest() != pin['sha256']:
        raise RuntimeError('MemOS official release archive digest mismatch')
    package = root / 'package'
    with tarfile.open(archive, 'r:gz') as stream:
        for member in stream.getmembers():
            path = Path(member.name)
            if (not path.parts or path.parts[0] != 'package' or '..' in path.parts
                    or member.issym() or member.islnk()):
                raise RuntimeError('Unexpected MemOS archive path or link')
            if not member.isfile():
                continue
            destination = root / path
            if destination.is_symlink() or not destination.is_file():
                raise RuntimeError('MemOS release file missing or replaced by link')
            if hashlib.sha256(destination.read_bytes()).digest() != hashlib.sha256(stream.extractfile(member).read()).digest():
                raise RuntimeError('MemOS release file differs from the verified native package')
    manifest = json.loads((package / 'package.json').read_text())
    if (manifest['name'], manifest['version']) != (pin['name'], pin['version']):
        raise RuntimeError('MemOS native package identity mismatch')
    return package, pin
