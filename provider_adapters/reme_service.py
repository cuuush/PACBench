"""Observe ReMe's completed native resource action and indexed card."""
from __future__ import annotations

import argparse
import errno
import os
import stat
import asyncio
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import uuid

from .reme_resource import receipt_pipe


def record_resource_result(directory, *, job_name, response, kwargs, metadata):
    if job_name != "auto_resource":
        return
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    result = response.model_dump(mode="json")
    value = {"protocol": "reme-native-resource-observer-v1",
             "observed_at": datetime.now(timezone.utc).isoformat(),
             "job_name": job_name, "changes": kwargs.get("changes", []),
             "response": result, "hook_metadata": metadata,
             "processing_forced": False}
    value["response_sha256"] = hashlib.sha256(json.dumps(result, sort_keys=True,
        ensure_ascii=False).encode()).hexdigest()
    identity = uuid.uuid4()
    temporary = directory / (identity.hex + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    temporary.chmod(0o600)
    temporary.rename(directory / (identity.hex + ".json"))
    items = (result.get('metadata') or {}).get('results') or []
    # A terminal native failure can report the changed file without a per-item result.
    paths = {r.get('path') or r.get('file_path') for r in [*items, *(value['changes'] or [])] if isinstance(r, dict)}
    for listener in {receipt_pipe(directory, path) for path in paths if isinstance(path, str) and path}:
        try:
            fd = os.open(listener, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, 'wb', buffering=0) as pipe:
                if stat.S_ISFIFO(os.fstat(fd).st_mode):
                    pipe.write(identity.bytes)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENXIO, errno.EPIPE):
                raise


async def observe_result(receipts, response, changes, store):
    """Record the terminal native result. A successful add also needs a committed index entry."""
    results = (response.metadata or {}).get("results") or []
    expected = [item["metadata"] for item in results if item.get("success") is True
                and (item.get("metadata") or {}).get("action") == "added" and item["metadata"].get("path")]
    witnesses = []
    indexed = False
    deadline = asyncio.get_running_loop().time() + 30
    while expected and response.success and response.metadata.get('modified') is not False:
        nodes = await store.get_nodes([item["path"] for item in expected])
        by_path = {node.path: node for node in nodes}
        witnesses = [{"path": node.path, "chunk_ids": list(node.chunk_ids),
                      "front_matter": node.front_matter.model_dump(mode="json")}
                     for item in expected if (node := by_path.get(item["path"])) is not None]
        indexed = len(by_path) == len(nodes) == len(witnesses) == len(expected) and all(
            w["chunk_ids"] and w["front_matter"].get("source_resource") == item.get("source_resource")
            for w, item in zip(witnesses, expected))
        if indexed or asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(.1)
    record_resource_result(receipts, job_name="auto_resource", response=response,
        kwargs={"changes": changes},
        metadata={"results": results, "observed_index_nodes": witnesses, "index_observation_complete": indexed})
    return response


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--receipts", required=True, type=Path)
    parser.add_argument("--port", required=True, type=int)
    args = parser.parse_args()
    from reme import Application
    from reme.config import resolve_app_config
    from reme.steps.base_step import BaseStep
    config = resolve_app_config(workspace_dir=str(args.workspace.resolve()),
        service={"host": "127.0.0.1", "port": args.port})

    class ObserveResource(BaseStep):
        async def execute(self):
            return await observe_result(args.receipts, self.context.response, self.context.get("changes") or [],
                                        self.app_context.components["file_store"]["default"])

    # ReMe's optional result hook skips jobs with modified=False. Its documented
    # dispatch chain also exposes those terminal responses, including native failures.
    for watcher in config["jobs"]["resource_watch_loop"]["steps"]:
        steps = watcher["dispatch_steps"]
        if steps[-1]["backend"] != "auto_resource_step":
            raise RuntimeError("ReMe resource observer is not bound to the native extraction step")
        steps.append({"backend": "pacbench_resource_receipt"})
    app = Application(**config)
    app.context.registry.register(ObserveResource, "pacbench_resource_receipt")
    app.run_app()


if __name__ == "__main__":
    main()
