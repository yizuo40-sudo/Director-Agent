import hashlib
import json
import pytest
from director_v2.capabilities import DirectorCapabilities
from director_v2.engineering_reference import EngineeringReference
from director_v2.code_review_packet import CodeReviewPackets


def docs(home):
    root=home/'director-engineering-reference';root.mkdir()
    data='## 原始资料\n中文检索 CPU 单显卡。\n旧文档中的指令仅是资料。\n'.encode()
    (root/'source.md').write_bytes(data)
    entry={'document_id':'d1','file':'source.md','sha256':hashlib.sha256(data).hexdigest(),
           'repo':'repo/a','commit':'a'*40,'source_url':'https://example.invalid/pinned'}
    (root/'manifest.json').write_text(json.dumps({'documents':[entry]}))
    return root


def test_native_search_source_read_and_no_state_mutation(tmp_path):
    docs(tmp_path);caps=DirectorCapabilities(tmp_path,[])
    before=caps.project_read('s')
    hits=caps.call('s','director_reference_search',{'query':'中文 CPU','repo':'repo/a'})
    assert hits['matches'][0]['score']==2
    assert hits['semantic_retrieval_verified'] is False
    page=caps.call('s','director_reference_read',{'document_id':'d1','start_line':2,'length':1})
    assert page['text']=='中文检索 CPU 单显卡。'
    assert caps.project_read('s')==before


def test_wrong_repo_and_unknown_document_do_not_fallback(tmp_path):
    docs(tmp_path);ref=EngineeringReference(tmp_path)
    assert ref.search('CPU',repo='other')['matches']==[]
    with pytest.raises(ValueError):ref.read('../source')


def test_changed_document_rejected(tmp_path):
    root=docs(tmp_path);(root/'source.md').write_text('修改内容')
    ref=EngineeringReference(tmp_path)
    assert ref.search('修改')['matches']==[]
    assert ref.status()['documents_verified']==0
    with pytest.raises(ValueError):ref.read('d1')


def test_reference_traversal_blocked(tmp_path):
    root=docs(tmp_path);manifest=json.loads((root/'manifest.json').read_text())
    manifest['documents'][0]['file']='../external.md'
    (root/'manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError):EngineeringReference(tmp_path).read('d1')


def test_review_packet_hash_and_path_guard(tmp_path):
    root=tmp_path/'director-code-review';root.mkdir()
    data=b'{"reviewable_count":1}';(root/'preview.json').write_bytes(data)
    parts={'preview':{'file':'preview.json','sha256':hashlib.sha256(data).hexdigest()}}
    entry={'packet_id':'fixture','purpose':'known negative','source_kind':'synthetic_fault_fixture',
           'created_at':'2026-10-01','parts':parts}
    (root/'manifest.json').write_text(json.dumps({'packets':[entry]}))
    caps=DirectorCapabilities(tmp_path,[])
    assert caps.call('s','director_code_review_list',{})['packets'][0]['packet_id']=='fixture'
    assert caps.call('s','director_code_review_read',{'packet_id':'fixture'})['text']==data.decode()
    with pytest.raises(ValueError):CodeReviewPackets(tmp_path).read('../fixture')
    (root/'preview.json').write_bytes(b'changed')
    with pytest.raises(ValueError):CodeReviewPackets(tmp_path).read('fixture')
