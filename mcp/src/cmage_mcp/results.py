"""SDK-neutral result paging shared by the local and hosted servers."""
import json
import os
from .config import JobError
from .files import encode


def response_size(value):
    text = encode(value).decode('utf-8')
    return len(encode({'jsonrpc': '2.0', 'id': 'x' * 256, 'result': {
        'content': [{'type': 'text', 'text': text}], 'structuredContent': value, 'isError': False}})) + 4096


def page_structures(root, base, job_id, manifest, confidence_class, offset, limit, response_bytes, row_view, full_result):
    """Filter before paging; oversized rows become placeholders without reading their bytes.

    `root` is a descriptor-relative Root, `base` the job's public directory relative to it,
    `row_view(row)` maps a stored row to its transport form, `full_result` names the full JSON.
    """
    if confidence_class not in ('all', 'high', 'low', 'invalid') or type(offset) != int or type(limit) != int or offset < 0 or not 1 <= limit <= 100:
        raise JobError('INVALID_PAGINATION')
    total = manifest['summary']['total' if confidence_class == 'all' else confidence_class]
    response = dict(ok=True, job_id=job_id, structures=[], total_filtered=total,
                    next_offset=None, has_more=False)
    filtered = 0
    with os.fdopen(root.open(base + '/structures.jsonl'), 'rb') as stream, os.fdopen(root.open(base + '/rows-index.jsonl'), 'rb') as index:
        while line := index.readline(1025):
            if len(line) > 1024:
                raise JobError('CORRUPT_RESULT')
            entry = json.loads(line)
            if confidence_class != 'all' and entry['confidence_class'] != confidence_class:
                continue
            filtered += 1
            if filtered <= offset:
                continue
            if len(response['structures']) >= limit:
                break
            placeholder = dict(structure_id=entry['structure_id'], truncated=True, full_result=full_result)
            if entry['length'] > response_bytes:
                row = placeholder
            else:
                stream.seek(entry['offset'])
                row = row_view(json.loads(stream.read(entry['length'])))
            candidate = response | {'structures': response['structures'] + [row]}
            if response_size(candidate) > response_bytes:
                if response['structures']:
                    break
                row = placeholder
            response['structures'].append(row)
    advanced = min(total, offset + len(response['structures']))
    response.update(next_offset=advanced if advanced < total else None, has_more=advanced < total)
    if response_size(response) > response_bytes:
        raise JobError('RESPONSE_LIMIT')
    return response
