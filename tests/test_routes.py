import pytest

from director_v2.routing import classify


@pytest.mark.parametrize(("message", "kind"), [
    ("不要生成图片", "chat"),
    ("如何生成图片？", "chat"),
    ("请生成一张图片", "image"),
    ("请生成这一套角色照片卡", "image"),
    ("帮我制作一个角色卡", "image"),
    ("帮我检查视频但不要生成视频", "review"),
    ("我想做一部短片", "chat"),
    ("继续刚才的视频任务", "continue"),
    ("你生成的图片为何不给我看呢", "continue"),
    ("把刚才的图片发给我看", "continue"),
    ("请提交这个镜头的视频生成", "video"),
    ("这几张我都觉得一般，多给我看几张", "image"),
    ("再来4张供我选择", "image"),
])
def test_regression_routes(message, kind):
    assert classify(message).kind == kind
