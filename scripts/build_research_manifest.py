"""Faz 3.0: build a HYBRID_DATASET_MANIFEST_V1 for locally collected season archives (no network).

Usage: python3 scripts/build_research_manifest.py OUTPUT_MANIFEST COLLECTION_JSON [COLLECTION_JSON ...]
Every file is pinned by its SHA-256. The data are real public results whose storage and
reuse permission is not established, so source_permission stays NOT_ESTABLISHED.
"""
import hashlib
import json
from pathlib import Path
import sys

FORMAT = 'HYBRID_DATASET_MANIFEST_V1'


def build(paths):
    if not paths:
        raise ValueError('COLLECTION_FILES_REQUIRED')
    files = []
    for value in sorted(set(str(Path(p).resolve()) for p in paths)):
        p = Path(value)
        if p == Path('/data') or Path('/data') in p.parents:
            raise ValueError('PRODUCTION_DATA_PATH_REFUSED')
        document = json.loads(p.read_bytes())
        if document.get('payload', {}).get('format') != 'RETROSPECTIVE_ARCHIVE_COLLECTION_V1':
            raise ValueError('COLLECTION_FORMAT_REQUIRED')
        files.append(dict(path=value, sha256=hashlib.sha256(p.read_bytes()).hexdigest(), kind='COLLECTION'))
    return dict(format=FORMAT, data_class='REAL_HISTORICAL', source_permission='NOT_ESTABLISHED',
                availability='RETROSPECTIVE_COLLECTION_LOCAL_CLOCKS_ARE_COLLECTION_TIME', files=files)


def main(argv):
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    manifest = build(argv[2:])
    Path(argv[1]).write_text(json.dumps(manifest, sort_keys=True, indent=1) + '\n', encoding='utf-8')
    print(json.dumps(dict(status='MANIFEST_WRITTEN', files=len(manifest['files']))))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
