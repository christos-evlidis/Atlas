"""Fast Direct Gemini API client (REST + SSE streaming) with persistent keep-alive and rolling history summary."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any, AsyncIterator, Sequence

import httpx

from ...agent.commands import parse_line
from ...agent.prompt import load_agent_prompt, load_prompt
from ...core.env import (
    active_gemini_conversation_model,
    active_gemini_router_model,
    active_gemini_stt_model,
    active_gemini_uia_model,
    gemini_api_key,
)
from ...core.logger import log_flow
from ...core.types import Frame, Message
from ...core.win32 import foreground_window
from ...screen.marks import encode_jpeg, prepare_vision_frame
from ...screen.uia import UiaMap, scan_uia_map
from ..base import Provider, ProviderError, StreamTiming
from .live import LiveSession

_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
_SUMMARY_MODEL = "gemini-3.1-flash-lite"
_MAX_RECENT_MESSAGES = 10  # 5 user+model turns
_NO_THINK_MODELS: set[str] = set()


def thinking_config(model: str) -> dict[str, Any] | None:
    if model in _NO_THINK_MODELS:
        return None
    if "2.5" in model or "2.0" in model:
        return {"thinkingBudget": 0}
    if "3.1" in model:
        return {"thinkingLevel": "HIGH"}
    if "3.5" in model or "3.6" in model or "helium" in model:
        return {"thinkingLevel": "MINIMAL"}
    return {"thinkingLevel": "LOW"}


def build_generation_config(model: str, max_tokens: int = 0) -> dict[str, Any]:
    cfg: dict[str, Any] = {"temperature": 0.1}
    if max_tokens > 0:
        cfg["maxOutputTokens"] = max_tokens
    tc = thinking_config(model)
    if tc is not None:
        cfg["thinkingConfig"] = tc
    return cfg


def extract_turn_summary_line(turn: dict[str, Any]) -> str:
    """Extract compact non-image/non-UIA text from one history message for rolling summarization."""
    role = "User" if turn.get("role") == "user" else "Atlas"
    chunks: list[str] = []
    for p in turn.get("parts") or []:
        txt = p.get("text", "")
        if not txt:
            continue
        for marker in ("\n\nDetected UI Elements", "\n\nUI Elements (0..1000 grid):"):
            if marker in txt:
                txt = txt.split(marker, 1)[0]
        cleaned = " ".join(txt.split())
        if cleaned:
            chunks.append(cleaned)
    return f"{role}: {' '.join(chunks)}" if chunks else ""


def extract_primary_click(reply: str) -> str | None:
    """Return normalized 'click X Y...' if `reply` only performs a single click (ignoring done/wait)."""
    actions = [
        " ".join(ln.strip().lower().split())
        for ln in reply.splitlines()
        if ln.strip() and not ln.strip().lower().startswith(("done ", "done\"", "wait "))
    ]
    if len(actions) == 1 and actions[0].startswith("click "):
        return actions[0]
    return None


class GeminiProvider(Provider):
    """Direct Gemini SSE + Live WebSocket provider with rolling history compaction."""

    def __init__(self, model: str = "gemini-4-helium") -> None:
        self.model = model or "gemini-4-helium"
        self.name = f"gemini:{self.model}"
        self._pending_audio: bytes | None = None
        self._pending_live_audio = False
        self._pending_uia: UiaMap | None = None
        self._last_uia_click: str | None = None
        self._task_audio_part: dict[str, Any] | None = None
        self.timing = StreamTiming()
        self._contents: list[dict[str, Any]] = []
        self._conversation_contents: list[dict[str, Any]] = []
        self._history_summary: str = ""
        self._turn_modes: list[str] = []
        self._summary_task: asyncio.Task | None = None
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None
        self._live = LiveSession()

    @property
    def uses_live_audio(self) -> bool:
        return bool(active_gemini_stt_model())

    def start_live_listen(self, live_pcm, on_partial=None) -> None:
        """Stream live 16 kHz PCM into Gemini Live STT while the user speaks."""
        if self.uses_live_audio:
            self._pending_live_audio = on_partial is None
            self._live.start_listen(live_pcm, on_partial=on_partial)

    def stop_live_listen(self, *, had_speech: bool) -> None:
        """Finish or abort the active live PCM stream."""
        self._live.stop_listen(had_speech=had_speech)
        if not had_speech:
            self._pending_live_audio = False

    def set_next_audio(self, wav_bytes: bytes | None) -> None:
        """Attach raw WAV audio once for fallback/non-live Turn 1 requests."""
        self._pending_audio = wav_bytes or None

    def set_next_uia(self, uia_map: UiaMap | None) -> None:
        """Provide a pre-scanned UIA map for the upcoming turn to avoid rescanning."""
        self._pending_uia = uia_map

    def get_http_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._http_client is None or self._http_client.is_closed or self._http_loop is not loop:
            self._http_client = httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=5.0))
            self._http_loop = loop
        return self._http_client

    async def warm(self) -> None:
        """Pre-warm HTTP client/implicit prefix cache and pre-connect the Live WebSocket."""
        key = gemini_api_key()
        if not key:
            return
        t0 = time.monotonic()

        async def warm_model(target: str, prompt_name: str = "agent") -> None:
            url = f"{_API_BASE}/{target}:generateContent"
            body = {
                "systemInstruction": {"parts": [{"text": load_prompt(prompt_name)}]},
                "contents": [{"role": "user", "parts": [{"text": "ready"}]}],
                "generationConfig": build_generation_config(target, 1),
            }
            await self.get_http_client().post(url, headers={"x-goog-api-key": key}, json=body)
            log_flow("gemini_warm", f"{target} ({prompt_name} cache primed)", elapsed_ms=(time.monotonic() - t0) * 1000)

        async def warm_live_socket() -> None:
            if self.uses_live_audio:
                await self._live.ensure_connected()

        uia_model = active_gemini_uia_model()
        router_model = active_gemini_router_model()
        conversation_model = active_gemini_conversation_model()
        tasks = [
            warm_model(self.model, "agent"),
            warm_model(router_model, "router"),
            warm_model(conversation_model, "conversation"),
            warm_live_socket(),
        ]
        if uia_model != self.model:
            tasks.append(warm_model(uia_model, "agent"))
        await asyncio.gather(*tasks, return_exceptions=True)

    async def refresh_summary_async(self, prior_summary: str, older_block: str) -> None:
        """Refine the rolling summary of all older conversation turns asynchronously."""
        key = gemini_api_key()
        if not key or not older_block.strip():
            return
        t0 = time.monotonic()
        prompt = load_prompt("summary").format(
            prior_summary=prior_summary or "(none)",
            older_block=older_block,
        )
        try:
            resp = await self.get_http_client().post(
                f"{_API_BASE}/{_SUMMARY_MODEL}:generateContent",
                headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                json={
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.0, "maxOutputTokens": 260, "thinkingConfig": {"thinkingBudget": 0}},
                },
                timeout=httpx.Timeout(6.0, connect=3.0),
            )
            if resp.status_code < 400:
                cands = (resp.json() or {}).get("candidates") or []
                if cands:
                    text = "".join(
                        str(p.get("text", ""))
                        for p in (cands[0].get("content") or {}).get("parts") or []
                        if p.get("text") and not p.get("thought")
                    ).strip()
                    if text:
                        self._history_summary = text
                        log_flow("history_summary", f"chars={len(text)}", elapsed_ms=(time.monotonic() - t0) * 1000)
        except Exception:
            pass

    def compact_history(self, *, has_fresh_audio: bool) -> list[dict[str, Any]]:
        """Keep the last 5 turns intact while cumulatively summarizing all older turns."""
        if len(self._contents) > _MAX_RECENT_MESSAGES:
            split_idx = len(self._contents) - _MAX_RECENT_MESSAGES
            while split_idx < len(self._contents) and self._contents[split_idx].get("role") != "user":
                split_idx += 1
            older = self._contents[:split_idx]
            self._contents = self._contents[split_idx:]
            older_lines = [ln for ln in (extract_turn_summary_line(t) for t in older) if ln]
            if older_lines:
                older_block = "\n".join(older_lines)
                prior = self._history_summary
                # Immediate deterministic digest ensures zero context gap while LLM summary runs asynchronously.
                combined = f"{prior}\n{older_block}".strip() if prior else older_block
                self._history_summary = combined[-1800:]
                if self._summary_task is not None and not self._summary_task.done():
                    self._summary_task.cancel()
                self._summary_task = asyncio.create_task(self.refresh_summary_async(prior, older_block))

        audio_left = 0 if (has_fresh_audio or self.uses_live_audio) else 1
        kept_contents: list[dict[str, Any]] = []
        for turn in reversed(self._contents):
            if turn.get("role") == "user":
                kept_parts = []
                for p in turn.get("parts", []):
                    inl = p.get("inlineData")
                    if inl:
                        mime = str(inl.get("mimeType", ""))
                        if mime.startswith("image/"):
                            continue
                        if mime.startswith("audio/"):
                            if audio_left > 0:
                                audio_left -= 1
                                kept_parts.append(p)
                            continue
                    txt = p.get("text", "")
                    if txt:
                        for marker in ("\n\nDetected UI Elements", "\n\nUI Elements (0..1000 grid):"):
                            if marker in txt:
                                txt = txt.split(marker, 1)[0]
                        if txt.strip():
                            kept_parts.append({"text": txt.strip()})
                kept_contents.append({"role": "user", "parts": kept_parts or [{"text": "(prior screenshot)"}]})
            else:
                kept_contents.append(turn)
        kept_contents.reverse()
        while kept_contents and kept_contents[0].get("role") != "user":
            kept_contents.pop(0)

        if self._history_summary:
            kept_contents = [
                {"role": "user", "parts": [{"text": f"Summary of earlier conversation turns:\n{self._history_summary}"}]},
                {"role": "model", "parts": [{"text": "Understood."}]},
                *kept_contents,
            ]

        if self._task_audio_part is not None and not has_fresh_audio:
            has_audio = any(
                any((p.get("inlineData") or {}).get("mimeType", "").startswith("audio/") for p in (t.get("parts") or []))
                for t in kept_contents
                if t.get("role") == "user"
            )
            if not has_audio and kept_contents:
                kept_contents[0]["parts"] = [self._task_audio_part, *kept_contents[0].get("parts", [])]
        return kept_contents

    async def finish_live_transcript(self) -> str:
        """Finalize the active Live STT stream and return the complete transcript."""
        self._pending_live_audio = False
        return (await self._live.finish_transcript()).strip()

    def record_conversation_turn(self, user_text: str, assistant_text: str) -> None:
        """Record a clean plain-text turn for conversation/router context without raw agent commands."""
        u = user_text.strip()
        a = assistant_text.strip()
        if not u or not a:
            return
        self._conversation_contents.append({"role": "user", "parts": [{"text": u}]})
        self._conversation_contents.append({"role": "model", "parts": [{"text": a}]})
        if len(self._conversation_contents) > 10:
            self._conversation_contents = self._conversation_contents[-10:]

    async def classify_route(self, transcript: str) -> str:
        """Classify transcript into 'conversation', 'agent', or 'exit' using the fast router model."""
        key = gemini_api_key()
        if not key or not transcript.strip():
            return "agent"
        t0 = time.monotonic()
        model = active_gemini_router_model()
        win = foreground_window()
        recent_lines: list[str] = []
        for turn in self._conversation_contents[-4:]:
            role = "User" if turn.get("role") == "user" else "Atlas"
            txt = " ".join(str(p.get("text", "")) for p in (turn.get("parts") or [])).strip()
            if txt:
                recent_lines.append(f"{role}: {txt[:160]}")
        ctx_parts = [f"Active window: {win}"]
        if recent_lines:
            ctx_parts.append("Recent conversation:\n" + "\n".join(recent_lines))
        ctx_parts.append(f"User just said: {transcript.strip()}")
        body = {
            "systemInstruction": {"parts": [{"text": load_prompt("router")}]},
            "contents": [{"role": "user", "parts": [{"text": "\n\n".join(ctx_parts)}]}],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": 8,
                "thinkingConfig": {"thinkingLevel": "LOW"},
            },
        }
        route = "agent"
        try:
            resp = await self.get_http_client().post(
                f"{_API_BASE}/{model}:generateContent",
                headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                json=body,
                timeout=httpx.Timeout(4.0, connect=2.0),
            )
            if resp.status_code < 400:
                cands = (resp.json() or {}).get("candidates") or []
                if cands:
                    raw = "".join(
                        str(p.get("text", ""))
                        for p in (cands[0].get("content") or {}).get("parts") or []
                        if p.get("text") and not p.get("thought")
                    ).strip().upper()
                    if "EXIT" in raw:
                        route = "exit"
                    elif "CONVERSATION" in raw:
                        route = "conversation"
        except Exception:
            route = "agent"
        log_flow("router", f"route={route} text={transcript[:60]!r}", elapsed_ms=(time.monotonic() - t0) * 1000)
        return route

    async def stream_conversation(self, transcript: str) -> AsyncIterator[str]:
        """Stream a fast text-only conversational reply without UIA or screenshots."""
        key = gemini_api_key()
        if not key:
            raise ProviderError("GEMINI_API_KEY is not set.")
        model = active_gemini_conversation_model()
        user_turn = {"role": "user", "parts": [{"text": transcript.strip()}]}
        contents = list(self._conversation_contents[-10:]) + [user_turn]
        body = {
            "systemInstruction": {"parts": [{"text": load_prompt("conversation")}]},
            "contents": contents,
            "generationConfig": build_generation_config(model, 0),
        }
        full_reply = ""
        async with self.get_http_client().stream(
            "POST",
            f"{_API_BASE}/{model}:streamGenerateContent?alt=sse",
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json=body,
        ) as resp:
            if resp.status_code >= 400:
                raise ProviderError(f"Gemini conversation error {resp.status_code}")
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    data = json.loads(payload)
                except Exception:
                    continue
                cands = data.get("candidates") or []
                if not cands:
                    continue
                for part in (cands[0].get("content") or {}).get("parts") or []:
                    if part.get("thought"):
                        continue
                    txt = part.get("text")
                    if txt:
                        full_reply += txt
                        yield txt
        if full_reply.strip():
            self.record_conversation_turn(transcript.strip(), full_reply.strip())

    async def query_rest_uia(
        self,
        key: str,
        sys_text: str,
        prompt_text: str,
        uia_text: str,
        audio_part: dict[str, Any] | None,
        kept_contents: list[dict[str, Any]],
        max_tokens: int,
    ) -> str | None:
        """Fast REST text-only UIA pass. Returns reply text, or None to fall back to vision."""
        uia_model = active_gemini_uia_model()
        t0 = time.monotonic()
        user_parts: list[dict[str, Any]] = []
        if audio_part is not None:
            user_parts.append(audio_part)
        user_parts.append({"text": f"UI Elements (0..1000 grid):\n{uia_text}\n\n{prompt_text}"})
        body = {
            "systemInstruction": {"parts": [{"text": sys_text}]},
            "contents": [*kept_contents, {"role": "user", "parts": user_parts}],
            "generationConfig": build_generation_config(uia_model, max_tokens),
        }
        try:
            resp = await self.get_http_client().post(
                f"{_API_BASE}/{uia_model}:generateContent",
                headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                json=body,
                timeout=httpx.Timeout(10.0, connect=3.0),
            )
            if resp.status_code >= 400:
                return None
            obj = resp.json()
            usage = obj.get("usageMetadata") or {}
            if usage:
                self.timing.input_tokens = usage.get("promptTokenCount")
                self.timing.output_tokens = usage.get("candidatesTokenCount")
            cands = obj.get("candidates") or []
            if not cands:
                return None
            reply = "".join(
                str(p.get("text", ""))
                for p in (cands[0].get("content") or {}).get("parts") or []
                if p.get("text") and not p.get("thought")
            ).strip()
            reply = "\n".join(ln for ln in reply.splitlines() if not ln.strip().startswith("```")).strip()
            dt_ms = (time.monotonic() - t0) * 1000
            if not reply or "NEED_VISION" in reply.upper():
                log_flow("gemini_uia_fallback", f"model={uia_model} -> {self.model}", elapsed_ms=dt_ms)
                return None
            self.timing.mark_token()
            log_flow("gemini_uia_hit", f"model={uia_model}", elapsed_ms=dt_ms)
            return reply
        except Exception:
            return None

    async def stream_vision_sse(
        self,
        key: str,
        sys_text: str,
        max_tokens: int,
    ) -> AsyncIterator[str]:
        """Stream SSE line deltas for `self._contents` and append final model reply."""
        url = f"{_API_BASE}/{self.model}:streamGenerateContent?alt=sse"
        headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
        client = self.get_http_client()
        model_parts: list[str] = []

        for attempt in range(2):
            body = {
                "systemInstruction": {"parts": [{"text": sys_text}]},
                "contents": self._contents,
                "generationConfig": build_generation_config(self.model, max_tokens),
            }
            try:
                async with client.stream(
                    "POST",
                    url,
                    headers=headers,
                    json=body,
                    timeout=httpx.Timeout(30.0, connect=5.0, read=15.0),
                ) as resp:
                    if resp.status_code == 400 and attempt == 0:
                        err_body = (await resp.aread()).decode("utf-8", errors="replace")
                        if "thinking" in err_body.lower():
                            _NO_THINK_MODELS.add(self.model)
                            continue
                        raise ProviderError(f"Gemini 400: {err_body[:300]}", status=400)
                    if resp.status_code >= 400:
                        err_body = (await resp.aread()).decode("utf-8", errors="replace")
                        raise ProviderError(f"Gemini {resp.status_code}: {err_body[:300]}", status=resp.status_code)

                    fence_buf = ""
                    finish_reason = None
                    thoughts_tokens = None
                    block_reason = None
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw or raw == "[DONE]":
                            continue
                        try:
                            obj = json.loads(raw)
                        except Exception:
                            continue
                        pf = obj.get("promptFeedback") or {}
                        if pf.get("blockReason"):
                            block_reason = pf["blockReason"]
                        usage = obj.get("usageMetadata") or {}
                        if usage:
                            self.timing.input_tokens = usage.get("promptTokenCount")
                            self.timing.output_tokens = usage.get("candidatesTokenCount")
                            if usage.get("thoughtsTokenCount") is not None:
                                thoughts_tokens = usage.get("thoughtsTokenCount")
                        cands = obj.get("candidates") or []
                        if not cands:
                            continue
                        if cands[0].get("finishReason"):
                            finish_reason = cands[0]["finishReason"]
                        for p in (cands[0].get("content") or {}).get("parts") or []:
                            chunk = str(p.get("text", ""))
                            if not chunk or p.get("thought"):
                                continue
                            if self.timing.first_token_at is None:
                                self.timing.mark_token()
                            fence_buf += chunk
                            while "\n" in fence_buf:
                                one_line, fence_buf = fence_buf.split("\n", 1)
                                if one_line.strip().startswith("```"):
                                    continue
                                model_parts.append(one_line + "\n")
                                yield one_line + "\n"
                    if fence_buf and not fence_buf.strip().startswith("```"):
                        model_parts.append(fence_buf)
                        yield fence_buf
                    if not model_parts:
                        log_flow(
                            "gemini_empty",
                            f"{self.model} finish={finish_reason} thoughts={thoughts_tokens} block={block_reason}",
                        )
                        if attempt == 0:
                            continue
                break
            except httpx.ReadTimeout:
                if attempt == 0 and self.timing.first_token_at is None:
                    log_flow("gemini_retry", f"{self.model} stalled >15s before first token, retrying")
                    continue
                raise ProviderError("Gemini read timeout (>15s)", status=504)

        full_reply = "".join(model_parts).strip()
        if full_reply:
            self._contents.append({"role": "model", "parts": [{"text": full_reply}]})

    async def stream(
        self,
        messages: Sequence[Message],
        *,
        images: Sequence[Frame] = (),
        max_tokens: int = 0,
    ) -> AsyncIterator[str]:
        key = gemini_api_key()
        if not key:
            raise ProviderError("GEMINI_API_KEY is not set")

        self.timing = StreamTiming(request_start=time.monotonic())
        t0 = self.timing.request_start
        user_msgs = [m.content for m in messages if m.role == "user"]
        prompt_text = user_msgs[-1] if user_msgs else ""
        audio_wav = self._pending_audio
        self._pending_audio = None
        uia_override = self._pending_uia
        self._pending_uia = None
        with_live_audio = self._pending_live_audio and self.uses_live_audio
        self._pending_live_audio = False

        kept_contents = self.compact_history(has_fresh_audio=bool(audio_wav))
        sys_text = load_agent_prompt()

        transcript_task = asyncio.create_task(self._live.finish_transcript()) if with_live_audio else None
        prep_task = asyncio.create_task(asyncio.to_thread(prepare_vision_frame, images[0])) if images else None
        uia_text = "(none)"
        if images:
            uia_map = uia_override if uia_override is not None else await asyncio.to_thread(scan_uia_map, images[0].width, images[0].height)
            uia_text = uia_map.text or "(none)"

        audio_part: dict[str, Any] | None = None
        effective_prompt = prompt_text
        transcript = (await transcript_task).strip() if transcript_task is not None else ""
        if transcript:
            effective_prompt = f"User said: {transcript}\n{prompt_text}"
            self._task_audio_part = None
        elif audio_wav:
            audio_part = {"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(audio_wav).decode("ascii")}}
            self._task_audio_part = audio_part

        runtime_ctx = self.format_runtime_context(images)
        if runtime_ctx:
            effective_prompt = f"{runtime_ctx}\n{effective_prompt}"

        ann_jpeg: bytes | None = None
        vision_prompt = effective_prompt
        if images and prep_task is not None:
            uia_reply = await self.query_rest_uia(
                key,
                sys_text,
                effective_prompt,
                uia_text,
                audio_part,
                kept_contents,
                max_tokens,
            )
            if uia_reply is not None:
                if not any(parse_line(ln) is not None for ln in uia_reply.splitlines()):
                    log_flow("gemini_uia_invalid", f"reply={uia_reply[:120]!r}")
                    uia_reply = None
            if uia_reply is not None:
                click_sig = extract_primary_click(uia_reply)
                if click_sig is not None and click_sig == self._last_uia_click:
                    log_flow("gemini_uia_repeat_fallback", f"{click_sig} -> {self.model}")
                    self._last_uia_click = None
                    uia_reply = None
                else:
                    self._last_uia_click = click_sig
            if uia_reply is not None:
                if not prep_task.done():
                    prep_task.cancel()
                self._turn_modes.append(f"Turn {len(self._turn_modes) + 1}: UIA ({active_gemini_uia_model()})")
                self._contents.append({"role": "user", "parts": ([audio_part] if audio_part else []) + [{"text": effective_prompt}]})
                self._contents.append({"role": "model", "parts": [{"text": uia_reply}]})
                yield uia_reply + "\n"
                return

            ann_jpeg, elems_suffix = await prep_task
            vision_prompt = f"{effective_prompt}{elems_suffix}"

        parts: list[dict[str, Any]] = []
        if ann_jpeg is not None:
            parts.append({"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(ann_jpeg).decode("ascii")}})
            for extra_img in images[1:]:
                if extra_img.image is not None:
                    raw_jpeg = encode_jpeg(extra_img.image, 35)
                    parts.append({"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(raw_jpeg).decode("ascii")}})
        if audio_part is not None:
            parts.append(audio_part)
        parts.append({"text": vision_prompt})

        self._last_uia_click = None
        self._turn_modes.append(f"Turn {len(self._turn_modes) + 1}: Vision ({self.model})")
        self._contents.append({"role": "user", "parts": parts})
        vision_request_contents = [*kept_contents, {"role": "user", "parts": parts}]
        saved_contents = self._contents
        self._contents = vision_request_contents
        try:
            async for chunk in self.stream_vision_sse(key, sys_text, max_tokens):
                yield chunk
        finally:
            if len(self._contents) > len(vision_request_contents):
                saved_contents.append(self._contents[-1])
            self._contents = saved_contents

        ttft_ms = ((self.timing.first_token_at or time.monotonic()) - t0) * 1000
        log_flow(
            "gemini_turn",
            f"model={self.model} audio={int(audio_part is not None)} ttft={ttft_ms:.0f}ms in={self.timing.input_tokens} out={self.timing.output_tokens}",
            elapsed_ms=(time.monotonic() - t0) * 1000,
        )

    def end_task(self) -> None:
        """Reset per-task transient state while keeping conversation & Live WebSocket open for 5s follow-ups."""
        while self._contents and self._contents[-1].get("role") == "user":
            self._contents.pop()
        self._pending_audio = None
        self._pending_live_audio = False
        self._pending_uia = None
        self._task_audio_part = None
        self._live.last_transcript = ""

    def format_runtime_context(self, images: Sequence[Frame] = ()) -> str:
        """Return live Atlas runtime state (pipeline, models, screen, UI, and UIA/Vision turn history)."""
        screen_info = f"{images[0].width}x{images[0].height}" if images else "unknown"
        history = "; ".join(self._turn_modes[-12:]) if self._turn_modes else "none yet"
        return (
            f"[Runtime: os=Windows, screen={screen_info}, "
            f"wake=sherpa-onnx KWS (hey atlas/bill, yo atlas/bill), "
            f"stt={active_gemini_stt_model() or 'wav'}, "
            f"uia_model={active_gemini_uia_model()}, vision_model={self.model}, "
            f"ui=frosted liquid glass atlas (up to 10 connected reply atlass), "
            f"turns_in_conversation={history}]"
        )

    async def aclose(self) -> None:
        """Clear conversation memory and keep an untouched pre-connected Live WebSocket hot."""
        already_clean = not self._contents and not self._history_summary and not self._turn_modes
        if self._summary_task is not None and not self._summary_task.done():
            self._summary_task.cancel()
        self._summary_task = None
        self._history_summary = ""
        self._turn_modes.clear()
        self._last_uia_click = None
        self._contents.clear()
        self._conversation_contents.clear()
        self.end_task()
        if self.uses_live_audio:
            if already_clean and self._live.is_clean_connected():
                return
            await self._live.reset_preconnected()
        else:
            await self._live.close()
