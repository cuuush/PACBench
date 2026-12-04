"""Historical ByteRover configuration evidence; new execution is retired."""
from __future__ import annotations

def plan_config(root, model, base, key):
    """Return native setup commands without running the CLI."""
    return [['vc', 'init'], ['providers', 'connect', 'openai-compatible',
            '--base-url', base, '--api-key', key, '--model', model, '--format', 'json']]

def configure(root,env,model,base,key):
    from pacbench.providers import require_not_retired
    require_not_retired('byterover')
