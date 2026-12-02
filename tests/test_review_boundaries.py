import asyncio
from director_v2.media_review import sampled_previews
class Preview:
    def __init__(self,duration):self.duration=duration;self.calls=[]
    async def call(self,name,args):
        self.calls.append((name,args))
        assert 0 <= args['at_seconds'] < self.duration
        return {'duration_seconds':self.duration,'preview_at_seconds':args['at_seconds'],'_images':[]}
def test_shorter_actual_duration_preserves_contract():
    wb=Preview(3.75)
    args={'asset_id':'actual','times':[0.1,2,3.85],'contract':{'duration':4}}
    frames,sampling=asyncio.run(sampled_previews(wb,args))
    assert [t for t,_ in frames]==[0.1,2,3.6]
    assert sampling['requested_times']==[0.1,2,3.85]
    assert sampling['actual_duration_seconds']==3.75
    assert args['contract']=={'duration':4}
def test_short_edit_and_duplicate_seek():
    wb=Preview(0.08)
    frames,sampling=asyncio.run(sampled_previews(wb,{'filename':'short.mp4','times':[1,2,3]}))
    assert len(frames)==1
    assert wb.calls[0]==('preview_edit_file',{'filename':'short.mp4','at_seconds':0.0})
    assert sampling['actual_times']==[0.06]


def test_longer_continuous_source_includes_tail_without_changing_edit_contract():
 wb=Preview(3.04);contract={'continuous_action':True,'edit_duration_s':2}
 frames,sampling=asyncio.run(sampled_previews(wb,{'asset_id':'actual','times':[.1,1,1.85],'contract':contract}))
 assert sampling['source_tail_added'] and sampling['actual_times']==[.1,1,1.85,2.89]
 assert contract=={'continuous_action':True,'edit_duration_s':2}
 assert sampling['provisional_edit_duration_seconds']==2

def test_requested_four_frames_are_retained_without_unbounded_expansion():
 wb=Preview(5)
 _,sampling=asyncio.run(sampled_previews(wb,{'asset_id':'actual','times':[.1,.5,1,1.85],'contract':{'continuous_action':True}}))
 assert sampling['actual_times']==[.1,.5,1,1.85] and not sampling['source_tail_added']
