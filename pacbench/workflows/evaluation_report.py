"""Read progress for live and completed native evaluations."""
from pathlib import Path

from pacbench.evidence_store import read_json


def read_evaluation(path):
    """Read an ongoing run from its atomic turn receipts, or a finished report."""
    path = Path(path)
    report = read_json(path)
    if 'check_order' in report and report.get('state') == 'running':
        for check_id in report.pop('check_order'):
            if not isinstance(check_id, str) or Path(check_id).name != check_id or check_id in ('', '.', '..'):
                raise ValueError('Invalid evaluation check ID')
            receipt = path.parent / 'turns' / check_id / 'status.json'
            if not receipt.is_file():
                break
            item = read_json(receipt)
            if item.get('id') != check_id:
                raise ValueError('Evaluation turn receipt does not match its check ID')
            report['checks'].append(item)
    return report

