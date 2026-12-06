"""Stateless LangGraph AI Agronomist orchestration with quota, guardrails, and safety confirmation."""

from __future__ import annotations

import json
import logging
import re
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_groq import ChatGroq
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.guardrails import (
    OFF_DOMAIN_REPLY,
    SYSTEM_PROMPT,
    classify_confirmation_reply,
    parse_duration_minutes,
    run_input_guardrails,
)
from app.agent.tools import (
    ALL_TOOLS,
    ToolRuntimeContext,
    control_irrigation_pump,
    reset_tool_context,
    set_tool_context,
)
from app.config import get_settings
from app.db import repository as repo
from app.services.mqtt_pump import PumpControlService
from app.services.sarvam_voice import SarvamVoiceService

logger = logging.getLogger(__name__)

MAX_TOOL_ITERATIONS = 4


class AgronomistState(TypedDict, total=False):
    """State passed across LangGraph nodes for a single independent request."""

    farmer_id: str
    farm_id: str
    active_zone_id: str | None
    raw_input: str
    hint_language_code: str | None
    sanitized_input: str
    language_code: str

    # Control flags
    guardrail_blocked: bool
    blocked_reason: str | None
    quota_exceeded: bool
    pending_handled: bool
    tool_iterations: int

    # Single-turn message sequence (never persisted across user turns)
    messages: Annotated[list[AnyMessage], add_messages]

    # Output
    final_reply: str
    precached_audio_base64: str | None
    used_chars_today: int


def _strip_reasoning_tags(text: str) -> str:
    """Remove accidental <think>...</think> tags if emitted by reasoning models."""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    return re.sub(r"\s+", " ", cleaned).strip()


def _build_llm(llm_override: Any | None = None, bind_tools: bool = True):
    if llm_override is not None:
        return llm_override.bind_tools(ALL_TOOLS) if bind_tools else llm_override
    settings = get_settings()
    api_key = (settings.groq_api_key or "").strip().strip('"').strip("'")
    kwargs: dict[str, Any] = {
        "model_name": settings.groq_model,
        "groq_api_key": api_key,
        "max_tokens": settings.llm_max_tokens,
        "temperature": settings.llm_temperature,
    }
    model_lower = settings.groq_model.lower()
    if "gpt-oss" in model_lower or "qwen" in model_lower:
        kwargs["reasoning_effort"] = "low"
    llm = ChatGroq(**kwargs)
    return llm.bind_tools(ALL_TOOLS) if bind_tools else llm


async def _invoke_llm_safe(
    messages: list[AnyMessage], llm_override: Any | None = None
) -> AIMessage:
    """Invoke LLM with retry & unbound fallback on upstream tool-call validation errors."""
    llm = _build_llm(llm_override, bind_tools=True)
    try:
        return await llm.ainvoke(messages)
    except Exception as exc:  # noqa: BLE001
        if llm_override is not None:
            raise
        logger.warning("LLM tool-bound call failed (%s); retrying with tool reminder.", exc)
        correction = SystemMessage(
            content=(
                "CORRECTION: Only call these exact tools: get_field_probe_readings, "
                "get_weather_forecast, recommend_crops_and_fertilizer, control_irrigation_pump. "
                "Never call repo_browser or any undeclared tool."
            )
        )
        try:
            return await llm.ainvoke(messages + [correction])
        except Exception as retry_exc:  # noqa: BLE001
            logger.warning(
                "LLM tool-bound retry failed (%s); falling back to plain completion.",
                retry_exc,
            )
            plain_llm = _build_llm(llm_override=None, bind_tools=False)
            try:
                return await plain_llm.ainvoke(messages)
            except Exception as final_exc:  # noqa: BLE001
                logger.error("Plain LLM fallback also failed: %s", final_exc)
                return AIMessage(content="")


