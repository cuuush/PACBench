"""Deliver unmodified documents to ReMe's native watched resource directory."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
import select
from math import ceil
from pathlib import Path
import tempfile
import time

from pacbench.process_cleanup import check_stop
from pacbench.providers.reme import audit_reme_resource_receipt
from provider_adapters.reme_memos_documents import document


def inside(workspace, value):
    if not isinstance(value, str) or not value:
        raise ValueError("Unsafe native ReMe artifact path")
    path = workspace / value
    if not path.resolve().is_relative_to(workspace.resolve()) or path.is_symlink():
        raise ValueError("Unsafe native ReMe artifact path")
    return path


def publish_resource(workspace, relative, text):
    destination = inside(workspace, relative)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=workspace) as staged:
        staged.write(text.encode('utf-8'))
        staged.flush()
        os.link(staged.name, destination)
    return destination


def receipt_pipe(receipts, relative):
    source = (receipts.parent / 'reme-workspace' / relative).resolve()
    return receipts / (hashlib.sha256(os.fsencode(source)).hexdigest() + '.fifo')


def new_receipts(receipts, relative, submit, timeout, *, notify):
    """An atomic native receipt wakes only its own submitter. Older services publish JSON alone."""
    check_stop()
    receipts.mkdir(mode=0o700, exist_ok=True)
    if not notify:
        seen = set(receipts.glob('*.json'))
        submit()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            check_stop()
            added = set(receipts.glob('*.json')) - seen
            seen.update(added)
            yield from added
            time.sleep(min(.2, max(0, deadline - time.monotonic())))
        return

    pipe = receipt_pipe(receipts, relative)
    os.mkfifo(pipe, 0o600)
    try:
        with os.fdopen(os.open(pipe, os.O_RDONLY | os.O_NONBLOCK), 'rb', buffering=0) as reader:
            wake = select.poll()
            wake.register(reader, select.POLLIN)
            submit()
            deadline = time.monotonic() + timeout
            while (left := deadline - time.monotonic()) > 0:
                check_stop()
                wait = min(.2, left) if os.environ.get('PACBENCH_STOP_FILE') else left
                if wake.poll(ceil(wait * 1000)):
                    check_stop()
                    identity = reader.read(16)
                    if len(identity) != 16:
                        raise ValueError('Invalid native ReMe receipt notification')
                    yield receipts / (identity.hex() + '.json')
                    return
    finally:
        pipe.unlink()


def verify_receipt(workspace, path, submitted, day, text):
    relative = submitted['resource_path']
    receipt = json.loads(path.read_bytes())
    response = receipt.get("response") or {}
    matches = [item for item in (response.get("metadata") or {}).get("results") or []
               if item.get("path") == relative]
    result = {**submitted, "native_result": receipt, "native_result_file": path.name}
    if not matches:
        changed = {c.get("path") or c.get("file_path") for c in receipt.get("changes") or [] if isinstance(c, dict)}
        if relative in changed or str((workspace / relative).resolve()) in changed:
            return {**result, "readiness": "Native resource job returned without a result for the submitted file"}
        return None
    if len(matches) != 1:
        raise ValueError("Duplicate native resource result")
    item = matches[0]
    metadata = item.get("metadata") or {}
    if item.get("success") is not True or response.get("success") is not True:
        result["readiness"] = "Native resource extraction did not complete"
        return result
    if metadata.get("path"):
        note = inside(workspace, metadata["path"])
        if note.is_file():
            card = note.read_bytes()
            result.update(card_path=metadata["path"], card_sha256=hashlib.sha256(card).hexdigest(),
                          card_text=card.decode())
    stored = inside(workspace, relative).read_bytes()
    result.update(stored_source_sha256=hashlib.sha256(stored).hexdigest(),
                  source_readback_exact=stored == text.encode())
    errors = audit_reme_resource_receipt(result, day, text, submitted["source_ids"])
    result.update(ready=not errors, readiness="; ".join(errors) if errors else
                  "Native resource action succeeded; source-linked generated card and actual indexed chunk IDs witnessed")
    return result


def ingest(source, root, *, timeout=600):
    text, manifest, digest = document(Path(source))
    root = Path(root)
    config = json.loads((root / "reme-resource-config.json").read_text())
    workspace = Path(config["workspace"])
    receipts = Path(config["receipts"])
    if workspace.resolve() != (root / "reme-workspace").resolve() or receipts.resolve() != (root / "reme-native-resource-results").resolve():
        raise ValueError("ReMe native store is outside this run")
    day = datetime.fromisoformat(manifest["at"]).date().isoformat()
    relative = f"resource/{day}/source-{digest}.txt"
    destination = inside(workspace, relative)
    if destination.exists():
        raise ValueError("Resource already exists; uncertain ingestion must not be resubmitted")
    result = {"interface": "ReMe native auto_resource watcher", "ready": False,
        "ingestion_condition": "native-resource-document-extraction-v1",
        "document_sha256": digest, "source_ids": manifest["source_ids"],
        "resource_path": relative, "manual_job_invocations": 0,
        "native_defaults": True, "source_at": manifest["at"]}
    paths = new_receipts(receipts, relative, lambda: publish_resource(workspace, relative, text), timeout,
                         notify=config.get('receipt_notification') == 'fifo-v1')
    with closing(paths):
        for path in paths:
            observed = verify_receipt(workspace, path, result, day, text)
            if observed is not None:
                return observed
    result["readiness"] = "Native resource processing deadline exceeded; no resubmission"
    return result
