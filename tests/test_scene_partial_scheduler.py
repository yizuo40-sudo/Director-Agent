import asyncio
import director_v2.scene_reference as scene
from director_v2.production_sequence import advance,pipeline_state
from test_production_sequence import setup


def hold_one_scene(monkeypatch):
    real_reference=scene.reference_for
    monkeypatch.setattr(scene,"reference_for",lambda state,sid:None if sid=="s0" else real_reference(state,sid))
    async def held(d,tid,catalog):return scene.hold(d,tid,"One scene remains unknown")
    monkeypatch.setattr(scene,"advance",held)
    async def forbidden(*args):raise AssertionError("Held whole film must not assemble")
    monkeypatch.setattr('director_v2.assembly_sequence.advance',forbidden)


def test_first_pass_continues_ready_scenes_without_creating_held_scene(tmp_path,monkeypatch):
    d,store,wb,tid=setup(tmp_path);hold_one_scene(monkeypatch);catalog=asyncio.run(wb.tools())
    for _ in range(2):assert asyncio.run(advance(d,tid,catalog))
    state=d.capabilities.project_read('s')['state'];assert set(pipeline_state(state)['takes'])=={'s1','s2'}
    assert asyncio.run(advance(d,tid,catalog)) is False;assert len(wb.calls)==2 and not d.review_calls
    assert store.get(tid)['phase']=='awaiting_system_evidence'


def test_existing_first_pass_reviews_ready_scenes_and_preserves_held_gate(tmp_path,monkeypatch):
    d,store,wb,tid=setup(tmp_path);catalog=asyncio.run(wb.tools())
    for _ in range(3):asyncio.run(advance(d,tid,catalog))
    hold_one_scene(monkeypatch)
    assert asyncio.run(advance(d,tid,catalog));assert d.review_calls[-1]['asset_id']=='clip2'
    assert asyncio.run(advance(d,tid,catalog));assert d.review_calls[-1]['asset_id']=='clip3'
    assert asyncio.run(advance(d,tid,catalog)) is False;assert len(d.review_calls)==2 and len(wb.calls)==3
    assert store.get(tid)['phase']=='awaiting_system_evidence' and 's0' not in store.get(tid)['result']['shot_reviews']


def test_repeated_monitor_after_available_reviews_does_not_replay_or_assemble(tmp_path,monkeypatch):
    d,store,wb,tid=setup(tmp_path);catalog=asyncio.run(wb.tools())
    for _ in range(3):asyncio.run(advance(d,tid,catalog))
    hold_one_scene(monkeypatch)
    for _ in range(5):asyncio.run(advance(d,tid,catalog))
    assert len(d.review_calls)==2 and len(wb.calls)==3
    assert store.get(tid)['phase']=='awaiting_system_evidence'

