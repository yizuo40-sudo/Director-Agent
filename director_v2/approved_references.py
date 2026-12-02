"""Bind every project video generation to immutable approved role image bytes."""
from __future__ import annotations

import hashlib


async def bind_character_reference_sha(director, sid: str, state: dict, args: dict) -> list[dict]:
    asset_ids=list(dict.fromkeys(args.get("character_asset_ids") or []))
    if not asset_ids:
        raise ValueError("项目视频缺少角色参考图，未提交生成。")
    current=director.capabilities.project_read(sid)
    fresh=current["state"]
    if fresh.get("script_revision")!=state.get("script_revision"):
        raise ValueError("剧本版本在生成前已变化，未提交视频。")
    rows=[row for row in [*fresh.get("cast",[]),*fresh.get("npc_cast",[])] if isinstance(row,dict)]
    bindings=[]
    for asset_id in asset_ids:
        matches=[row for row in rows if row.get("asset_id")==asset_id]
        if len(matches)!=1:
            raise ValueError(f"角色参考 {asset_id} 未唯一关联到批准角色版本，未提交视频。")
        row=matches[0]
        package=row.get("character_package_id")
        accepted=(bool(package and row.get("character_review_status")=="pass") if row in fresh.get("cast",[]) else
            bool(package and row.get("image_sha256") and fresh.get("npc_cast_binding",{}).get("script_revision")==fresh.get("script_revision")))
        if not accepted:
            raise ValueError(f"角色参考 {asset_id} 不属于当前批准版本，未提交视频。")
        listed=await director.workbench.call("list_assets",{"query":asset_id,"kind":"image","limit":10})
        asset=next((item for item in listed.get("assets",[]) if item.get("id")==asset_id),None)
        if not asset or asset.get("kind")!="image" or asset.get("role")!="approved":
            raise ValueError(f"角色参考 {asset_id} 在工作台不是已批准图片，未提交视频。")
        data,_=await director.workbench.image(asset_id)
        actual=hashlib.sha256(data).hexdigest()
        expected=row.get("approved_reference_sha256") or row.get("image_sha256")
        if expected and actual!=expected:
            raise ValueError(f"角色参考 {asset_id} SHA 与批准版本不一致，未提交视频。")
        if row.get("approved_reference_version") not in (None,package):
            raise ValueError(f"角色参考 {asset_id} 的批准包版本已变化，未提交视频。")
        if not expected or row.get("approved_reference_version") is None:
            bucket="npc_cast" if row in fresh.get("npc_cast",[]) else "cast"
            updated_rows=[]
            for candidate in fresh.get(bucket,[]):
                if candidate.get("asset_id")==asset_id:
                    updated_rows.append({**candidate,"approved_reference_sha256":actual,
                                         "approved_reference_version":package})
                else:updated_rows.append(candidate)
            director.capabilities.project_write(sid,current["revision"],{bucket:updated_rows})
            current=director.capabilities.project_read(sid);fresh=current["state"]
            row=next(candidate for candidate in [*fresh.get("cast",[]),*fresh.get("npc_cast",[])] if candidate.get("asset_id")==asset_id)
            data,_=await director.workbench.image(asset_id)
            if hashlib.sha256(data).hexdigest()!=actual or row.get("approved_reference_sha256")!=actual or row.get("approved_reference_version")!=package:
                raise ValueError(f"角色参考 {asset_id} 首次批准版本绑定未能复核，未提交视频。")
        bindings.append({"asset_id":asset_id,"sha256":actual,"approved_version":package,
                         "status":"matches_approved_version"})
    return bindings
