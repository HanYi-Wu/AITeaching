"""Agent turn orchestration: LLM loop, tools, confirmations, sub-agent, draft flush."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
from contextlib import suppress
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from solaire.agent_layer.audit import append_audit
from solaire.agent_layer.cancel_signal import clear_cancel, is_cancelled
from solaire.agent_layer.compactor import summarize_tool_result
from solaire.agent_layer.context import ContextManager, tool_result_to_content
from solaire.agent_layer.guardrails import load_safety_mode, register_approval
from solaire.agent_layer.llm.adapter import LLMAdapter
from solaire.agent_layer.llm.errors import llm_error_message
from solaire.agent_layer.llm.deepseek_tokenizer import (
    context_limit_for_provider,
    estimate_context_prompt_tokens,
)
from solaire.agent_layer.llm.router import LLMSettings, ModelRouter, load_llm_settings

from solaire.agent_layer.models import ChatMessage, InvocationContext, SessionState
from solaire.agent_layer.plan_document import (
    load_plan_steps_from_rel_path,
    normalize_rel_path,
    validate_agent_plan_rel_path,
)
from solaire.agent_layer.task_tracker import (
    build_task_plan_dynamic_block,
    handle_confirmation_resume,
    resolve_plan_and_execution_path,
    set_plan,
    verify_authoritative_actor_and_policy,
)
from solaire.agent_layer.registry import (
    HOST_CONTROL_TOOL_NAMES,
    invoke_registered_tool,
    openai_tools_payload,
    select_tools_for_turn,
    tool_descriptions_for_prompt,
)
from solaire.agent_layer.session import save_session
from solaire.agent_layer.tools import analysis_tools
from solaire.agent_layer.tool_executor import DraftToolContext, run_draft_tool_loop
from solaire.agent_layer.utils import tool_calls_signature
from solaire.agent_layer.llm.token_budget import estimate_messages_tokens
from solaire.agent_layer.llm.prompt_cache import hash_messages_slice_sha12, hash_text_sha12, hash_tools_payload_sha12
from solaire.agent_layer.prompts import (
    build_stable_system_prompt,
    build_tools_system_block,
    dynamic_source_hashes,
    format_page_context_brief,
    whitelist_project_ctx_for_prompt,
)
# task_tracker imports above

from solaire.agent_layer.stream_dispatcher import (
    StreamDispatcher,
    dispatch_agent_turn_sse,
    format_sse_comment,
    format_sse_event,
)

logger = logging.getLogger(__name__)

EmitFn = Callable[[str, dict[str, Any]], Awaitable[None]]

_LENGTH_CONTINUE_PROMPT = (
    "上一条回复因单次输出长度限制被截断。请从截断处无缝继续完成原任务；"
    "不要重复已经输出的内容。如仍需使用工具，可继续调用工具；全部完成后再给出最终结论。"
)
_LENGTH_REPEAT_CONTINUE_PROMPT = (
    "刚才的续写没有产生新的有效内容，或与已经生成的内容重复。"
    "请跳过重复部分，直接从尚未完成的位置继续；不要复述已有内容。"
)
_LENGTH_REPEAT_LIMIT = 3


def _is_loaded_adapter_instance(adapter: Any, module_name: str, class_name: str) -> bool:
    module = sys.modules.get(module_name)
    adapter_type = getattr(module, class_name, None) if module is not None else None
    return isinstance(adapter_type, type) and isinstance(adapter, adapter_type)


def _inject_page_context_into_latest_user_message(
    messages: list[dict[str, Any]], page_context_brief: str
) -> list[dict[str, Any]]:
    """Attach volatile UI context to the active request without persisting it in chat history."""
    brief = page_context_brief.strip()
    if not brief:
        return messages
    injected = [dict(message) for message in messages]
    for index in range(len(injected) - 1, -1, -1):
        message = injected[index]
        if message.get("role") != "user":
            continue
        content = str(message.get("content") or "").strip()
        message["content"] = f"{brief}\n\n## 教师请求\n{content}"
        break
    return injected


def _pack_done_event(settings: LLMSettings, usage_acc: dict[str, int], peak_context_est: int, **more: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"usage": usage_acc, "context_tokens_est": peak_context_est, **more}
    lim = context_limit_for_provider(settings.provider, settings.base_url)
    if lim is not None:
        data["context_limit"] = lim
    return data


def _thinking_for_round(round_idx: int) -> str:
    pool = (
        "正在理解您的问题…",
        "正在查找可用数据…",
        "正在准备下一步…",
        "正在继续处理…",
        "正在汇总信息…",
    )
    return pool[min(round_idx, len(pool) - 1)]


def _tool_calls_arguments_json_ok(tool_calls: list[dict[str, Any]]) -> bool:
    """Incomplete JSON often indicates tool_calls truncated by max_tokens (cf. Anthropic stop_reason guidance)."""
    for tc in tool_calls:
        raw = (tc.get("function") or {}).get("arguments") or "{}"
        try:
            json.loads(raw)
        except json.JSONDecodeError:
            return False
    return True


def _append_or_merge_assistant_text(
    session: SessionState,
    *,
    content: str,
    reasoning_content: str,
    merge_index: int | None,
) -> int | None:
    """Store assistant text, merging auto-continuation chunks while they are adjacent."""
    if not content and not reasoning_content:
        return merge_index
    if merge_index is not None and merge_index == len(session.messages) - 1:
        msg = session.messages[merge_index]
        if msg.role == "assistant" and not msg.tool_calls:
            if content:
                msg.content = (msg.content or "") + content
            if reasoning_content:
                msg.reasoning_content = (msg.reasoning_content or "") + reasoning_content
            session.touch()
            return merge_index
    session.messages.append(
        ChatMessage(
            role="assistant",
            content=content,
            reasoning_content=reasoning_content or "",
        )
    )
    session.touch()
    return len(session.messages) - 1


def _length_chunk_fingerprint(content: str, reasoning_content: str) -> str:
    normalized = " ".join(f"{content}\n{reasoning_content}".split())
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _length_chunk_repeats_existing_tail(
    session: SessionState,
    *,
    partial_index: int | None,
    content: str,
) -> bool:
    """Detect a continuation that restarts a large already-saved text span."""
    if partial_index is None or partial_index < 0 or partial_index >= len(session.messages):
        return False
    chunk = " ".join(content.split())
    if len(chunk) < 240:
        return False
    existing = session.messages[partial_index]
    if existing.role != "assistant":
        return False
    tail = " ".join((existing.content or "")[-12000:].split())
    return chunk in tail


async def _llm_round_call(
    adapter: LLMAdapter,
    api_messages: list[dict[str, Any]],
    tools_payload: list[dict[str, Any]],
    *,
    temperature: float,
    emit: EmitFn,
    max_tokens: int | None = None,
    _allow_tool_retry: bool = True,
) -> tuple[str, list[dict[str, Any]], dict[str, int], str, str]:
    """Returns (full_content, tool_calls, usage_delta, reasoning_content, finish_reason)."""
    usage_delta: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    full_content = ""
    full_reasoning = ""
    tool_calls: list[dict[str, Any]] = []
    finish_reason = "stop"

    try:
        async for chunk in adapter.chat_stream(
            api_messages, tools=tools_payload, temperature=temperature, max_tokens=max_tokens
        ):
            if chunk.delta_content:
                full_content += chunk.delta_content
                await emit("text_delta", {"text": chunk.delta_content})
            if chunk.usage:
                for kk, vv in chunk.usage.items():
                    usage_delta[kk] = usage_delta.get(kk, 0) + int(vv or 0)
            if chunk.accumulated_reasoning is not None:
                full_reasoning = chunk.accumulated_reasoning
            if chunk.finish_reason is not None:
                tool_calls = list(chunk.raw_tool_calls or [])
                finish_reason = chunk.finish_reason
    except NotImplementedError:
        # Only adapters that explicitly lack streaming may fall back. Network
        # errors must not silently repeat a paid request (or duplicate partial text).
        if full_content or full_reasoning:
            raise
        resp = await adapter.chat(
            api_messages, tools=tools_payload, temperature=temperature, max_tokens=max_tokens
        )
        full_content = (resp.content or "").strip()
        if full_content:
            await emit("text_delta", {"text": full_content})
        tool_calls = list(resp.tool_calls or [])
        fr = getattr(resp, "reasoning_content", None)
        full_reasoning = str(fr) if fr is not None else ""
        finish_reason = resp.finish_reason or "stop"
        for kk, vv in resp.usage.items():
            usage_delta[kk] = usage_delta.get(kk, 0) + int(vv or 0)

    if (
        _allow_tool_retry
        and max_tokens
        and finish_reason == "length"
        and tool_calls
        and not _tool_calls_arguments_json_ok(tool_calls)
    ):
        bump = min(int(max_tokens) * 2, 16384)
        if bump > max_tokens:
            return await _llm_round_call(
                adapter,
                api_messages,
                tools_payload,
                temperature=temperature,
                emit=emit,
                max_tokens=bump,
                _allow_tool_retry=False,
            )

    return full_content, tool_calls, usage_delta, full_reasoning, finish_reason


def _rebuild_tools(
    session: SessionState,
    skill_id: str | None,
    include_subtask: bool,
    project_root: Path | None = None,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Rebuild tool selection（仅随显式聚焦域 / 计划模式 / 技能变化，与 App 界面无关）。"""
    tools_selected = select_tools_for_turn(
        skill_id=skill_id,
        include_subtask=include_subtask,
        current_focus=session.current_focus or None,
        project_root=project_root,
        plan_mode_active=session.plan_mode_active,
    )
    return tools_selected, openai_tools_payload(tools_selected)


