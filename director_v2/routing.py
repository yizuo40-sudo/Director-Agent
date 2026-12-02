"""Conservative intent routing. Production tools require affirmative commands."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

Kind = Literal["chat", "image", "video", "review", "continue", "project"]


@dataclass(frozen=True)
class RouteDecision:
    kind: Kind
    reason: str


_NEGATIVE = re.compile(r"(?:不要|别|不用|不需要|禁止|无需|先不|暂不|取消).{0,12}(?:生成|制作|出图|渲染|提交|创建|拍|做)")
_QUESTION = re.compile(r"(?:如何|怎么|怎样|能否|可以吗|是什么|介绍|讲解|流程|教程|方法|思路|？|\?)")
_ACTION = re.compile(r"(?:请|帮我|现在|立即|开始|直接|给我|执行|把|为我|需要).{0,24}(?:生成|制作|出图|渲染|提交|创建|拍|做)|^(?:生成|制作|出图|渲染|提交|创建)")
_IMAGE = re.compile(r"(?:图片|图像|图|角色|照片卡|人物设定|人物卡|分镜图|概念图|海报|参考图)")
_VIDEO = re.compile(r"(?:视频|镜头|动画|短片|影片|片段)")
_REVIEW = re.compile(r"(?:检查|评估|审核|分析|质检|QC|qc).{0,16}(?:视频|镜头|图片|图像|素材|结果)|(?:视频|镜头|图片|图像|素材|结果).{0,16}(?:检查|评估|审核|分析|质检|QC|qc)")
_CONTINUE = re.compile(r"(?:继续|接着|恢复|查看|查询|跟进).{0,14}(?:刚才|之前|上次|任务|视频|镜头|图片|生成)")
_DELIVERY = re.compile(r"(?:图片|图|视频|素材|结果).{0,14}(?:在哪里|在哪|给我看|展示|发给我|看不到|没看到|为何不给我看|为什么不给我看)|(?:给我看|展示|发给我|看不到|没看到).{0,14}(?:图片|图|视频|素材|结果)")
_MORE_STILLS = re.compile(r"(?:再|多|另|换).{0,14}(?:几|[1-8一二两三四五六七八])\s*张")


def director_instruction(message: str) -> str:
    """Separate the current request from a pasted script's vocabulary."""
    text = message.strip()
    if "\n" not in text and len(text) < 250:
        return text
    paragraphs = [part.strip() for part in text.splitlines() if part.strip()]
    tail = re.split(r"[。！？!?]|[ \t]{2,}", paragraphs[-1]) if paragraphs else [text]
    tail = next((part.strip() for part in reversed(tail) if part.strip()), "")
    if (_ACTION.search(tail) or _NEGATIVE.search(tail) or
            re.match(r"^(?:你\s*)?(?:继续|接着|恢复|先只|只|仅)", tail)):
        return tail
    head = re.split(r"[。！？!?]", paragraphs[0])[0] if paragraphs else text
    if _ACTION.search(head) or _NEGATIVE.search(head):
        return head
    return tail


def classify_director(message: str, has_story: bool = False) -> RouteDecision:
    """Fully authorized conversation can request production without a mode tab."""
    text = director_instruction(message)
    route = classify(text)
    if re.search(r"(?:只|仅|先).{0,6}(?:写|创作|整理).{0,8}剧本", text):
        return RouteDecision("chat", "screenplay writing only")
    if route.reason == "explicit production negation" or route.kind in {"image", "review"}:
        return route
    episode = re.search(r"第[零一二三四五六七八九十百千万\d]+集|整集|全片|成片|完整影片|完整视频", text)
    if episode and (_ACTION.search(text) or re.match(r"^(?:你\s*)?(?:继续|接着|恢复)", text)
                    or re.search(r"(?:我要|我想).{0,6}(?:看|完成|做|制作)", text)):
        return RouteDecision("project", "director episode production")
    if has_story and re.fullmatch(r"(?:你\s*)?(?:开始(?:吧)?|开拍(?:吧)?)[，,。！!\s]*", text):
        return RouteDecision("project", "start the story in this conversation")
    return route


def classify(message: str) -> RouteDecision:
    text = message.strip()
    if not text:
        return RouteDecision("chat", "empty")
    if _NEGATIVE.search(text):
        if _REVIEW.search(text):
            return RouteDecision("review", "review without production")
        return RouteDecision("chat", "explicit production negation")
    from .cast_request import collective_cast_request
    if collective_cast_request(text) and re.search(r"生成|出图|补齐", text) and not _QUESTION.search(text):
        return RouteDecision("image", "independent cast sheets")
    if _MORE_STILLS.search(text):
        return RouteDecision("image", "more image alternatives")
    if _DELIVERY.search(text):
        return RouteDecision("continue", "retrieve existing deliverable")
    if _CONTINUE.search(text):
        return RouteDecision("continue", "resume existing task")
    if _REVIEW.search(text):
        return RouteDecision("review", "review request")
    if _QUESTION.search(text) and not _ACTION.search(text):
        return RouteDecision("chat", "question or discussion")
    if not _ACTION.search(text):
        return RouteDecision("chat", "no affirmative production action")
    if _IMAGE.search(text):
        return RouteDecision("image", "affirmative image request")
    if _VIDEO.search(text):
        return RouteDecision("video", "affirmative video request")
    return RouteDecision("chat", "no supported production target")
