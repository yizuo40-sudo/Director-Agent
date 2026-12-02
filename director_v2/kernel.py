"""Hermes conversational kernel, with production tool execution disabled."""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from jsonschema import ValidationError, validate

from .config import Settings, model_options
from .task_store import TaskStore
from .workbench import ToolSpec

SYSTEM = (
    "你是导演 Agent。对创作问题直接给出清楚、具体的回答。"
    "你没有直接生产媒体的工具；生产任务由宿主执行并记录。"
    "宿主已接入导演工作台的独立视频镜头生成、create_edit_timeline 剪辑时间线和 register_edit_video 成片登记工具。"
    "不得把模型不能直接调用工具误说成系统没有剪辑工具；是否完成剪辑必须以宿主任务记录为准。"
    "本系统可由宿主按需联网检索和读取网页；你没有 execute_code 终端工具，不要把没有终端说成没有联网能力。"
    "没有本轮网页证据时，不声称检索过互联网，不编造当前新闻、日期、市场数据或来源。"
    "不要声称已经调用工具、生成资产或提交任务，除非宿主提供了确认结果。"
    "剪辑时若已有多个同人物、同场景、同情绪且通过画面验收的不同素材，可把原本 0-4 秒的情绪段落"
    "剪为多素材表演蒙太奇，以呈现内心活动和微表情；长度由素材和表演决定，须记录实际片长、保持原剧本事件顺序。"
    "没有足够合适素材时维持原节奏，不用重复镜头或慢放凑时长。"
    "生产流程不生成或混入旁白。完整画面与声音定稿后，审校原剧本台词和字幕，再统一添加字幕。"
)

PLANNING_REQUEST_TIMEOUT_SECONDS = 30


class PlanningRequestTimeout(TimeoutError):
    """A bounded planning/model call ended before returning an executable result."""


def _load_agent():
    vendor = Path(__file__).resolve().parents[1] / "third_party" / "hermes"
    if str(vendor) not in sys.path:
        sys.path.insert(0, str(vendor))
    from run_agent import AIAgent
    return AIAgent