async def _resolve_plan_and_exec_path(
    project_root: Path,
    session: SessionState,
    project_ctx: dict[str, Any],
    emit: EmitFn,
) -> bool:
    """Resolve plan clear/execution paths from project_ctx. Returns True if should abort turn."""
    return await resolve_plan_and_execution_path(project_root, session, project_ctx, emit)


async def _handle_confirmation_resume(
    *,
    project_root: Path,
    session: SessionState,
    ctx: InvocationContext,
    confirm_action_id: str,
    confirm_accepted: bool,
    emit: EmitFn,
    confirm_questions: list[dict] | None = None,
) -> str | None:
    """Handle confirmation resume. Returns user_message override (or None on early exit)."""
    return await handle_confirmation_resume(
        project_root=project_root,
        session=session,
        ctx=ctx,
        confirm_action_id=confirm_action_id,
        confirm_accepted=confirm_accepted,
        confirm_questions=confirm_questions,
        emit=emit,
    )


async def run_agent_turn(
    project_root: Path,
    session: SessionState,
    *,
    user_message: str | None,
    project_ctx: dict[str, Any],
    mode: str = "execute",
    router: ModelRouter | None = None,
    confirm_action_id: str | None = None,
    confirm_accepted: bool | None = None,
    confirm_questions: list[dict] | None = None,
    max_llm_rounds: int = 14,
    emit: EmitFn,
) -> None:
    """Run one user turn (or confirmation resume). Events via emit."""

    settings = load_llm_settings(project_root)
    rt = router or ModelRouter(settings=settings)
    adapter = rt.main()
    fast_adapter = rt.fast()
    safety_mode = load_safety_mode(project_root)
    max_tokens = settings.max_tokens
    ctx = InvocationContext(
        project_root=project_root,
        session_id=session.session_id,
        mode="suggest" if mode == "suggest" else "execute",
        session=session,
        public_mode=bool(project_ctx.get("_public_mode")),
        host_control_authorized=bool(project_ctx.get("_host_control_authorized", True)),
        platform_user=project_ctx.get("_platform_user") if isinstance(project_ctx.get("_platform_user"), dict) else None,
        platform_root=project_ctx.get("_platform_root"),
    )
    cm = ContextManager(include_subtask_tool=True)
    full_ctx = {**project_ctx, "_project_root": project_root}

    skill_id = project_ctx.get("_skill_id")
    if isinstance(skill_id, str):
        skill_id = skill_id.strip() or None
    else:
        skill_id = None
    pc = project_ctx.get("page_context")
    page_ctx_dict: dict[str, Any] = {}
    if isinstance(pc, dict):
        page_ctx_dict = {str(k): v for k, v in pc.items() if v is not None}

    from solaire.agent_layer import skills as skills_mod

    sk = skills_mod.get_skill(skill_id, project_root) if skill_id else None
    skill_guidance = sk.prompt_fragment if sk else None
    skill_catalog = skills_mod.build_skill_catalog(project_root)
    page_context_brief = format_page_context_brief(page_ctx_dict if page_ctx_dict else None)

    try:
        verify_authoritative_actor_and_policy(
            ctx.platform_root or project_root,
            ctx.platform_user,
            is_ai_call=False,
            llm_root=project_root,
        )
    except Exception as e:
        await emit("error", {"code": "user_inactive", "message": f"权限复核未通过: {e}"})
        save_session(project_root, session)
        await emit("done", {"usage": {}})
        return

    if await _resolve_plan_and_exec_path(project_root, session, project_ctx, emit):
        return

    tools_selected = select_tools_for_turn(
        skill_id=skill_id,
        include_subtask=cm.include_subtask_tool,
        current_focus=session.current_focus or None,
        project_root=project_root,
        plan_mode_active=session.plan_mode_active,
    )
    if ctx.public_mode and not ctx.host_control_authorized:
        tools_selected = [tool for tool in tools_selected if tool.name not in HOST_CONTROL_TOOL_NAMES]
    tools_payload = openai_tools_payload(tools_selected)

    dtc = DraftToolContext(
        project_root=project_root,
        session=session,
        ctx=ctx,
        safety_mode=safety_mode,
        adapter=adapter,
        fast_adapter=fast_adapter,
        emit=emit,
        tools=tools_selected,
    )

    async def process_draft_loop() -> bool:
        return await run_draft_tool_loop(dtc=dtc)

    if confirm_action_id is not None:
        user_message = await _handle_confirmation_resume(
            project_root=project_root,
            session=session,
            ctx=ctx,
            confirm_action_id=confirm_action_id,
            confirm_accepted=confirm_accepted is True,
            confirm_questions=confirm_questions,
            emit=emit,
        )
        if user_message is None:
            return

    if user_message is not None and user_message.strip():
        session.messages.append(ChatMessage(role="user", content=user_message.strip()))
        session.touch()
        await emit("thinking", {"message": _thinking_for_round(0)})

    if session.draft_assistant:
        stopped = await process_draft_loop()
        if stopped:
            return

    usage_acc: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    text = ""
    repeat_count = 0
    last_tool_calls_sig = ""
    peak_context_est = 0
    loop_round = -1
    length_partial_index: int | None = None
    length_last_fingerprint = ""
    length_repeat_count = 0
    continuation_prompt: str | None = None
    prev_plan_mode_for_tools = session.plan_mode_active

    stable_txt = build_stable_system_prompt()
    public_ctx = {k: v for k, v in full_ctx.items() if not str(k).startswith("_") and k != "page_context"}
    # 首次构建（焦点切换后循环内会重建 tools_block_txt / dynamic_txt）
    _desc = tool_descriptions_for_prompt(tools_selected)
    tools_block_txt = build_tools_system_block(_desc)
    _need_rebuild_prompts = False
    _need_rebuild_tools = False
    _need_rebuild_dynamic_hashes = False

    # 缓存 system_parts：仅当 tools/focus/plan_mode/task_plan 变化时才重建，
    # 避免每轮都产生不同的字节序列破坏 DeepSeek KV Cache 前缀匹配。
    # 聚焦信息仅在首轮注入；此后模型从对话历史即可知悉。
    _include_focus = len(session.messages) == 0
    _sys_prefix, _sys_suffix = cm.build_system_parts(
        full_ctx,
        session=session,
        tools=tools_selected,
        skill_guidance=skill_guidance,
        current_focus=session.current_focus or None,
        plan_mode_active=session.plan_mode_active,
        execution_plan_path=session.execution_plan_path,
        skill_catalog=skill_catalog,
        page_context_brief=None,
        include_focus_info=_include_focus,
    )
    # Values that survive across rounds are prepared once. Their dependencies are
    # turn-local: project context, skills, page context and provider settings do
    # not change while a single run_agent_turn is active.
    _wh_ctx = whitelist_project_ctx_for_prompt(public_ctx)
    task_blk = build_task_plan_dynamic_block(session)
    dyn_hs = dynamic_source_hashes(
        project_ctx=_wh_ctx,
        skill_catalog=skill_catalog,
        task_plan_block=task_blk,
        page_context_brief=page_context_brief,
        plan_mode_active=session.plan_mode_active,
        execution_plan_path=session.execution_plan_path,
    )
    stable_sha12 = hash_text_sha12(stable_txt)
    tools_block_sha12 = hash_text_sha12(tools_block_txt)
    tool_schema_sha12 = hash_tools_payload_sha12(tools_payload)
    tool_count = len(tools_payload)

    is_anthropic_adapter = _is_loaded_adapter_instance(
        adapter, "solaire.agent_layer.llm.anthropic_messages", "AnthropicMessagesAdapter"
    )
    is_openai_responses_adapter = _is_loaded_adapter_instance(
        adapter, "solaire.agent_layer.llm.openai_responses", "OpenAIResponsesAdapter"
    )
    provider_system_shape = "dual_system_messages"
    if is_anthropic_adapter:
        provider_system_shape = "merged_system"
    elif is_openai_responses_adapter:
        provider_system_shape = "responses_instructions"
    context_limit = context_limit_for_provider(settings.provider, settings.base_url)

    def _refresh_system_diagnostics() -> tuple[str, str, int, int, str | None]:
        return (
            hash_text_sha12(_sys_prefix),
            hash_text_sha12(_sys_suffix),
            len(_sys_prefix) + len(_sys_suffix),
            len(_sys_prefix),
            hash_text_sha12(f"{_sys_prefix}\n\n{_sys_suffix}") if is_openai_responses_adapter else None,
        )

    (
        cacheable_prefix_sha12,
        dynamic_sha12,
        system_chars,
        cacheable_prefix_chars,
        instructions_sha12,
    ) = _refresh_system_diagnostics()
    est_system_tokens = estimate_messages_tokens(
        [{"role": "system", "content": _sys_prefix}, {"role": "system", "content": _sys_suffix}]
    )
    last_prompt_dependencies = (
        session.current_focus,
        session.plan_mode_active,
        session.execution_plan_path,
    )

    while True:
        loop_round += 1
        if is_cancelled(session.session_id):
            clear_cancel(session.session_id)
            await emit("error", {"code": "cancelled", "message": "已按您的操作停止。"})
            await emit(
                "done",
                _pack_done_event(settings, usage_acc, peak_context_est, cancelled=True),
            )
            save_session(project_root, session)
            return

        await emit("thinking", {"message": _thinking_for_round(loop_round)})

        task_blk_now = build_task_plan_dynamic_block(session)
        if task_blk_now != task_blk:
            task_blk = task_blk_now
            _need_rebuild_prompts = True
            _need_rebuild_dynamic_hashes = True

        current_prompt_dependencies = (
            session.current_focus,
            session.plan_mode_active,
            session.execution_plan_path,
        )
        if current_prompt_dependencies != last_prompt_dependencies:
            _need_rebuild_prompts = True
            _need_rebuild_dynamic_hashes = True
            last_prompt_dependencies = current_prompt_dependencies

        if _need_rebuild_prompts:
            if _need_rebuild_tools:
                _desc = tool_descriptions_for_prompt(tools_selected)
                tools_block_txt = build_tools_system_block(_desc)
                tools_block_sha12 = hash_text_sha12(tools_block_txt)
                tool_schema_sha12 = hash_tools_payload_sha12(tools_payload)
                tool_count = len(tools_payload)
                _need_rebuild_tools = False

            _sys_prefix, _sys_suffix = cm.build_system_parts(
                full_ctx,
                session=session,
                tools=tools_selected,
                skill_guidance=skill_guidance,
                current_focus=session.current_focus or None,
                plan_mode_active=session.plan_mode_active,
                execution_plan_path=session.execution_plan_path,
                skill_catalog=skill_catalog,
                page_context_brief=None,
                include_focus_info=_include_focus,
            )
            (
                cacheable_prefix_sha12,
                dynamic_sha12,
                system_chars,
                cacheable_prefix_chars,
                instructions_sha12,
            ) = _refresh_system_diagnostics()
            est_system_tokens = estimate_messages_tokens(
                [
                    {"role": "system", "content": _sys_prefix},
                    {"role": "system", "content": _sys_suffix},
                ]
            )
            _need_rebuild_prompts = False

        if _need_rebuild_dynamic_hashes:
            dyn_hs = dynamic_source_hashes(
                project_ctx=_wh_ctx,
                skill_catalog=skill_catalog,
                task_plan_block=task_blk,
                page_context_brief=page_context_brief,
                plan_mode_active=session.plan_mode_active,
                execution_plan_path=session.execution_plan_path,
            )
            _need_rebuild_dynamic_hashes = False

        api_messages = cm.build_messages(
            system_prefix=_sys_prefix,
            system_suffix=_sys_suffix,
            session=session,
            user_message=continuation_prompt or "",
        )
        api_messages = _inject_page_context_into_latest_user_message(api_messages, page_context_brief)
        if api_messages and api_messages[-1].get("role") == "user" and api_messages[-1].get("content") == "":
            api_messages.pop()
        continuation_prompt = None

        prompt_token_est = estimate_context_prompt_tokens(settings.provider, settings.base_url, api_messages)
        peak_context_est = max(peak_context_est, prompt_token_est)

        try:
            verify_authoritative_actor_and_policy(
                ctx.platform_root or project_root,
                ctx.platform_user,
                is_ai_call=True,
                llm_root=project_root,
            )
        except Exception as e:
            err_msg = str(e)
            code = "school_ai_disabled" if ("School AI" in err_msg or "AI API" in err_msg) else "user_inactive"
            await emit("error", {"code": code, "message": f"策略复核未通过: {err_msg}"})
            save_session(project_root, session)
            await emit("done", _pack_done_event(settings, usage_acc, peak_context_est))
            return

        try:
            full_content, streamed_tools, udelta, round_reasoning, finish_reason = await _llm_round_call(
                adapter,
                api_messages,
                tools_payload,
                temperature=settings.temperature,
                emit=emit,
                max_tokens=max_tokens,
            )
        except Exception as e:
            await emit("error", {"code": "llm_error", "message": llm_error_message(e)})
            save_session(project_root, session)
            await emit("done", _pack_done_event(settings, usage_acc, peak_context_est))
            return

        round_metrics: dict[str, Any] = {
            "round_index": loop_round,
            "stable_sha12": stable_sha12,
            "cacheable_prefix_sha12": cacheable_prefix_sha12,
            "tools_block_sha12": tools_block_sha12,
            "dynamic_sha12": dynamic_sha12,
            "tool_schema_sha12": tool_schema_sha12,
            "tool_count": tool_count,
            "system_chars": system_chars,
            "cacheable_prefix_chars": cacheable_prefix_chars,
            "est_prompt_tokens": est_system_tokens,
            "history_sha12": hash_messages_slice_sha12(api_messages, start=2),
            "provider_system_shape": provider_system_shape,
            **dyn_hs,
        }
        if instructions_sha12 is not None:
            round_metrics["instructions_sha12"] = instructions_sha12

        round_metrics["context_tokens_est"] = prompt_token_est
        if context_limit is not None:
            round_metrics["context_limit"] = context_limit

        for uk in (
            "prompt_cache_hit_tokens",
            "prompt_cache_miss_tokens",
            "prompt_cache_write_tokens",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
        ):
            if uk in udelta:
                try:
                    round_metrics[uk] = int(udelta[uk] or 0)
                except (TypeError, ValueError):
                    pass

        await emit("context_metrics", round_metrics)

        for kk, vv in udelta.items():
            try:
                iv = int(vv)
            except (TypeError, ValueError):
                continue
            usage_acc[kk] = usage_acc.get(kk, 0) + iv

        if streamed_tools:
            sig = tool_calls_signature(streamed_tools)
            if sig == last_tool_calls_sig:
                repeat_count += 1
            else:
                repeat_count = 0
                last_tool_calls_sig = sig
            if repeat_count >= max_llm_rounds:
                msg = "检测到助手重复发起相同操作，已暂停本轮。"
                await emit("error", {"code": "repeat_loop", "message": msg})
                session.messages.append(
                    ChatMessage(
                        role="assistant",
                        content=msg,
                        reasoning_content=round_reasoning or "",
                    )
                )
                session.touch()
                text = msg
                break

            # Phase 1: check if switch_focus was called; rebuild tools if so
            focus_switched = False
            for tc in streamed_tools:
                fn = tc.get("function") or {}
                if fn.get("name") == "agent.switch_focus":
                    focus_switched = True
                # Phase 4: check for exit_plan_mode → emit plan_ready event
                if fn.get("name") == "agent.exit_plan_mode":
                    pass  # handled after tool execution via draft loop

            session.draft_assistant = {
                "content": full_content or None,
                "reasoning_content": round_reasoning or "",
                "tool_calls": streamed_tools,
            }
            session.draft_tool_results = []
            session.touch()
            stopped = await process_draft_loop()
            if stopped:
                return
            length_partial_index = None
            length_last_fingerprint = ""
            length_repeat_count = 0

            plan_mode_changed = session.plan_mode_active != prev_plan_mode_for_tools
            if focus_switched or plan_mode_changed:
                tools_selected, tools_payload = _rebuild_tools(
                    session, skill_id, cm.include_subtask_tool, project_root
                )
                dtc.tools = tools_selected  # keep dtc in sync for tool validation
                _need_rebuild_prompts = True
                _need_rebuild_tools = True
                prev_plan_mode_for_tools = session.plan_mode_active
                if focus_switched:
                    await emit("focus_changed", {"focus": session.current_focus})

            # Phase 4: if plan mode was just exited, emit plan_ready
            if session.current_plan_path and not session.plan_mode_active:
                plan_path = session.current_plan_path
                plan_content = ""
                try:
                    pp = (project_root / plan_path).resolve()
                    if pp.is_file():
                        plan_content = pp.read_text(encoding="utf-8")[:10000]
                except Exception:
                    pass
                steps = load_plan_steps_from_rel_path(project_root, plan_path)
                if steps:
                    set_plan(session, steps)
                    await emit("task_update", {"steps": list(session.task_plan)})
                plan_norm = normalize_rel_path(plan_path)
                await emit("plan_ready", {
                    "plan_file_path": plan_norm,
                    "content": plan_content,
                })
                session.pending_plan_path = plan_norm
                session.execution_plan_path = None
                session.current_plan_path = None

            continue

        if finish_reason == "length":
            chunk_text = full_content or ""
            chunk_reasoning = round_reasoning or ""
            chunk_fingerprint = _length_chunk_fingerprint(chunk_text, chunk_reasoning)
            repeated_chunk = (
                not chunk_fingerprint
                or chunk_fingerprint == length_last_fingerprint
                or _length_chunk_repeats_existing_tail(
                    session,
                    partial_index=length_partial_index,
                    content=chunk_text,
                )
            )
            if repeated_chunk:
                length_repeat_count += 1
                if length_repeat_count >= _LENGTH_REPEAT_LIMIT:
                    msg = (
                        "检测到助手续写内容连续重复或没有新增内容，已暂停本轮以避免无限重复。"
                        "当前已生成的内容已保留。"
                    )
                    await emit("error", {"code": "repeat_loop", "message": msg})
                    text = (chunk_text or "").strip()
                    break
                save_session(project_root, session)
                continuation_prompt = _LENGTH_REPEAT_CONTINUE_PROMPT
                continue

            length_repeat_count = 0
            length_last_fingerprint = chunk_fingerprint
            length_partial_index = _append_or_merge_assistant_text(
                session,
                content=chunk_text,
                reasoning_content=chunk_reasoning,
                merge_index=length_partial_index,
            )
            save_session(project_root, session)
            continuation_prompt = _LENGTH_CONTINUE_PROMPT
            continue

        text = (full_content or "").strip()
        if text:
            if length_partial_index is not None:
                _append_or_merge_assistant_text(
                    session,
                    content=full_content or "",
                    reasoning_content=round_reasoning or "",
                    merge_index=length_partial_index,
                )
            else:
                session.messages.append(
                    ChatMessage(
                        role="assistant",
                        content=text,
                        reasoning_content=round_reasoning or "",
                    )
                )
                session.touch()
        break

    await emit("done", _pack_done_event(settings, usage_acc, peak_context_est))
    save_session(project_root, session)


SSE_HEARTBEAT_SECONDS = 10


def iter_agent_turn_sse(
    project_root: Path,
    session: SessionState,
    **kwargs: Any,
) -> AsyncIterator[str]:
    """Stream SSE as events are produced."""
    emit_kw = kwargs.pop("emit", None)
    if emit_kw is not None:
        raise ValueError("emit is reserved")

    return dispatch_agent_turn_sse(
        project_root,
        session,
        run_turn_fn=lambda *a, **kw: run_agent_turn(*a, **kw),
        heartbeat_seconds=SSE_HEARTBEAT_SECONDS,
        **kwargs,
    )