def build_agronomist_graph(
    session: AsyncSession,
    pump_service: PumpControlService | None = None,
    llm_override: Any | None = None,
):
    """Compile a fresh stateless LangGraph StateGraph bound to request dependencies."""
    settings = get_settings()
    pump_svc = pump_service or PumpControlService()
    tool_node = ToolNode(ALL_TOOLS)

    async def quota_check_node(state: AgronomistState) -> dict:
        farmer_id = state["farmer_id"]
        exceeded, used = await repo.is_quota_exceeded(
            session, farmer_id, settings.daily_char_limit
        )
        lang = state.get("hint_language_code") or "hi-IN"
        if lang == "unknown":
            lang = "hi-IN"
        if exceeded:
            text, audio_b64 = SarvamVoiceService.get_precached_quota_response(lang)
            return {
                "quota_exceeded": True,
                "final_reply": text,
                "precached_audio_base64": audio_b64,
                "language_code": lang,
                "used_chars_today": used,
                "blocked_reason": "daily_quota_exceeded",
            }
        return {"quota_exceeded": False, "used_chars_today": used}

    def route_after_quota(state: AgronomistState) -> Literal["input_guardrail", "__end__"]:
        if state.get("quota_exceeded"):
            return END
        return "input_guardrail"

    async def input_guardrail_node(state: AgronomistState) -> dict:
        check = run_input_guardrails(
            state.get("raw_input", ""),
            hint_language_code=state.get("hint_language_code"),
        )
        if not check.allowed:
            reply = check.canned_reply or ""
            # Count characters for non-empty handled responses (e.g. greetings/off-domain)
            if check.sanitized_text:
                usage = await repo.record_character_usage(
                    session,
                    farmer_id=state["farmer_id"],
                    input_chars=len(check.sanitized_text),
                    output_chars=len(reply),
                )
                used_total = usage.total_chars
            else:
                used_total = state.get("used_chars_today", 0)
            return {
                "guardrail_blocked": True,
                "blocked_reason": check.block_reason,
                "sanitized_input": check.sanitized_text,
                "language_code": check.language_code,
                "final_reply": reply,
                "used_chars_today": used_total,
            }
        return {
            "guardrail_blocked": False,
            "sanitized_input": check.sanitized_text,
            "language_code": check.language_code,
        }

    def route_after_guardrail(
        state: AgronomistState,
    ) -> Literal["pending_confirmation", "__end__"]:
        if state.get("guardrail_blocked"):
            return END
        return "pending_confirmation"

    async def pending_confirmation_node(state: AgronomistState) -> dict:
        farmer_id = state["farmer_id"]
        farm_id = state["farm_id"]
        sanitized = state["sanitized_input"]
        lang = state["language_code"]

        pending = await repo.get_active_pending_pump_confirmation(
            session, farmer_id=farmer_id, farm_id=farm_id
        )
        if pending is None:
            return {"pending_handled": False}

        def _localized(hi: str, mr: str, pa: str, en: str) -> str:
            return {"mr-IN": mr, "pa-IN": pa, "en-IN": en}.get(lang, hi)

        async def _execute_confirmed(dur_minutes: int) -> dict:
            raw_res = await control_irrigation_pump.ainvoke(
                {
                    "farm_id": pending.farm_id,
                    "zone_id": pending.zone_id,
                    "action": pending.action,
                    "duration_minutes": dur_minutes,
                    "confirmed": True,
                    "mode": getattr(pending, "mode", "pesticide_spray"),
                }
            )
            res = json.loads(raw_res)
            if res.get("status") == "tank_empty_blocked":
                reply = _localized(
                    "चेतावनी: लोड सेंसर के अनुसार कीटनाशक टैंक खाली हो गया है, इसलिए पंप अपने आप बंद कर दिया गया है।",
                    "इशारा: लोड सेन्सरनुसार कीटकनाशक टाकी रिकामी झाली आहे, म्हणून पंप आपोआप बंद केला आहे.",
                    "ਚੇਤਾਵਨੀ: ਲੋਡ ਸੈਂਸਰ ਮੁਤਾਬਕ ਕੀਟਨਾਸ਼ਕ ਟੈਂਕ ਖਾਲੀ ਹੋ ਗਿਆ ਹੈ, ਇਸ ਲਈ ਪੰਪ ਬੰਦ ਕਰ ਦਿੱਤਾ ਗਿਆ ਹੈ।",
                    "Warning: Tank is empty per load sensor, so the pump was kept OFF.",
                )
            elif res.get("status") == "executed":
                if pending.action == "ON":
                    reply = _localized(
                        f"{pending.zone_id} में कीटनाशक छिड़काव पंप {dur_minutes} मिनट के लिए चालू कर दिया गया है।",
                        f"{pending.zone_id} मधील कीटकनाशक फवारणी पंप {dur_minutes} मिनिटांसाठी सुरू केला आहे.",
                        f"{pending.zone_id} ਵਿੱਚ ਕੀਟਨਾਸ਼ਕ ਸਪਰੇਅ ਪੰਪ {dur_minutes} ਮਿੰਟਾਂ ਲਈ ਚਾਲੂ ਕਰ ਦਿੱਤਾ ਗਿਆ ਹੈ।",
                        f"{pending.zone_id} pesticide pump turned ON for {dur_minutes} minutes.",
                    )
                else:
                    reply = _localized(
                        f"{pending.zone_id} का कीटनाशक पंप बंद कर दिया गया है।",
                        f"{pending.zone_id} चा कीटकनाशक पंप बंद केला आहे.",
                        f"{pending.zone_id} ਦਾ ਕੀਟਨਾਸ਼ਕ ਪੰਪ ਬੰਦ ਕਰ ਦਿੱਤਾ ਗਿਆ ਹੈ।",
                        f"{pending.zone_id} pump turned OFF.",
                    )
            else:
                reply = _localized(
                    "पंप चालू करने में समस्या आई: हार्डवेयर ऑफ़लाइन है।",
                    "पंप सुरू करण्यात अडचण आली: हार्डवेअर ऑफलाइन आहे.",
                    "ਪੰਪ ਚਾਲੂ ਕਰਨ ਵਿੱਚ ਸਮੱਸਿਆ ਆਈ: ਹਾਰਡਵੇਅਰ ਆਫ਼ਲਾਈਨ ਹੈ।",
                    f"Pump command failed: {res.get('detail', 'hardware offline')}.",
                )
            usage = await repo.record_character_usage(
                session,
                farmer_id=farmer_id,
                input_chars=len(sanitized),
                output_chars=len(reply),
            )
            return {
                "pending_handled": True,
                "final_reply": reply,
                "used_chars_today": usage.total_chars,
            }

        async def _cancel_pending() -> dict:
            await repo.clear_pending_pump_confirmation(session, farmer_id, farm_id)
            reply = _localized(
                f"ठीक है, {pending.zone_id} का पंप कमांड रद्द कर दिया गया है।",
                f"ठीक आहे, {pending.zone_id} चा पंप कमांड रद्द केला आहे.",
                f"ਠੀਕ ਹੈ, {pending.zone_id} ਦਾ ਪੰਪ ਕਮਾਂਡ ਰੱਦ ਕਰ ਦਿੱਤਾ ਗਿਆ ਹੈ।",
                f"Cancelled pump command for {pending.zone_id}.",
            )
            usage = await repo.record_character_usage(
                session,
                farmer_id=farmer_id,
                input_chars=len(sanitized),
                output_chars=len(reply),
            )
            return {
                "pending_handled": True,
                "final_reply": reply,
                "used_chars_today": usage.total_chars,
            }

        intent = classify_confirmation_reply(sanitized)
        stage = getattr(pending, "stage", "awaiting_confirm")

        if stage == "awaiting_duration":
            if intent == "cancel":
                return await _cancel_pending()
            mins = parse_duration_minutes(sanitized)
            if mins is not None:
                return await _execute_confirmed(mins)
            if re.search(
                r"(नमी|moisture|मौसम|बारिश|rain|खाद|fertilizer|फसल|crop|मिट्टी|soil|जानवर|animal|npk|ph)",
                sanitized,
                re.I,
            ):
                return {"pending_handled": False}
            reply = _localized(
                "कृपया मिनट की संख्या बताएं (जैसे 5 या 10 मिनट)।",
                "कृपया किती मिनिटे ते सांगा (उदा. 5 किंवा 10 मिनिटे).",
                "ਕਿਰਪਾ ਕਰਕੇ ਮਿੰਟਾਂ ਦੀ ਗਿਣਤੀ ਦੱਸੋ (ਜਿਵੇਂ 5 ਜਾਂ 10 ਮਿੰਟ)।",
                "Please tell me the duration in minutes (e.g. 5 or 10 minutes).",
            )
            usage = await repo.record_character_usage(
                session,
                farmer_id=farmer_id,
                input_chars=len(sanitized),
                output_chars=len(reply),
            )
            return {
                "pending_handled": True,
                "final_reply": reply,
                "used_chars_today": usage.total_chars,
            }

        # Stage 1: awaiting_confirm
        if intent == "confirm":
            if pending.action == "ON" and pending.duration_minutes <= 0:
                await repo.advance_pending_pump_to_duration(
                    session,
                    farmer_id=farmer_id,
                    farm_id=farm_id,
                    ttl_seconds=settings.pump_confirmation_ttl_seconds,
                )
                reply = _localized(
                    "पंप कितनी देर (कितने मिनट) के लिए चालू रखना है?",
                    "पंप किती वेळ (किती मिनिटे) चालू ठेवायचा आहे?",
                    "ਪੰਪ ਕਿੰਨੀ ਦੇਰ (ਕਿੰਨੇ ਮਿੰਟ) ਲਈ ਚਲਾਉਣਾ ਹੈ?",
                    "For how many minutes should the pump run?",
                )
                usage = await repo.record_character_usage(
                    session,
                    farmer_id=farmer_id,
                    input_chars=len(sanitized),
                    output_chars=len(reply),
                )
                return {
                    "pending_handled": True,
                    "final_reply": reply,
                    "used_chars_today": usage.total_chars,
                }
            return await _execute_confirmed(pending.duration_minutes)

        if intent == "cancel":
            return await _cancel_pending()

        # User asked a new unrelated farming question; proceed to stateless LLM
        return {"pending_handled": False}

    def route_after_pending(
        state: AgronomistState,
    ) -> Literal["agent_llm", "__end__"]:
        if state.get("pending_handled"):
            return END
        return "agent_llm"

    async def agent_llm_node(state: AgronomistState) -> dict:
        messages = list(state.get("messages") or [])
        if not messages:
            # Zero-context: build fresh single-turn prompt with no prior chat history
            zone_line = (
                f"active_zone_id={state['active_zone_id']}\n"
                if state.get("active_zone_id")
                else ""
            )
            user_prompt = (
                f"farm_id={state['farm_id']}\n"
                f"{zone_line}"
                f"language_code={state['language_code']}\n"
                f"Farmer query: {state['sanitized_input']}"
            )
            messages = [
                SystemMessage(content=SYSTEM_PROMPT),
                HumanMessage(content=user_prompt),
            ]
            ai_msg = await _invoke_llm_safe(messages, llm_override)
            new_messages = messages + [ai_msg]
            return {"messages": new_messages, "tool_iterations": 0}

        ai_msg = await _invoke_llm_safe(messages, llm_override)
        return {
            "messages": [ai_msg],
            "tool_iterations": state.get("tool_iterations", 0) + 1,
        }

    def route_after_llm(state: AgronomistState) -> Literal["tools", "finalize"]:
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        has_tool_calls = bool(getattr(last, "tool_calls", None))
        if has_tool_calls and state.get("tool_iterations", 0) < MAX_TOOL_ITERATIONS:
            return "tools"
        return "finalize"

    async def finalize_node(state: AgronomistState) -> dict:
        messages = state.get("messages") or []
        raw_content = ""
        for msg in reversed(messages):
            if isinstance(msg, AIMessage) and msg.content:
                raw_content = str(msg.content)
                break

        reply = _strip_reasoning_tags(raw_content)
        if reply and OFF_DOMAIN_REPLY in reply and reply != OFF_DOMAIN_REPLY:
            stripped = reply.replace(OFF_DOMAIN_REPLY, "").strip()
            if stripped:
                reply = stripped
        if not reply:
            # Check if a ToolMessage succeeded so we don't falsely report offline
            lang = state.get("language_code", "hi-IN")
            for msg in reversed(messages):
                if isinstance(msg, ToolMessage) and msg.content:
                    try:
                        tdata = json.loads(str(msg.content))
                        if tdata.get("status") == "ok" and "zones" in tdata:
                            parts = []
                            for z in tdata["zones"][:2]:
                                zone_id = z["zone_id"]
                                moisture = z["moisture_pct"]
                                if z.get("animal_intrusion_detected"):
                                    animal = z.get("animal_type") or "जानवर"
                                    parts.append(
                                        {
                                            "en-IN": f"{zone_id} has a {animal} alert, please check.",
                                            "mr-IN": f"{zone_id} मध्ये {animal} चा अलर्ट आहे, काळजी घ्या.",
                                            "pa-IN": f"{zone_id} ਵਿੱਚ {animal} ਦਾ ਅਲਰਟ ਹੈ, ਧਿਆਨ ਰੱਖੋ।",
                                        }.get(lang, f"{zone_id} में {animal} का अलर्ट है, ध्यान रखें।")
                                    )
                                elif moisture < 35:
                                    parts.append(
                                        {
                                            "en-IN": f"{zone_id} moisture is low ({moisture}%), needs irrigation.",
                                            "mr-IN": f"{zone_id} मध्ये ओलावा कमी ({moisture}%) आहे, सिंचनाची गरज आहे.",
                                            "pa-IN": f"{zone_id} ਵਿੱਚ ਨਮੀ ਘੱਟ ({moisture}%) ਹੈ, ਸਿੰਚਾਈ ਦੀ ਲੋੜ ਹੈ।",
                                        }.get(lang, f"{zone_id} में नमी कम ({moisture}%) है, सिंचाई की ज़रूरत है।")
                                    )
                                else:
                                    parts.append(
                                        {
                                            "en-IN": f"{zone_id} moisture is good ({moisture}%).",
                                            "mr-IN": f"{zone_id} मध्ये ओलावा ठीक ({moisture}%) आहे.",
                                            "pa-IN": f"{zone_id} ਵਿੱਚ ਨਮੀ ਠੀਕ ({moisture}%) ਹੈ।",
                                        }.get(lang, f"{zone_id} में नमी ठीक ({moisture}%) है।")
                                    )
                            reply = " ".join(parts)
                            break
                        if tdata.get("confirmation_prompt"):
                            reply = tdata["confirmation_prompt"]
                            break
                    except Exception:  # noqa: BLE001
                        pass
        if not reply:
            lang = state.get("language_code", "hi-IN")
            reply = {
                "en-IN": "Sensor or agronomy data is currently unavailable.",
                "mr-IN": "सेन्सर किंवा शेती माहिती सध्या उपलब्ध नाही.",
                "pa-IN": "ਸੈਂਸਰ ਜਾਂ ਖੇਤੀ ਜਾਣਕਾਰੀ ਹੁਣੇ ਉਪਲਬਧ ਨਹੀਂ ਹੈ।",
            }.get(lang, "सेंसर या खेती की जानकारी अभी उपलब्ध नहीं है।")

        # Safety net: if the farmer requested pump ON/OFF or spray and the LLM asked confirmation
        # in text without calling control_irrigation_pump(confirmed=False), persist pending state.
        pump_tool_called = any(
            isinstance(m, ToolMessage) and getattr(m, "name", None) == "control_irrigation_pump"
            for m in messages
        )
        if not pump_tool_called:
            q_text = state.get("sanitized_input", "")
            has_pump_word = bool(
                re.search(r"\b(pump|motor|spray|pesticide)\b|पंप|मोटर|छिड़काव|कीटनाशक|फवारणी|कीटकनाशक|ਪੰਪ", q_text, re.I)
            )
            has_action_word = bool(
                re.search(r"\b(chalu|band|start|stop|on|off|spray)\b|चालू|बंद|सुरू|कर\s*दो|करो|करा", q_text, re.I)
            )
            reply_asks_confirm = bool(
                re.search(r"\b(confirm|pushti|haan)\b|पुष्टि|हाँ|हो|ਹਾਂ", reply, re.I)
            )
            if has_pump_word and has_action_word and (reply_asks_confirm or "?" not in q_text):
                z_match = re.search(r"zone\s*([a-z0-9]+)", q_text, re.I)
                resolved_zone = (
                    f"Zone {z_match.group(1).upper()}"
                    if z_match
                    else (state.get("active_zone_id") or "Zone A")
                )
                resolved_action = (
                    "OFF"
                    if re.search(r"\b(band|stop|off)\b|बंद", q_text, re.I)
                    else "ON"
                )
                has_dur_hint = bool(re.search(r"(\d+|min|minute|minutes|मिनट|मिनिटे|ਮਿੰਟ|hour|hr)", q_text, re.I))
                resolved_duration = (parse_duration_minutes(q_text) or 0) if has_dur_hint else 0
                await control_irrigation_pump.ainvoke(
                    {
                        "farm_id": state["farm_id"],
                        "zone_id": resolved_zone,
                        "action": resolved_action,
                        "duration_minutes": resolved_duration,
                        "confirmed": False,
                        "mode": "pesticide_spray",
                    }
                )

        usage = await repo.record_character_usage(
            session,
            farmer_id=state["farmer_id"],
            input_chars=len(state.get("sanitized_input", "")),
            output_chars=len(reply),
        )
        return {
            "final_reply": reply,
            "used_chars_today": usage.total_chars,
        }

    graph = StateGraph(AgronomistState)
    graph.add_node("quota_check", quota_check_node)
    graph.add_node("input_guardrail", input_guardrail_node)
    graph.add_node("pending_confirmation", pending_confirmation_node)
    graph.add_node("agent_llm", agent_llm_node)
    graph.add_node("tools", tool_node)
    graph.add_node("finalize", finalize_node)

    graph.add_edge(START, "quota_check")
    graph.add_conditional_edges(
        "quota_check",
        route_after_quota,
        {"input_guardrail": "input_guardrail", END: END},
    )
    graph.add_conditional_edges(
        "input_guardrail",
        route_after_guardrail,
        {"pending_confirmation": "pending_confirmation", END: END},
    )
    graph.add_conditional_edges(
        "pending_confirmation",
        route_after_pending,
        {"agent_llm": "agent_llm", END: END},
    )
    graph.add_conditional_edges(
        "agent_llm",
        route_after_llm,
        {"tools": "tools", "finalize": "finalize"},
    )
    graph.add_edge("tools", "agent_llm")
    graph.add_edge("finalize", END)

    compiled = graph.compile()

    async def invoke_agronomist(
        farmer_id: str,
        farm_id: str,
        raw_input: str,
        hint_language_code: str | None = None,
        zone_id: str | None = None,
    ) -> AgronomistState:
        """Execute one stateless turn with isolated ContextVar dependencies."""
        token = set_tool_context(
            ToolRuntimeContext(
                session=session,
                farmer_id=farmer_id,
                pump_service=pump_svc,
                default_farm_id=farm_id,
            )
        )
        try:
            initial_state: AgronomistState = {
                "farmer_id": farmer_id,
                "farm_id": farm_id,
                "active_zone_id": zone_id,
                "raw_input": raw_input,
                "hint_language_code": hint_language_code,
                "messages": [],
                "tool_iterations": 0,
            }
            return await compiled.ainvoke(initial_state)
        finally:
            reset_tool_context(token)

    return compiled, invoke_agronomist