class HermesKernel:
    def __init__(self, settings: Settings, store: TaskStore | None = None):
        self.settings = settings
        self.store = store
        self.settings.home.mkdir(parents=True, exist_ok=True)
        os.environ["HERMES_HOME"] = str(self.settings.home / "hermes")
        self._agents: dict[str, Any] = {}
        self._agent_models: dict[str, str] = {}
        self._lock = threading.RLock()

    def _selected_model(self, session_id: str) -> str:
        if self.store is None:
            return self.settings.model_name
        root_id = session_id.split(":", 1)[0]
        if root_id != session_id:
            task = self.store.get(root_id)
            if task is not None:
                root_id = task["session_id"]
        return self.store.session_model(root_id) or self.settings.model_name

    def unload_local_models(self, keep: str | None = None) -> None:
        """Release only this Agent's Ollama models before switching or rendering."""
        base = self.settings.model_base_url.rstrip("/").removesuffix("/v1")
        parsed = urlsplit(base)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            return
        with urlopen(base + "/api/ps", timeout=5) as response:
            loaded = json.load(response).get("models") or []
        owned = {item["id"] for item in model_options(self.settings.model_name)}
        # Sessions created before the 32K migration can still have a 64K tag
        # resident. Those tags must also be removed before a media handoff.
        from .config import LEGACY_MODEL_IDS, ORIGINAL_MODEL
        owned.update(LEGACY_MODEL_IDS)
        owned.add(ORIGINAL_MODEL)
        for item in loaded:
            name = item.get("name") or item.get("model")
            if name not in owned or name == keep:
                continue
            body = json.dumps({"model": name, "keep_alive": 0}).encode("utf-8")
            request = Request(base + "/api/generate", data=body,
                              headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(request, timeout=30) as response:
                json.load(response)
        for _ in range(10):
            with urlopen(base + "/api/ps", timeout=5) as response:
                remaining = json.load(response).get("models") or []
            names = {item.get("name") or item.get("model") for item in remaining}
            unexpected = {name for name in names if name and name != keep}
            if not unexpected:
                return
            time.sleep(0.5)
        raise RuntimeError("Ollama /api/ps 仍显示其它模型驻留：" + ", ".join(sorted(unexpected)))

    def prepare_text_gpu(self) -> None:
        """Free idle Comfy weights before loading Qwen on the shared 3090."""
        from .gpu import release_idle_comfy, handoff_receipt
        from .resource_coordinator import gpu_lock, record_ready
        base = self.settings.model_base_url.rstrip("/").removesuffix("/v1")
        with urlopen(base + "/api/ps", timeout=5) as response:
            active_text = bool(json.load(response).get("models") or [])
        try:
            # Always clear idle Comfy weights. Keeping an already loaded text
            # model needs headroom; loading it from cold needs a clean 24GB GPU.
            with gpu_lock(timeout=5.0):
                release_idle_comfy(minimum_free_gib=1.5 if active_text else 21, strict=True)
                record_ready("director")
            handoff_receipt(self.settings.home, "QW3.8", "verified_existing_text" if active_text else "verified_cold_load")
        except Exception as exc:
            handoff_receipt(self.settings.home, "QW3.8", "blocked", str(exc))
            raise

    def release_for_render(self) -> None:
        from .gpu import check_render_vram, release_idle_comfy, handoff_receipt
        from .resource_coordinator import gpu_lock, record_ready
        with self._lock:
            try:
                with gpu_lock(timeout=5.0):
                    self.unload_local_models()
                    # A 12GiB admission floor allowed old image/H3 weights to remain
                    # resident. Clear them before every new media/model family load.
                    release_idle_comfy(minimum_free_gib=21, strict=True)
                    check_render_vram(minimum_free_gib=21, strict=True)
                    record_ready("media")
                    handoff_receipt(self.settings.home, "media_or_voice", "verified_cold_load")
            except Exception as exc:
                handoff_receipt(self.settings.home, "media_or_voice", "blocked", str(exc))
                raise

    def review_video_frames(self, session_id: str, shot: dict[str, Any],
                            frames: list[bytes], reference: bytes | list[bytes]) -> dict[str, Any]:
        """Check Workbench frames against the approved cast visible in this shot."""
        import base64
        from io import BytesIO
        from PIL import Image

        references = [reference] if isinstance(reference, bytes) else reference
        if len(frames) < 3 or not references or not all(references):
            raise ValueError("Video QC requires chronological samples and approved cast references")

        def image_part(data: bytes) -> dict[str, Any]:
            picture = Image.open(BytesIO(data)).convert("RGB")
            picture.thumbnail((448, 448))
            output = BytesIO()
            picture.save(output, format="JPEG", quality=68)
            encoded = base64.b64encode(output.getvalue()).decode("ascii")
            return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}}

        instruction = (
            f"You are a film continuity reviewer. Images 1-{len(frames)} are chronological samples "
            "of one generated shot. All following images are approved character reference cards for this shot. "
            "Compare each visible person with the matching card, not just the first card. Do not reject a valid supporting actor for differing from the lead. "
            "Compare visible facts to the shot contract. Reject extra people, identity changes, scene jumps, "
            "missing required action or wrong ending. Do not infer unseen events from the prompt. "
            "Review the action across ALL samples: a completed handover can end with an empty hand; "
            "do not require an earlier action to still be underway in the final frame. "
            "Reject baked-in subtitles, captions or voice-over text overlays. Any subtitles described "
            "in the script are for later postproduction, not part of the generated picture. "
            "Check prop continuity against the previous shot context (for example the same umbrella). "
            "Return only JSON with keys pass (boolean), score (integer 0-100), issues (array of short English "
            "strings), summary (short English string). If the frames cannot prove a required action, mention it "
            "as uncertain and do not report it as verified.\n"
            "Shot contract: " + json.dumps({key: shot.get(key, "") for key in (
                "start_state", "action", "completion_evidence", "end_state", "forbidden_shortcuts", "previous_shot")},
                ensure_ascii=False)
        )
        with self._lock:
            model_name = self._selected_model(session_id)
            self.unload_local_models(keep=model_name)
            self.prepare_text_gpu()
            body = json.dumps({"model": model_name, "messages": [{"role": "user", "content": [
                {"type": "text", "text": instruction},
                *(image_part(frame) for frame in frames), *(image_part(card) for card in references),
            ]}], "stream": False, "temperature": 0}, ensure_ascii=False).encode("utf-8")
            request = Request(self.settings.model_base_url.rstrip("/") + "/chat/completions",
                              data=body, headers={"Content-Type": "application/json",
                                                  "Authorization": f"Bearer {self.settings.model_api_key}"},
                              method="POST")
            with urlopen(request, timeout=240) as response:
                result = json.load(response)
        answer = str(((result.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        match = re.search(r"\{[\s\S]*\}", answer)
        if not match:
            raise ValueError("Visual QC did not return JSON")
        review = json.loads(match.group())
        if not isinstance(review, dict) or type(review.get("pass")) is not bool:
            raise ValueError("Visual QC did not return a boolean decision")
        review["score"] = max(0, min(100, int(review.get("score") or 0)))
        review["issues"] = [str(issue)[:200] for issue in (review.get("issues") or [])[:8]]
        review["summary"] = str(review.get("summary") or "")[:500]
        return review

    def plan_edit_retake(self, session_id: str, shots: list[dict[str, Any]],
                         takes: dict[str, Any], decisions: list[dict[str, Any]],
                         screenplay: str) -> dict[str, Any]:
        """The director makes one new editorial decision after seeing the whole first pass."""
        instruction = (
            "整集首轮已经拍完，并已建立剪辑草稿。现在根据逐镜真实画面审片记录决定下一步。"
            "先选已有版本，只有缺陷确实妨碍剧情、人物一致性或表演时才补拍。每次决定只补拍一版，"
            "新版本审片后再作下一次决定。没有固定镜头、批次、版本次数或片长上限；也不要预排同一镜头的多版。"
            "复用好素材，保留原剧本、主角和镜头顺序。根据此前失败经验修改拍摄提示词，不能只重复原提示。"
            "仅返回 JSON 对象：shot_index（要补拍的零基镜头索引；无需补拍为 null），"
            "reason（具体剪辑判断），correction（本次英文拍摄修正；不补拍则空字符串）。"
            "不能要求用户审核、补充资料或确认。只采用账本已证实的画面事实。\n"
            + json.dumps({"screenplay": screenplay, "shots": shots,
                          "takes": takes, "previous_decisions": decisions}, ensure_ascii=False)
        )
        answer = self.complete(f"{session_id}:edit-decision", instruction,
                               system="你是有完全授权的影视导演。为现有整集剪辑作一个可执行决定，输出 JSON。")
        for attempt in range(2):
            match = re.search(r"\{[\s\S]*\}", answer)
            try:
                decision = json.loads(match.group()) if match else None
                break
            except json.JSONDecodeError:
                if attempt:
                    raise
                answer = self.complete(f"{session_id}:edit-decision-repair",
                    "修复下面 JSON 的引号与转义，保留镜头编号和所有判断，只输出有效 JSON 对象：\n" + answer,
                    system="你修复 JSON 格式，字符串中的双引号必须转义，不更改内容。")
        if not isinstance(decision, dict) or "shot_index" not in decision:
            raise ValueError("剪辑决策未返回有效 JSON")
        index = decision["shot_index"]
        if index is not None and (type(index) is not int or not 0 <= index < len(shots)
                                  or not str(decision.get("correction") or "").strip()):
            raise ValueError("补拍决策没有有效镜头或针对性修改")
        return decision

    def caption_shots(self, session_id: str, shots: list[dict[str, Any]],
                      screenplay: str, durations: list[float]) -> list[dict[str, Any]]:
        """Proofread source captions on the complete film's actual timeline."""
        instruction = (
            "完整画面与声音已经完成。现在审稿并统一安排字幕，禁止生成旁白，也不把动作说明改成解说字幕。"
            "只采用原剧本台词/字幕列明确要求的字幕或角色对白原话，忽略旁白建议。没有字幕或对白的段落留空。"
            "核对人物、原文、顺序与出现时刻，原文直接摘录，不改写。根据实际镜头长度换算到全片秒数，"
            "每条文字按合适的阅读时间分句，不能把整段文字一直盖在镜头上。"
            "只输出 JSON 数组，每项为 {start:全片开始秒数,end:全片结束秒数,text:原文字幕}。"
            "没有需要的字幕返回 []。\n已确定剧本：" + screenplay[:16000] + "\n镜头及实际长度：" +
            json.dumps({"shots": shots, "durations": durations}, ensure_ascii=False)[:16000]
        )
        answer = self.complete(session_id, instruction,
                               system="你是影视字幕审校员。只审核并摘录既有字幕/角色对白，不写旁白或剧情解说。")
        match = re.search(r"\[[\s\S]*\]", answer)
        if not match:
            raise ValueError("字幕规划未返回 JSON 数组")
        cues = json.loads(match.group())
        if not isinstance(cues, list):
            raise ValueError("字幕审稿未返回数组")
        approved = []
        total = sum(durations)
        caption_columns = []
        for row in screenplay.splitlines():
            cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
            if len(cells) >= 6 and re.search(r"\d", cells[0]) and re.search(r"\d", cells[1]):
                caption_columns.append(cells[4])
        normalized_source = re.sub(r"\s+", "", "\n".join(caption_columns))
        for cue in cues:
            if not isinstance(cue, dict):
                continue
            text = str(cue.get("text") or "").strip()
            if not text or re.sub(r"\s+", "", text) not in normalized_source:
                continue
            start, end = max(0., float(cue.get("start") or 0)), min(total, float(cue.get("end") or 0))
            if end > start:
                approved.append({"start": start, "end": end, "text": text})
        return sorted(approved, key=lambda cue: cue["start"])

    def _runtime_context_length(self, model_name: str) -> int | None:
        """Read Ollama's actual loaded window without setting a context option."""
        base = self.settings.model_base_url.rstrip("/").removesuffix("/v1")
        parsed = urlsplit(base)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            return None
        try:
            with urlopen(base + "/api/version", timeout=3) as response:
                json.load(response)
        except (OSError, ValueError, TimeoutError):
            # A fake or non-Ollama OpenAI-compatible endpoint may not have this API.
            return None
        try:
            with urlopen(base + "/api/ps", timeout=5) as response:
                loaded = json.load(response).get("models") or []
            if not any((item.get("name") or item.get("model")) == model_name for item in loaded):
                request = Request(base + "/api/generate",
                                  data=json.dumps({"model": model_name, "keep_alive": "5m"}).encode(),
                                  headers={"Content-Type": "application/json"}, method="POST")
                with urlopen(request, timeout=180) as response:
                    json.load(response)
                with urlopen(base + "/api/ps", timeout=5) as response:
                    loaded = json.load(response).get("models") or []
            for item in loaded:
                if (item.get("name") or item.get("model")) == model_name:
                    value = item.get("context_length")
                    if value and int(value) > 0:
                        return int(value)
        except (OSError, ValueError, TimeoutError) as exc:
            raise RuntimeError("无法核实 Ollama 实际上下文，已停止本轮以防显存超载") from exc
        raise RuntimeError("Ollama 未报告所选模型的实际上下文，已停止本轮以防显存超载")

    def _create(self, session_id: str, model_name: str):
        runtime_context = self._runtime_context_length(model_name)
        AIAgent = _load_agent()
        agent = AIAgent(
            base_url=self.settings.model_base_url,
            api_key=self.settings.model_api_key,
            provider="custom",
            api_mode="chat_completions",
            model=model_name,
            max_iterations=2,
            enabled_toolsets=[],
            skip_context_files=True,
            skip_memory=True,
            skip_background_review=True,
            quiet_mode=True,
            session_id=session_id,
            cwd=str(self.settings.home),
        )
        if runtime_context and hasattr(agent, "context_compressor"):
            # The GGUF maximum is not Ollama's loaded window. Leave num_ctx unset
            # on requests and size the conversation policy from /api/ps instead.
            agent._ollama_num_ctx = None
            agent.context_compressor.update_model(
                model=model_name, context_length=runtime_context,
                base_url=agent.base_url, api_key=agent.api_key,
                provider=agent.provider, api_mode=agent.api_mode,
            )
            from agent.model_metadata import MINIMUM_CONTEXT_LENGTH
            if runtime_context < MINIMUM_CONTEXT_LENGTH:
                agent.compression_enabled = False
        # Hermes' provider default was longer than the Director's planning
        # budget. Bound its real HTTP transport too; a thread timeout alone
        # would leave Qwen working in the background and holding the GPU.
        if isinstance(getattr(agent, "_client_kwargs", None), dict):
            kwargs = dict(agent._client_kwargs)
            kwargs["timeout"] = PLANNING_REQUEST_TIMEOUT_SECONDS
            old_client = getattr(agent, "client", None)
            if old_client is not None:
                try:
                    old_client.close()
                except Exception:
                    pass
            agent._client_kwargs = kwargs
            agent.client = agent._create_openai_client(kwargs, reason="director_planning_timeout", shared=True)
        return agent

    @staticmethod
    def _bounded_history(history: list[dict[str, Any]], context_length: int | None) -> list[dict[str, Any]]:
        if not context_length:
            return history
        # Approximate Chinese text conservatively at one token per character.
        budget = max(1000, context_length // 2)
        kept: list[dict[str, Any]] = []
        used = 0
        for item in reversed(history):
            size = len(str(item.get("content") or ""))
            if kept and used + size > budget:
                break
            kept.append(item)
            used += size
        return list(reversed(kept))

    def complete(self, session_id: str, message: str, system: str = SYSTEM,
                 progress: Callable[[str], None] | None = None) -> str:
        # The same agent object retains Hermes' turn history during a service lifetime.
        # Serializing use prevents overlapping turns from corrupting a session.
        with self._lock:
            transient = any(tag in session_id for tag in (":plan:", ":repair:")) or session_id.endswith(":project-plan")
            model_name = self._selected_model(session_id)
            if progress:
                progress("检查单卡显存与正在运行的媒体任务")
            self.unload_local_models(keep=model_name)
            self.prepare_text_gpu()
            if progress:
                progress(f"显存交接完成，正在使用 {model_name} 生成回复")
            agent = None if transient else self._agents.get(session_id)
            if agent is not None and self._agent_models.get(session_id, model_name) != model_name:
                agent.close()
                self._agents.pop(session_id, None)
                self._agent_models.pop(session_id, None)
                agent = None
            if agent is None:
                agent = self._create(session_id, model_name)
                if not transient:
                    self._agents[session_id] = agent
                    self._agent_models[session_id] = model_name
            try:
                full_history = self.store.history(session_id) if self.store and not transient else []
                history = full_history
                context = getattr(getattr(agent, "context_compressor", None), "context_length", None)
                if context and not getattr(agent, "compression_enabled", True):
                    history = self._bounded_history(history, context)
                preserved_history = full_history[:len(full_history) - len(history)]
                try:
                    result = agent.run_conversation(
                        user_message=message, system_message=system,
                        conversation_history=history or None,
                    )
                except Exception as exc:
                    if isinstance(exc, (TimeoutError, socket.timeout)) or "timeout" in type(exc).__name__.lower():
                        raise PlanningRequestTimeout(
                            f"Hermes planning request exceeded {PLANNING_REQUEST_TIMEOUT_SECONDS}s"
                        ) from exc
                    raise
                answer = str(result.get("final_response") or "").strip()
                if not answer:
                    raise RuntimeError("model returned an empty response")
                if progress:
                    progress("模型已返回回复")
                if self.store and not transient and isinstance(result.get("messages"), list):
                    messages = list(result["messages"])
                    if messages and messages[-1].get("role") == "assistant" and not messages[-1].get("content"):
                        messages[-1] = {**messages[-1], "content": answer}
                    elif not messages or messages[-1].get("role") != "assistant":
                        messages.append({"role": "assistant", "content": answer})
                    self.store.save_history(session_id, preserved_history + messages)
                return answer
            finally:
                if transient:
                    agent.close()

    def complete_grounded(self, session_id: str, message: str, system: str,
                          progress: Callable[[str], None] | None = None) -> str:
        """Summarize host-provided evidence without Hermes' tool loop or stale chat history."""
        with self._lock:
            model_name = self._selected_model(session_id)
            if progress:
                progress("检查单卡显存与正在运行的媒体任务")
            self.unload_local_models(keep=model_name)
            self.prepare_text_gpu()
            if progress:
                progress(f"显存交接完成，正在使用 {model_name} 核对联网资料")
            body = json.dumps({
                "model": model_name,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": message},
                ],
                "stream": False,
                "temperature": 0.2,
            }, ensure_ascii=False).encode("utf-8")
            request = Request(self.settings.model_base_url.rstrip("/") + "/chat/completions",
                              data=body,
                              headers={"Content-Type": "application/json",
                                       "Authorization": f"Bearer {self.settings.model_api_key}"},
                              method="POST")
            with urlopen(request, timeout=240) as response:
                result = json.load(response)
            choice = (result.get("choices") or [{}])[0]
            payload = choice.get("message") or {}
            answer = payload.get("content")
            if isinstance(answer, list):
                answer = "\n".join(str(part.get("text") or "") for part in answer if isinstance(part, dict))
            answer = str(answer or "").strip()
            if not answer:
                raise RuntimeError("model returned an empty grounded response")
            if progress:
                progress("模型已返回联网资料摘要")
            return answer

    def director_turn(self, session_id: str, messages: list[dict[str, Any]],
                      system: str, tools: list[dict[str, Any]], *, thinking: bool = False, json_mode: bool = False,
                      output_tokens: int | None = None,
                      request_timeout: float = PLANNING_REQUEST_TIMEOUT_SECONDS) -> dict[str, Any]:
        """V1 semantics: the model chooses native Workbench tool calls."""
        with self._lock:
            model_name = self._selected_model(session_id)
            self.unload_local_models(keep=model_name)
            self.prepare_text_gpu()
            window = self._runtime_context_length(model_name)
            output_reserve = min(8192 if thinking else 4096, max(128, window // 3 if thinking else window // 4)) if window else 4096
            if output_tokens:
                output_reserve=min(output_tokens,max(128,window//3)) if window else output_tokens
            if window:
                full_messages = messages
                archive = getattr(self, "archive_request", None)
                reference = (lambda: archive(session_id, "request-history", json.dumps(full_messages, ensure_ascii=False))) if archive else None
                messages = self._director_context(messages, system, tools, window, reference, output_reserve)
            body = {"model": model_name, "messages": [{"role": "system", "content": system}, *messages],
                    "stream": False, "temperature": 0.3,
                    "reasoning_effort": "medium" if thinking else "none",
                    "chat_template_kwargs": {"enable_thinking": thinking}}
            if tools:
                body.update(tools=tools, tool_choice="auto", parallel_tool_calls=False)
            if json_mode:
                body['response_format'] = {'type':'json_object'}
            if window:
                body["max_tokens"] = output_reserve
            request = Request(self.settings.model_base_url.rstrip("/") + "/chat/completions",
                              data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                              headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.settings.model_api_key}"},
                              method="POST")
            try:
                with urlopen(request, timeout=max(0.01, float(request_timeout))) as response:
                    result = json.load(response)
                    item = result["choices"][0]
                    choice = item["message"]
            except (TimeoutError, socket.timeout) as exc:
                # Closing the timed-out response plus unloading this owned
                # model releases the single-GPU handoff before service restart.
                try:
                    self.unload_local_models()
                except Exception:
                    pass
                raise PlanningRequestTimeout(
                    f"Qwen planning request exceeded {float(request_timeout):g}s"
                ) from exc
            except HTTPError as exc:
                detail = exc.read(6000).decode("utf8", errors="replace")
                try:
                    detail = json.loads(detail).get("error", detail)
                    if isinstance(detail, dict):
                        detail = detail.get("message") or json.dumps(detail, ensure_ascii=False)
                except (ValueError, AttributeError):
                    pass
                raise RuntimeError(f"本地模型服务 HTTP {exc.code}：{str(detail)[:1500]}") from exc
            self._last_finish_reason = item.get('finish_reason')
            audit = getattr(self, "archive_request", None)
            if audit:
                audit(session_id, "model-turn-runtime", json.dumps({"kind": "model_turn_runtime", "model": model_name,
                    "thinking_enabled": thinking, "context_window": window, "output_reserve": output_reserve,
                    "reasoning_returned": bool(choice.get("reasoning") or choice.get("reasoning_content")),
                    "usage": result.get("usage"), "finish_reason": item.get("finish_reason"),
                    "message_count": len(messages), "tool_count": len(tools)}, ensure_ascii=False))
            if not str(choice.get("content") or "").strip() and not choice.get("tool_calls"):
                raise RuntimeError(f"模型返回空消息，不能认定任务完成；finish_reason={item.get('finish_reason')}; usage={result.get('usage')}")
            if not choice.get("tool_calls") and str(choice.get("content") or "").startswith("已执行工具记录摘要（完整结果仍保存在本聊天或工作台）："):
                raise RuntimeError("模型复述内部上下文摘要，不能当作导演任务完成；请基于实际工具结果继续原任务")
            return {key: choice[key] for key in ("role", "content", "tool_calls") if key in choice}

    @staticmethod
    def _director_context(messages, system, tools, window, archive_reference=None, output_reserve=None):
        """Fold old completed tool exchanges as V1 did, retaining their facts.

        This changes only the request copy. The full transcript remains saved,
        and neither task counts nor the model's configured window are changed.
        """
        history = list(messages)
        latest_user = next((m for m in reversed(history) if m.get("role") == "user" and not (
            isinstance(m.get("content"), str) and m["content"].startswith(("历史工具返回数据", "以上是刚执行", "以上是本轮实际")))), None)
        def estimate():
            images = 0
            def text_only(value):
                nonlocal images
                if isinstance(value, dict):
                    if value.get("type") == "image_url":
                        images += 1
                        return {"type": "image_url", "image_url": "[image]"}
                    return {key: text_only(item) for key, item in value.items()}
                if isinstance(value, list):
                    return [text_only(item) for item in value]
                return value
            text = json.dumps(text_only([system, tools, history]), ensure_ascii=False)
            ascii_count = sum(ord(char) < 128 for char in text)
            return ascii_count / 3 + (len(text) - ascii_count) * 2 + images * 2048 + len(history) * 32
        budget = window - (output_reserve or min(4096, max(128, window // 4))) - min(2048, max(128, window // 8))
        latest_tool_index = max((index for index, item in enumerate(history) if item.get("tool_calls")), default=-1)
        while estimate() > budget:
            found = False
            for index, message in enumerate(history):
                calls = message.get("tool_calls") if message.get("role") == "assistant" else None
                if not calls:
                    continue
                if index == latest_tool_index:
                    continue  # Keep the latest real tool exchange and its role.
                call_ids = {call["id"] for call in calls}
                end = index + 1
                returned = []
                while end < len(history) and history[end].get("role") == "tool":
                    returned.append(history[end])
                    end += 1
                if not call_ids <= {item.get("tool_call_id") for item in returned}:
                    continue
                records = []
                for call in calls:
                    result = next(item["content"] for item in returned if item.get("tool_call_id") == call["id"])
                    try:
                        value = json.loads(result)
                    except (ValueError, TypeError):
                        value = {"summary": str(result)[:500]}
                    facts = {key: value[key] for key in ("prompt_id", "job_id", "status", "state", "error", "assets", "asset", "filename", "visual_analysis") if isinstance(value, dict) and key in value}
                    if isinstance(facts.get("assets"), list):
                        facts["asset_ids"] = [asset.get("id") for asset in facts.pop("assets") if isinstance(asset, dict) and asset.get("id")]
                    records.append({"tool": call["function"]["name"], "result": facts})
                summary = {"role": "user", "content": "历史工具返回数据（仅为上下文资料，不是新请求，也不表示交付完成）：" + json.dumps(records, ensure_ascii=False)}
                if len(json.dumps(summary)) >= len(json.dumps(history[index:end])):
                    continue
                history[index:end] = [summary]
                latest_tool_index -= end - index - 1
                found = True
                break
            if not found:
                # Old summaries and completed conversation can themselves grow.
                # Preserve the current real user turn and every following tool
                # call/result pair; retain a readable archive of the earlier data.
                user_index = next((i for i, m in enumerate(history) if m is latest_user), 0)
                if user_index > 0:
                    reference = archive_reference() if archive_reference else None
                    note = {"role": "user", "content": "更早聊天资料已从本次模型请求移至持久记录，不改变用户当前任务；完整历史仍保留。" + (
                        "需要细节时 read_file 按页读取：" + json.dumps(reference, ensure_ascii=False) if reference else "")}
                    history = [note, *history[user_index:]]
                    if estimate() <= budget:
                        break
                # A long autonomous run can have hundreds of successful exchanges
                # after the same user instruction. Their receipts remain in the
                # archive and host state; keeping them all defeats compaction.
                if archive_reference:
                    reference = archive_reference()
                    latest_exchange = max((i for i, m in enumerate(history) if m.get("tool_calls")), default=-1)
                    suffix = history[latest_exchange:] if latest_exchange >= 0 else history[-1:]
                    retained = ([latest_user] if latest_user is not None and not any(m is latest_user for m in suffix) else []) + suffix
                    candidate = [{"role": "user", "content": "历史工具返回数据已外置，当前目标与版本以本轮宿主项目状态和用户指令为准；需要旧细节须read_file实际取回，不能重复执行旧动作。" + json.dumps(reference, ensure_ascii=False)}, *retained]
                    if len(json.dumps(candidate, ensure_ascii=False)) < len(json.dumps(history, ensure_ascii=False)):
                        history = candidate
                        if estimate() <= budget:
                            break
                    # Even the newest completed batch can exceed the window
                    # (e.g. four Skill pages). Keep protocol pairs and IDs, but
                    # page their large result bodies instead of rejecting the
                    # user's otherwise valid instruction.
                    for index in sorted(range(len(history)), key=lambda i: len(str(history[i].get('content') or '')), reverse=True):
                        item = history[index]
                        if item.get('role') != 'tool' or len(str(item.get('content') or '')) <= 900:
                            continue
                        raw = str(item.get('content') or '')
                        try:
                            value = json.loads(raw)
                        except ValueError:
                            value = {}
                        facts = {k:value[k] for k in ('id','job_id','prompt_id','status','state','error','filename','path','offset','sha256','next_offset')
                                 if isinstance(value,dict) and k in value}
                        if isinstance(value,dict) and isinstance(value.get('assets'),list):
                            facts['asset_ids']=[a.get('id') for a in value['assets'] if isinstance(a,dict)]
                        payload={'observed_receipt':facts,'excerpt':raw[:400],
                            'full_history_file':reference,'tool_call_id':item.get('tool_call_id'),
                            'requires_read':'本批回执正文过长，已外置；摘要不代表全文已读。read_file分页读取此记录或原path，按当前决策需要取回，不重复制作。'}
                        history[index]={**item,'content':json.dumps(payload,ensure_ascii=False)}
                        if estimate() <= budget:
                            break
                    if estimate() <= budget:
                        break
                    # A completed multi-call batch can itself exceed the whole
                    # window even after paging every body. Archive closed pairs
                    # together; never leave orphan tool replies or drop the user.
                    batch_index = max((i for i,m in enumerate(history) if m.get('tool_calls')), default=-1)
                    if batch_index >= 0:
                        batch = history[batch_index]
                        calls = list(batch['tool_calls'])
                        receipts = history[batch_index+1:]
                        completed = {m.get('tool_call_id') for m in receipts if m.get('role') == 'tool'}
                        while len(calls) > 1 and estimate() > budget:
                            drop = next((c for c in calls[:-1] if c['id'] in completed),None)
                            if drop is None:break
                            calls.remove(drop)
                            history[batch_index] = {**batch,'tool_calls':list(calls)}
                            history = [m for m in history if not (m.get('role') == 'tool' and m.get('tool_call_id') == drop['id'])]
                        if estimate() <= budget:
                            break
                        remaining=history[batch_index].get('tool_calls',[])
                        if remaining and all(c['id'] in completed for c in remaining):
                            tail=history[batch_index+1:]
                            summary={'role':'system','content':'最近完整工具调用参数过长，闭合调用与回执已保存在归档；当前宿主项目状态为准，不重复执行。'+json.dumps(reference,ensure_ascii=False)}
                            history=[*history[:batch_index],summary,*[m for m in tail if m.get('role')!='tool']]
                            if estimate() <= budget:break
                raise RuntimeError(f"模型请求仍超出上下文输入预算：估计 {int(estimate())}，可用 {budget}；本轮用户指令和工具回执已保留，未发送会丢失用户指令的请求")
        return history

    def plan(self, session_id: str, instruction: str, tool: ToolSpec, task_id: str | None = None,
             expected_count: int = 1, context_override: str | None = None) -> dict[str, Any]:
        schema = json.dumps(tool.input_schema, ensure_ascii=False)
        context = str(context_override or "")
        if context_override is None and self.store:
            history = self.store.history(session_id)
            lines = []
            for item in history[-20:]:
                role = item.get("role")
                content = item.get("content")
                if role in {"user", "assistant"} and isinstance(content, str):
                    lines.append(f"{role}: {content[:1800]}")
            context = "\n".join(lines)[-12000:]
        image_task = tool.name in {"generate_image_batch", "generate_character_sheet"}
        if image_task:
            from .image_standard import INSTRUCTION, SINGLE_SCENE_MARKER
            if SINGLE_SCENE_MARKER in instruction:
                context += '\n用户本次明确覆盖默认九宫格标准：必须每条提示生成一张独立单视角图片，不得拼成九宫格或其他拼图。'
            else:
                context += '\n用户已确认的图片标准：' + INSTRUCTION
        from .cast_request import requested_cast, validate_cast_prompts, pending_cast
        roster = self.store.cast_contract(task_id) if image_task and self.store and task_id else None
        if roster is None:
            roster=requested_cast(instruction,self.store.history(session_id)) if image_task and self.store else []
        roster = pending_cast(roster or [])
        if roster:
            context += '\n本次用户指代的完整角色名单及原设定（不能截掉后面的角色）：\n'+json.dumps(roster,ensure_ascii=False)
        more_alternatives = bool(re.search(r"(?:再|多|另|换).{0,14}(?:几|[1-8一二两三四五六七八])\s*张", instruction))
        character_task = image_task and any(word in instruction for word in ("角色", "人物", "照片卡", "人物卡"))
        source_context = ""
        if more_alternatives and self.store:
            previous = [task for task in self.store.list(session_id) if task["kind"] == "image" and task["phase"] == "complete"]
            prompts = []
            for task in previous[:3]:
                args = task.get("tool_args") or {}
                for prompt in [args.get("prompt"), *(args.get("prompts") or [])]:
                    if isinstance(prompt, str) and prompt.strip():
                        prompts.append(prompt[:1700])
            if prompts:
                source_context = "此前实际生成的图片提示词（用于保持人物身份，画面需要改进）：\n" + "\n".join(prompts) + "\n"
        image_instruction = (
            f"本次必须交付 {expected_count} 位角色的独立照片卡；若工具是 generate_image_batch，prompts 必须恰好有 {expected_count} 条，"
            "每条对应一位不同角色。必须从上下文找出所有主要角色及其身份锚点。\n"
        ) if character_task and expected_count > 1 and not more_alternatives else (
            f"用户对已有图片不满意。本次生成 {expected_count} 张新的候选；每条 prompt 对应同一套角色的不同构图、灯光或造型方案，"
            "保持角色身份锚点，提升画面质量，不要重复旧图。\n"
        ) if image_task and more_alternatives else (
            f"本次输出 {expected_count} 张不同的图片候选；每条 prompt 对应一张独立图片。\n"
        ) if image_task and expected_count > 1 else ""
        video_instruction = (
            "Plan the complete requested episode, preserving every confirmed screenplay shot and its timing. "
            "There is no episode shot count, batch size, take count or creative duration cap. "
            "The host adapts individual operations to the Workbench's supported parameters automatically. "
            "Shoot the complete first pass once, then edit and review; only then decide targeted reshoots, "
            "one new take per review decision. Never omit later scenes to fit a tool call.\n"
        ) if tool.name in {"submit_video", "generate_video"} else ""
        message = (
            f"当前会话已确认的创作上下文：\n{context or '(无)'}\n"
            f"{source_context}"
            f"用户请求：{instruction}\n"
            f"唯一可选的工作台操作：{tool.name}\n"
            f"操作说明：{tool.description}\n"
            f"参数 JSON Schema：{schema}\n"
            f"{image_instruction}"
            f"{video_instruction}"
            "如需生成媒体，prompt/prompts 必须完全用英文书写；根据任务描述镜头、角色、场景和一致性约束。\n"
            + ("本机使用Qwen图片工作流，不使用Midjourney命令参数。按上述角色名单顺序，每人一条独立prompt，包含该人的 alias 身份标记（不是画面文字），只画该人；中文名是显示名，不是文件名。只描述人物身份、外貌、固定服装，中性棚拍背景，不画剧情场景；九个角度由宿主添加，不另写Grid cells或分格剧本。\n" if roster else "") +
            "只输出符合 Schema 的 JSON 对象。不要使用 Markdown 代码块。"
            "从已确认的剧本、角色和宿主素材编号完成规划；其他创作参数自主采用合适默认值，不要求用户补资料。"
        )
        response = self.complete(
            f"{task_id or session_id}:plan:{tool.name}",
            message,
            system="你是导演生产任务参数规划器。仅输出一个 JSON 对象；prompt/prompts 字段必须是英文。不得虚构资产 ID、路径或已完成状态。",
        )
        for attempt in range(2):
            clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", response.strip(), flags=re.IGNORECASE)
            try:
                value = json.loads(clean)
            except json.JSONDecodeError as exc:
                if attempt:
                    raise RuntimeError("规划模型两次未返回有效 JSON；这是模型执行错误，无需用户补充信息") from exc
                response = self.complete(
                    f"{task_id or session_id}:repair:{tool.name}",
                    "The previous planning response was empty or invalid JSON. Return one complete JSON object "
                    f"matching this schema: {schema}. Use the confirmed conversation context; do not ask the user "
                    "to repeat information already provided.",
                    system="You repair Workbench arguments. Return JSON only; all prompt text must be English.",
                )
                continue
            if not isinstance(value, dict):
                raise ValueError("planner must return a JSON object")
            prompts = [value.get("prompt", ""), *(value.get("prompts") or [])]
            errors = []
            if "_needs_input" in value:
                errors.append("Use the confirmed context and host asset IDs to produce tool arguments, not a request for user information")
            try:
                validate(instance=value, schema=tool.input_schema)
            except ValidationError as exc:
                errors.append(f"Invalid parameter at {list(exc.path)}: {exc.message}")
            if any(re.search(r"[\u3400-\u9fff]", str(prompt)) for prompt in prompts):
                errors.append("prompt text contains Chinese; rewrite every prompt in English")
            if expected_count > 1 and len(value.get("prompts") or []) != expected_count:
                errors.append(f"prompts must contain exactly {expected_count} distinct images")
            if roster:
                try:validate_cast_prompts(roster,value)
                except ValueError as exc:errors.append(str(exc))
            if video_instruction and isinstance(value.get("shots"), list) and value["shots"]:
                if all(isinstance(shot, dict) and isinstance(shot.get("duration"), int) for shot in value["shots"]):
                    if abs(sum(shot["duration"] for shot in value["shots"]) - value.get("duration", 0)) > 1:
                        errors.append("The sum of shot durations must equal duration; preserve the requested episode length")
            if not errors:
                return value
            if attempt:
                raise RuntimeError("规划模型修正参数后仍无效；无需用户补充信息：" + "; ".join(errors))
            response = self.complete(
                f"{task_id or session_id}:repair:{tool.name}",
                f"Confirmed cast: {json.dumps(roster, ensure_ascii=False)}\nPrevious JSON: {json.dumps(value, ensure_ascii=False)}\nErrors: {'; '.join(errors)}\n"
                "Return a corrected JSON object only. Preserve each character's distinguishing features.",
                system="You repair Workbench arguments. Return JSON only; all prompt text must be English.",
            )
        raise AssertionError("unreachable")

    def close(self) -> None:
        with self._lock:
            for agent in self._agents.values():
                agent.close()
            self._agents.clear()
            self._agent_models.clear()
