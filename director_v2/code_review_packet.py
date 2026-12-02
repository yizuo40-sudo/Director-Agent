"""Read host-created immutable review packets, including real OCR delegate output.

No arbitrary shell, runtime models, review verdicts or source modifications.
"""
from __future__ import annotations
import hashlib
import json
import re
from pathlib import Path


class CodeReviewPackets:
    def __init__(self, home):
        self.root = Path(home).resolve() / 'director-code-review'

    def listing(self):
        path = self.root / 'manifest.json'
        if not path.is_file():
            return {'packets': [], 'mode': 'ocr_delegate_host_snapshot'}
        data = json.loads(path.read_text(encoding='utf-8'))
        return {'packets': [{k:p[k] for k in ('packet_id','purpose','source_kind','created_at')}
                            for p in data['packets']],
                'mode': 'ocr_delegate_host_snapshot', 'verdict': 'not_reviewed_by_this_tool'}

    def read(self, packet_id, part='preview', offset=0, length=6000):
        if not re.fullmatch(r'[a-z0-9-]{1,64}',packet_id) or part not in {'preview','rules','diff','validation'}:
            raise ValueError('Invalid packet selection')
        if offset < 0 or not 1 <= length <= 10000:
            raise ValueError('Invalid packet page')
        catalog = json.loads((self.root/'manifest.json').read_text(encoding='utf-8'))
        entry = next((p for p in catalog['packets'] if p['packet_id']==packet_id),None)
        if entry is None:
            raise ValueError('Unknown packet; list available packets first')
        selected = entry['parts'][part]
        path = (self.root/selected['file']).resolve()
        if self.root not in path.parents or path.suffix not in {'.json','.diff'}:
            raise ValueError('Packet outside the review root')
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != selected['sha256']:
            raise ValueError('Packet evidence changed; prepare a new snapshot')
        text = data.decode('utf-8-sig')
        return {'packet_id':packet_id,'part':part,'sha256':selected['sha256'],
                'offset':offset,'text':text[offset:offset+length], 'total_chars':len(text),
                'next_offset':offset+length if offset+length<len(text) else None,
                'source_kind':entry['source_kind'], 'created_at':entry['created_at'],
                'authority':'code_review_input_only_not_media_approval',
                'limitations':'OCR delegate selects files/rules; reviewer must inspect all diffs. Fixture results do not prove autonomous production code review.'}
