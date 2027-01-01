"""LLM Client implementations using LangChain and offline Mock clients."""

import json
import logging
import re
import threading
from typing import Type, TypeVar, Optional, Any, Set
from langchain_core.messages import SystemMessage, HumanMessage
from langchain_core.output_parsers import PydanticOutputParser
from langchain_anthropic import ChatAnthropic
from langchain_openai import ChatOpenAI
from src.core.interfaces import ILLMClient
from src.config import config, resolve_anthropic_model
from src.llm.caching_client import CachingLLMClient, LLMCacheMiss, compute_cache_key

logger = logging.getLogger(__name__)
T = TypeVar("T")

_VALID_PROVIDERS: Set[str] = {"anthropic", "openai"}


# Pre-seeded cache of schemas that exceed Anthropic native CFG grammar compilation limits
_KNOWN_COMPLEX_SCHEMAS: set[str] = {
    "CharterExtraction",
    "DeliverablesExtraction",
    "MilestonesExtraction",
    "RAIDExtraction",
    "QuestionsExtraction",
    "SOWInterpretationExtraction",
    "ScopeDecompositionExtraction",
    "AcceptanceProcessExtraction",
    "StakeholdersExtraction",
    "CommunicationsExtraction",
    "CommercialGuardrailsExtraction",
    "TalentOnboardingExtraction",
    "DecisionsExtraction",
    "ContractConflictsExtraction",
}
_COMPLEX_SCHEMAS: set[str] = set(_KNOWN_COMPLEX_SCHEMAS)


def is_complex_schema(schema: Type[Any]) -> bool:
    """Determine if a Pydantic schema exceeds Anthropic native constrained grammar limits."""
    schema_name = getattr(schema, "__name__", str(schema))
    if schema_name in _COMPLEX_SCHEMAS:
        return True
    if hasattr(schema, "model_json_schema"):
        try:
            js = schema.model_json_schema()
            defs = js.get("$defs", {})
            properties = js.get("properties", {})
            if len(defs) >= 1 or len(properties) >= 6:
                _COMPLEX_SCHEMAS.add(schema_name)
                return True
        except Exception:
            pass
    return False


def extract_text_content(content: Any) -> str:
    """Extract plain text string from str, list of content blocks, or AIMessage objects.

    Filters out thinking blocks, signatures, tool calls, and other non-text artifacts.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                block_type = block.get("type")
                if block_type == "text":
                    parts.append(str(block.get("text", "")))
                elif block_type is None and "text" in block:
                    parts.append(str(block["text"]))
                # Note: thinking, signature, tool_use, redacted_thinking blocks are explicitly skipped
            elif hasattr(block, "type"):
                if getattr(block, "type") == "text":
                    parts.append(str(getattr(block, "text", "")))
            elif hasattr(block, "text"):
                parts.append(str(getattr(block, "text", "")))
        return "".join(parts)
    if hasattr(content, "content"):
        return extract_text_content(content.content)
    return str(content) if content is not None else ""


def parse_json_response_to_schema(text: Any, schema: Type[T], parser: Optional[PydanticOutputParser] = None) -> T:
    """Parse JSON or markdown-fenced JSON text into a validated Pydantic model instance."""
    raw_str = extract_text_content(text).strip()
    cleaned = raw_str
    # Strip markdown code blocks if present (```json ... ``` or ``` ... ```)
    match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, re.IGNORECASE)
    if match:
        cleaned = match.group(1).strip()
    else:
        # If text contains preamble/postamble, extract from outermost JSON object braces
        first_brace = cleaned.find("{")
        last_brace = cleaned.rfind("}")
        if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
            cleaned = cleaned[first_brace:last_brace + 1]

    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return schema.model_validate(data)
        if isinstance(data, list) and hasattr(schema, "model_validate"):
            return schema.model_validate(data)
    except Exception as json_exc:
        logger.debug("Direct json.loads failed (%s), trying PydanticOutputParser: %s", json_exc, raw_str[:200])

    if parser is None:
        parser = PydanticOutputParser(pydantic_object=schema)
    try:
        return parser.parse(cleaned)
    except Exception:
        return parser.parse(raw_str)


def is_unsupported_temperature_error(exc: Exception) -> bool:
    """Check if an exception is an OpenAI error indicating unsupported temperature parameter."""
    msg = str(exc).lower()
    return "temperature" in msg and (
        "only the default" in msg
        or "does not support" in msg
        or "unsupported value" in msg
        or "invalid temperature" in msg
    )


# Globally tracked set of OpenAI models that reject custom temperature parameters
_UNSUPPORTED_TEMPERATURE_MODELS: Set[str] = set()
_openai_model_lock = threading.Lock()


def get_clamped_max_tokens(provider: str, model_name: Optional[str], requested_tokens: int) -> int:
    """Clamp requested max_tokens to provider and model specific ceilings (LLM-01).

    Anthropic models retain provider/model-specific ceilings:
      - Claude Sonnet 5.5 / Sonnet 5 / Opus 5 / Opus 5.5 / Sonnet 4.6: 128000 tokens (128K)
      - Claude Haiku 4.5 / Sonnet 4.5 / Opus 4.5: 64000 tokens (64K)
      - Legacy Claude 3.5 (Sonnet/Haiku): 8192 tokens
      - Legacy Claude 3 (Haiku/Opus): 4096 tokens
    OpenAI models:
      - o1 / o3 series: 65536 tokens
      - gpt-4-turbo / legacy gpt-4: 4096 tokens
      - gpt-4o / gpt-4o-mini / default: 16384 tokens
    """
    provider_norm = (provider or "").lower().strip()
    model_norm = (model_name or "").lower().strip()

    if provider_norm in ("openai", "open-ai", "gpt"):
        if model_norm.startswith(("o1", "o3")):
            ceiling = 65536
        elif model_norm.startswith(("gpt-4-turbo", "gpt-4-0125", "gpt-4-1106", "gpt-4-0613", "gpt-3.5")):
            ceiling = 4096
        else:
            # gpt-4o, gpt-4o-mini, and default OpenAI chat models
            ceiling = 16384
        return min(requested_tokens, ceiling)

    if provider_norm in ("anthropic", "claude"):
        if any(k in model_norm for k in ("haiku-4-5", "sonnet-4-5", "opus-4-5")):
            ceiling = 64000
        elif any(k in model_norm for k in ("3-5-sonnet", "3-5-haiku")):
            ceiling = 8192
        elif any(k in model_norm for k in ("3-haiku", "3-opus")):
            ceiling = 4096
        else:
            # claude-sonnet-5-5, claude-sonnet-5, claude-opus-5-5, claude-opus-5, claude-sonnet-4-6, and default
            ceiling = 128000
        return min(requested_tokens, ceiling)

    return requested_tokens


class LangChainLLMClient(ILLMClient):
    """LangChain wrapper client supporting Anthropic Claude and OpenAI with symmetric fallback and structured outputs."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_name: Optional[str] = None,
        temperature: Optional[float] = None,
        chat_model: Optional[Any] = None,
        openai_api_key: Optional[str] = None,
        openai_model_name: Optional[str] = None,
        openai_chat_model: Optional[Any] = None,
        max_tokens: Optional[int] = None,
        primary_provider: Optional[str] = None,
    ):
        self.api_key = api_key if api_key is not None else config.anthropic_api_key
        raw_model = model_name or config.anthropic_model
        self.model_name = resolve_anthropic_model(raw_model)
        self.temperature = temperature if temperature is not None else config.temperature
        self.openai_api_key = openai_api_key if openai_api_key is not None else config.openai_api_key
        self.openai_model_name = openai_model_name or config.openai_model
        self.max_tokens = max_tokens if max_tokens is not None else getattr(config, "max_tokens", 16384)
        self.anthropic_max_tokens = get_clamped_max_tokens("anthropic", self.model_name, self.max_tokens)
        self.openai_max_tokens = get_clamped_max_tokens("openai", self.openai_model_name, self.max_tokens)
        self.fallback_domains: list[str] = []

        configured_default = (getattr(config, "default_provider", "") or "").lower().strip()
        if configured_default not in _VALID_PROVIDERS:
            raise ValueError(
                f"Invalid configured default LLM provider {configured_default!r} "
                f"(from config.default_provider / LLM_PROVIDER). "
                f"Expected one of {sorted(_VALID_PROVIDERS)}."
            )
        self.configured_default_provider: str = configured_default
        self.last_provider_used: Optional[str] = None
        self.last_provider_matches_default: Optional[bool] = None
        self.last_provider_info: Optional[dict[str, Any]] = None

        if primary_provider is not None:
            resolved_provider = primary_provider.lower().strip()
            if resolved_provider not in _VALID_PROVIDERS:
                raise ValueError(
                    f"Invalid primary_provider {resolved_provider!r}. "
                    f"Expected one of {sorted(_VALID_PROVIDERS)}."
                )
            self.primary_provider = resolved_provider
            self.provider_selection_reason = (
                "explicit_override" if resolved_provider != configured_default else "explicit_default"
            )
        elif chat_model is not None and openai_chat_model is None:
            self.primary_provider = "anthropic"
            self.provider_selection_reason = (
                "default" if "anthropic" == configured_default else "only_configured_model"
            )
        elif openai_chat_model is not None and chat_model is None:
            self.primary_provider = "openai"
            self.provider_selection_reason = (
                "default" if "openai" == configured_default else "only_configured_model"
            )
        elif self.api_key and not self.openai_api_key:
            self.primary_provider = "anthropic"
            self.provider_selection_reason = (
                "default" if "anthropic" == configured_default else "only_available_key"
            )
        elif self.openai_api_key and not self.api_key:
            self.primary_provider = "openai"
            self.provider_selection_reason = (
                "default" if "openai" == configured_default else "only_available_key"
            )
        else:
            self.primary_provider = configured_default
            self.provider_selection_reason = "default"

        if self.primary_provider != self.configured_default_provider:
            logger.warning(
                "LangChainLLMClient initialized with NON-DEFAULT primary_provider=%r "
                "(configured default=%r, reason=%r).",
                self.primary_provider,
                self.configured_default_provider,
                self.provider_selection_reason,
            )
        else:
            logger.info(
                "LangChainLLMClient initialized with primary_provider=%r "
                "(matches configured default=%r, reason=%r).",
                self.primary_provider,
                self.configured_default_provider,
                self.provider_selection_reason,
            )

        # Primary / Fallback Anthropic model
        if chat_model is not None:
            self._chat_model = chat_model
        elif self.api_key:
            # Modern Anthropic Claude models (e.g. claude-sonnet-5-5, Opus 5.5, reasoning models)
            # deprecate the temperature parameter and return 400 Bad Request if passed.
            # Setting temperature=None ensures ChatAnthropic omits temperature from API payloads.
            self._chat_model = ChatAnthropic(
                model=self.model_name,
                temperature=None,
                api_key=self.api_key,
                max_tokens=self.anthropic_max_tokens,
            )
        else:
            self._chat_model = None

        # Check if the OpenAI model is already known to reject custom temperature
        if self.openai_model_name and self.openai_model_name in _UNSUPPORTED_TEMPERATURE_MODELS:
            effective_openai_temp = None
        else:
            effective_openai_temp = self.temperature

        # Primary / Fallback OpenAI model
        self._custom_openai_chat_model = openai_chat_model is not None
        if openai_chat_model is not None:
            self._openai_chat_model = openai_chat_model
            if self.openai_model_name in _UNSUPPORTED_TEMPERATURE_MODELS:
                try:
                    self._openai_chat_model.temperature = None
                except Exception:
                    pass
        elif self.openai_api_key:
            self._openai_chat_model = ChatOpenAI(
                model=self.openai_model_name,
                temperature=effective_openai_temp,
                api_key=self.openai_api_key,
                max_tokens=self.openai_max_tokens,
            )
        else:
            self._openai_chat_model = None

    def _handle_openai_temperature_error(self, exc: Exception) -> bool:
        """If exc is an unsupported temperature error, record model and reconfigure OpenAI client with temperature=None."""
        if not is_unsupported_temperature_error(exc):
            return False
        if self._openai_chat_model is None:
            return False
        with _openai_model_lock:
            if self.openai_model_name:
                _UNSUPPORTED_TEMPERATURE_MODELS.add(self.openai_model_name)
            current_temp = getattr(self._openai_chat_model, "temperature", None)
            if current_temp is not None or self.temperature is not None:
                logger.warning(
                    "OpenAI model '%s' does not support custom temperature (received error: %s). "
                    "Reconfiguring OpenAI client without temperature parameter and retrying...",
                    self.openai_model_name,
                    exc,
                )
                self.temperature = None
                if self._custom_openai_chat_model:
                    try:
                        self._openai_chat_model.temperature = None
                    except Exception:
                        pass
                elif self.openai_api_key:
                    self._openai_chat_model = ChatOpenAI(
                        model=self.openai_model_name,
                        temperature=None,
                        api_key=self.openai_api_key,
                        max_tokens=self.openai_max_tokens,
                    )
                else:
                    try:
                        self._openai_chat_model.temperature = None
                    except Exception:
                        pass
        return True

    def _record_provider_used(
        self,
        provider: str,
        *,
        used_fallback: bool = False,
        schema_name: Optional[str] = None,
    ) -> None:
        """Record and log which provider actually handled the most recent LLM call."""
        normalized = (provider or "").lower().strip()
        matches_default = normalized == self.configured_default_provider
        selection = "fallback" if used_fallback else self.provider_selection_reason
        model = self.openai_model_name if normalized == "openai" else self.model_name
        self.last_provider_used = normalized
        self.last_provider_matches_default = matches_default
        self.last_provider_info = {
            "provider": normalized,
            "model": model,
            "configured_default": self.configured_default_provider,
            "matches_default": matches_default,
            "selection": selection,
        }
        target = f" schema={schema_name!r}" if schema_name else ""
        if matches_default and not used_fallback:
            logger.info(
                "LLM call handled by provider=%r model=%r (matches configured default=%r, selection=%r)%s",
                normalized,
                model,
                self.configured_default_provider,
                selection,
                target,
            )
        else:
            logger.warning(
                "LLM call handled by provider=%r model=%r (NON-DEFAULT; configured default=%r, selection=%r)%s",
                normalized,
                model,
                self.configured_default_provider,
                selection,
                target,
            )

    def _invoke_openai_structured(self, schema: Type[T], messages: list) -> T:
        if self._openai_chat_model is None:
            raise ValueError("OpenAI chat model is not configured.")
        try:
            structured_openai = self._openai_chat_model.with_structured_output(schema)
            result = structured_openai.invoke(messages)
        except Exception as exc:
            if is_unsupported_temperature_error(exc) and self._handle_openai_temperature_error(exc):
                structured_openai = self._openai_chat_model.with_structured_output(schema)
                result = structured_openai.invoke(messages)
            else:
                raise exc
        if isinstance(result, schema):
            return result
        if isinstance(result, dict):
            return schema.model_validate(result)
        return schema.model_validate(result)

    def _invoke_openai_text(self, messages: list) -> Any:
        if self._openai_chat_model is None:
            raise ValueError("OpenAI chat model is not configured.")
        try:
            response = self._openai_chat_model.invoke(messages)
        except Exception as exc:
            if is_unsupported_temperature_error(exc) and self._handle_openai_temperature_error(exc):
                response = self._openai_chat_model.invoke(messages)
            else:
                raise exc
        return response

    def generate_structured(
        self,
        prompt: str,
        schema: Type[T],
        system_prompt: Optional[str] = None
    ) -> T:
        messages = []
        if system_prompt:
            messages.append(SystemMessage(content=system_prompt))
        messages.append(HumanMessage(content=prompt))

        schema_name = getattr(schema, "__name__", str(schema))

        if self.primary_provider == "openai":
            # 1. Attempt primary OpenAI model if configured
            if self._openai_chat_model is not None:
                openai_native_failed = False
                openai_exc_ref: Optional[Exception] = None
                # Step 1a: Attempt OpenAI native structured outputs
                try:
                    res = self._invoke_openai_structured(schema, messages)
                    self._record_provider_used("openai", schema_name=schema_name)
                    return res
                except Exception as openai_exc:
                    openai_native_failed = True
                    openai_exc_ref = openai_exc
                    logger.warning(
                        "OpenAI native structured output failed (%s): %s. Attempting fallback...",
                        type(openai_exc).__name__,
                        openai_exc,
                    )

                # Step 1b: Attempt OpenAI prompt-based JSON extraction only if OpenAI hasn't experienced a provider-level failure or if Anthropic fallback is unavailable
                if not openai_native_failed or self._chat_model is None:
                    try:
                        parser = PydanticOutputParser(pydantic_object=schema)
                        format_instructions = parser.get_format_instructions()
                        fallback_prompt = (
                            f"{prompt}\n\n"
                            f"IMPORTANT: Output your response as a valid JSON object strictly conforming to the following JSON schema. "
                            f"Do not include preamble, conversational remarks, or markdown text outside the JSON object.\n\n"
                            f"{format_instructions}"
                        )
                        response_text = self.generate_text(fallback_prompt, system_prompt=system_prompt)
                        if schema_name not in self.fallback_domains and "TextGeneration" in self.fallback_domains:
                            self.fallback_domains.append(schema_name)
                        return parse_json_response_to_schema(response_text, schema, parser)
                    except Exception as openai_text_exc:
                        openai_exc_ref = openai_text_exc
                        logger.warning(
                            "OpenAI schema-instructed JSON extraction failed (%s): %s",
                            type(openai_text_exc).__name__,
                            openai_text_exc,
                            exc_info=True,
                        )

                # Step 1c: If Anthropic fallback is available, fail over to Anthropic
                if self._chat_model is not None:
                    if schema_name not in self.fallback_domains:
                        self.fallback_domains.append(schema_name)
                    logger.info(
                        "Falling back to Anthropic model '%s' for schema '%s' after OpenAI failure...",
                        self.model_name,
                        schema_name,
                    )
                    skip_native = is_complex_schema(schema)
                    if not skip_native:
                        try:
                            structured_anthropic = self._chat_model.with_structured_output(schema, method="json_schema")
                            result = structured_anthropic.invoke(messages)
                            self._record_provider_used("anthropic", used_fallback=True, schema_name=schema_name)
                            if isinstance(result, schema):
                                return result
                            if isinstance(result, dict):
                                return schema.model_validate(result)
                            return schema.model_validate(result)
                        except Exception as anthropic_exc:
                            err_msg = str(anthropic_exc).lower()
                            if "schema is too complex" in err_msg or "invalid_request_error" in err_msg:
                                _COMPLEX_SCHEMAS.add(schema_name)
                            logger.warning(
                                "Anthropic structured invoke failed (%s): %s. Falling back to PydanticOutputParser via Anthropic.",
                                type(anthropic_exc).__name__,
                                anthropic_exc,
                                exc_info=True,
                            )
                    parser = PydanticOutputParser(pydantic_object=schema)
                    format_instructions = parser.get_format_instructions()
                    fallback_prompt = f"{prompt}\n\n{format_instructions}"
                    response = self.generate_text(fallback_prompt, system_prompt=system_prompt, force_anthropic=True)
                    return parse_json_response_to_schema(response, schema, parser)
                else:
                    if openai_exc_ref is not None:
                        raise openai_exc_ref
                    raise RuntimeError("OpenAI structured extraction failed with no fallback configured.")

            # 2. If OpenAI is not configured, attempt Anthropic directly
            elif self._chat_model is not None:
                skip_native = is_complex_schema(schema)
                if not skip_native:
                    try:
                        structured_llm = self._chat_model.with_structured_output(schema, method="json_schema")
                        result = structured_llm.invoke(messages)
                        self._record_provider_used("anthropic", schema_name=schema_name)
                        if isinstance(result, schema):
                            return result
                        if isinstance(result, dict):
                            return schema.model_validate(result)
                        return schema.model_validate(result)
                    except Exception as anthropic_exc:
                        err_msg = str(anthropic_exc).lower()
                        if "schema is too complex" in err_msg or "invalid_request_error" in err_msg:
                            _COMPLEX_SCHEMAS.add(schema_name)
                        logger.warning(
                            "Anthropic native structured output failed (%s): %s. Attempting Anthropic schema-instructed JSON extraction...",
                            type(anthropic_exc).__name__,
                            anthropic_exc,
                        )
                parser = PydanticOutputParser(pydantic_object=schema)
                format_instructions = parser.get_format_instructions()
                fallback_prompt = f"{prompt}\n\n{format_instructions}"
                response_text = self.generate_text(fallback_prompt, system_prompt=system_prompt, force_anthropic=True)
                return parse_json_response_to_schema(response_text, schema, parser)
            else:
                raise ValueError(
                    "LLM client is not initialized with an API key. "
                    "Please set ANTHROPIC_API_KEY or OPENAI_API_KEY environment variable or pass a mock chat model."
                )

        else:
            # 1. Attempt primary Anthropic model if configured
            if self._chat_model is not None:
                # Check if schema is known or detected to exceed Anthropic native grammar compilation limits
                skip_native = is_complex_schema(schema)
                anthropic_native_failed = False
                is_schema_complexity = False
                anthropic_exc_ref: Optional[Exception] = None
                if skip_native:
                    logger.info(
                        "Schema '%s' is identified as complex. Directly executing Anthropic schema-instructed JSON extraction...",
                        schema_name,
                    )
                else:
                    # Step 1a: Attempt Anthropic native structured outputs
                    try:
                        structured_llm = self._chat_model.with_structured_output(schema, method="json_schema")
                        result = structured_llm.invoke(messages)
                        self._record_provider_used("anthropic", schema_name=schema_name)
                        if isinstance(result, schema):
                            return result
                        if isinstance(result, dict):
                            return schema.model_validate(result)
                        return schema.model_validate(result)
                    except Exception as anthropic_exc:
                        anthropic_native_failed = True
                        anthropic_exc_ref = anthropic_exc
                        err_msg = str(anthropic_exc).lower()
                        is_schema_complexity = "schema is too complex" in err_msg
                        if is_schema_complexity:
                            _COMPLEX_SCHEMAS.add(schema_name)
                        logger.warning(
                            "Anthropic native structured output failed (%s): %s. Attempting fallback...",
                            type(anthropic_exc).__name__,
                            anthropic_exc,
                        )

                # Step 1b: Attempt Anthropic prompt-based JSON extraction only if:
                # - Native structured was skipped (e.g. complex schema), OR
                # - Native structured failed specifically due to schema complexity, OR
                # - OpenAI fallback is not configured.
                # If native structured failed due to a provider-level error (e.g. usage limit, rate limit, 500 error)
                # and OpenAI is available, do not retry Anthropic; fail over to OpenAI immediately.
                if skip_native or is_schema_complexity or self._openai_chat_model is None:
                    try:
                        parser = PydanticOutputParser(pydantic_object=schema)
                        format_instructions = parser.get_format_instructions()
                        fallback_prompt = (
                            f"{prompt}\n\n"
                            f"IMPORTANT: Output your response as a valid JSON object strictly conforming to the following JSON schema. "
                            f"Do not include preamble, conversational remarks, or markdown text outside the JSON object.\n\n"
                            f"{format_instructions}"
                        )
                        response_text = self.generate_text(fallback_prompt, system_prompt=system_prompt)
                        if schema_name not in self.fallback_domains and "TextGeneration" in self.fallback_domains:
                            self.fallback_domains.append(schema_name)
                        return parse_json_response_to_schema(response_text, schema, parser)
                    except Exception as anthropic_text_exc:
                        anthropic_exc_ref = anthropic_text_exc
                        logger.warning(
                            "Anthropic schema-instructed JSON extraction failed (%s): %s",
                            type(anthropic_text_exc).__name__,
                            anthropic_text_exc,
                            exc_info=True,
                        )

                # Step 1c: If OpenAI fallback is available, fail over to OpenAI
                if self._openai_chat_model is not None:
                    if schema_name not in self.fallback_domains:
                        self.fallback_domains.append(schema_name)
                    logger.info(
                        "Falling back to OpenAI model '%s' for schema '%s' after Anthropic failure...",
                        self.openai_model_name,
                        schema_name,
                    )
                    try:
                        res = self._invoke_openai_structured(schema, messages)
                        self._record_provider_used("openai", used_fallback=True, schema_name=schema_name)
                        return res
                    except Exception as openai_exc:
                        logger.warning(
                            "OpenAI structured invoke failed (%s): %s. Falling back to PydanticOutputParser via OpenAI.",
                            type(openai_exc).__name__,
                            openai_exc,
                            exc_info=True,
                        )
                        parser = PydanticOutputParser(pydantic_object=schema)
                        format_instructions = parser.get_format_instructions()
                        fallback_prompt = f"{prompt}\n\n{format_instructions}"
                        response = self.generate_text(fallback_prompt, system_prompt=system_prompt, force_openai=True)
                        return parse_json_response_to_schema(response, schema, parser)
                else:
                    if anthropic_exc_ref is not None:
                        raise anthropic_exc_ref
                    raise RuntimeError("Anthropic structured extraction failed with no fallback configured.")

            # 2. If Anthropic is not configured, attempt OpenAI directly
            elif self._openai_chat_model is not None:
                try:
                    res = self._invoke_openai_structured(schema, messages)
                    self._record_provider_used("openai", schema_name=schema_name)
                    return res
                except Exception as openai_exc:
                    logger.warning(
                        "OpenAI structured invoke failed (%s): %s. Falling back to PydanticOutputParser via OpenAI.",
                        type(openai_exc).__name__,
                        openai_exc,
                        exc_info=True,
                    )
                    parser = PydanticOutputParser(pydantic_object=schema)
                    format_instructions = parser.get_format_instructions()
                    fallback_prompt = f"{prompt}\n\n{format_instructions}"
                    response = self.generate_text(fallback_prompt, system_prompt=system_prompt, force_openai=True)
                    return parse_json_response_to_schema(response, schema, parser)

            else:
                raise ValueError(
                    "LLM client is not initialized with an API key. "
                    "Please set ANTHROPIC_API_KEY or OPENAI_API_KEY environment variable or pass a mock chat model."
                )

    def generate_text(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        force_openai: bool = False,
        force_anthropic: bool = False,
    ) -> str:
        messages = []
        if system_prompt:
            messages.append(SystemMessage(content=system_prompt))
        messages.append(HumanMessage(content=prompt))

        def _check_anthropic_truncation(response: Any) -> None:
            stop_reason = None
            if hasattr(response, "response_metadata") and isinstance(response.response_metadata, dict):
                stop_reason = response.response_metadata.get("stop_reason")
            elif hasattr(response, "additional_kwargs") and isinstance(response.additional_kwargs, dict):
                stop_reason = response.additional_kwargs.get("stop_reason")
            if stop_reason == "max_tokens":
                logger.error(
                    "Anthropic response was truncated due to reaching max_tokens (%d). Output is incomplete.",
                    self.anthropic_max_tokens,
                )
                raise RuntimeError(
                    f"Anthropic response was truncated due to reaching max_tokens ({self.anthropic_max_tokens}). "
                    "Payload is incomplete and cannot be parsed safely."
                )

        def _check_openai_truncation(response: Any) -> None:
            finish_reason = None
            if hasattr(response, "response_metadata") and isinstance(response.response_metadata, dict):
                finish_reason = response.response_metadata.get("finish_reason")
            elif hasattr(response, "additional_kwargs") and isinstance(response.additional_kwargs, dict):
                finish_reason = response.additional_kwargs.get("finish_reason")
            if finish_reason == "length":
                logger.error(
                    "OpenAI response was truncated due to reaching max_tokens (%d). Output is incomplete.",
                    self.openai_max_tokens,
                )
                raise RuntimeError(
                    f"OpenAI response was truncated due to reaching max_tokens ({self.openai_max_tokens}). "
                    "Payload is incomplete and cannot be parsed safely."
                )

        # Explicit forced targets
        if force_anthropic:
            if self._chat_model is not None:
                response = self._chat_model.invoke(messages)
                _check_anthropic_truncation(response)
                self._record_provider_used("anthropic", used_fallback=(self.primary_provider != "anthropic"))
                return extract_text_content(response.content if hasattr(response, "content") else response)
            raise ValueError("Anthropic chat model is not configured.")

        if force_openai:
            if self._openai_chat_model is not None:
                response = self._invoke_openai_text(messages)
                _check_openai_truncation(response)
                self._record_provider_used("openai", used_fallback=(self.primary_provider != "openai"))
                return extract_text_content(response.content if hasattr(response, "content") else response)
            raise ValueError("OpenAI chat model is not configured.")

        if self.primary_provider == "openai":
            if self._openai_chat_model is not None:
                try:
                    response = self._invoke_openai_text(messages)
                    _check_openai_truncation(response)
                    self._record_provider_used("openai")
                    return extract_text_content(response.content if hasattr(response, "content") else response)
                except Exception as openai_exc:
                    logger.warning(
                        "OpenAI text generation failed (%s): %s",
                        type(openai_exc).__name__,
                        openai_exc,
                    )
                    if self._chat_model is not None:
                        if "TextGeneration" not in self.fallback_domains:
                            self.fallback_domains.append("TextGeneration")
                        logger.info(
                            "Falling back to Anthropic text generation ('%s')...",
                            self.model_name,
                        )
                        response = self._chat_model.invoke(messages)
                        _check_anthropic_truncation(response)
                        self._record_provider_used("anthropic", used_fallback=True)
                        return extract_text_content(response.content if hasattr(response, "content") else response)
                    raise openai_exc
            elif self._chat_model is not None:
                response = self._chat_model.invoke(messages)
                _check_anthropic_truncation(response)
                self._record_provider_used("anthropic")
                return extract_text_content(response.content if hasattr(response, "content") else response)
            else:
                raise ValueError(
                    "LLM client has no API key configured. "
                    "Please set ANTHROPIC_API_KEY or OPENAI_API_KEY."
                )

        else:
            # Primary is Anthropic
            if self._chat_model is not None:
                try:
                    response = self._chat_model.invoke(messages)
                    _check_anthropic_truncation(response)
                    self._record_provider_used("anthropic")
                    return extract_text_content(response.content if hasattr(response, "content") else response)
                except Exception as anthropic_exc:
                    logger.warning(
                        "Anthropic text generation failed (%s): %s",
                        type(anthropic_exc).__name__,
                        anthropic_exc,
                    )
                    if self._openai_chat_model is not None:
                        if "TextGeneration" not in self.fallback_domains:
                            self.fallback_domains.append("TextGeneration")
                        logger.info(
                            "Falling back to OpenAI text generation ('%s')...",
                            self.openai_model_name,
                        )
                        response = self._invoke_openai_text(messages)
                        _check_openai_truncation(response)
                        self._record_provider_used("openai", used_fallback=True)
                        return extract_text_content(response.content if hasattr(response, "content") else response)
                    raise anthropic_exc
            elif self._openai_chat_model is not None:
                response = self._invoke_openai_text(messages)
                _check_openai_truncation(response)
                self._record_provider_used("openai")
                return extract_text_content(response.content if hasattr(response, "content") else response)
            else:
                raise ValueError(
                    "LLM client has no API key configured. "
                    "Please set ANTHROPIC_API_KEY or OPENAI_API_KEY."
                )


class MockLLMClient(ILLMClient):
    """Deterministic Mock LLM client for offline unit and integration tests."""

    def __init__(
        self,
        responses_by_schema: Optional[dict] = None,
        text_responses: Optional[dict] = None,
        primary_provider: str = "mock",
    ):
        self.responses_by_schema = responses_by_schema or {}
        self.text_responses = text_responses or {}
        self.call_history = []
        self.primary_provider = primary_provider
        self.configured_default_provider = primary_provider
        self.provider_selection_reason = "mock"
        self.last_provider_used: Optional[str] = None
        self.last_provider_matches_default: Optional[bool] = None
        self.last_provider_info: Optional[dict[str, Any]] = None
        self.fallback_domains: list[str] = []

    def set_response(self, schema: Type[Any], response_obj: Any):
        self.responses_by_schema[schema] = response_obj

    def set_text_response(self, key_or_substring: str, response_text: str):
        self.text_responses[key_or_substring] = response_text

    def generate_structured(
        self,
        prompt: str,
        schema: Type[T],
        system_prompt: Optional[str] = None
    ) -> T:
        self.call_history.append({
            "type": "structured",
            "prompt": prompt,
            "schema": schema,
            "system_prompt": system_prompt
        })
        if schema in self.responses_by_schema:
            res = self.responses_by_schema[schema]
            if callable(res):
                res = res(prompt)
            if isinstance(res, schema):
                return res
            if isinstance(res, dict):
                return schema.model_validate(res)
            return res
        # If not explicitly mapped, try instantiating default empty schema
        try:
            return schema()
        except Exception:
            raise KeyError(f"No mock response configured for schema {schema.__name__}")

    def generate_text(
        self,
        prompt: str,
        system_prompt: Optional[str] = None
    ) -> str:
        self.call_history.append({
            "type": "text",
            "prompt": prompt,
            "system_prompt": system_prompt
        })
        for k, v in self.text_responses.items():
            if k in prompt:
                return v
        return self.text_responses.get("default", "Mock response for prompt.")


def log_and_check_provider(
    client: Any,
    *,
    expected_provider: Optional[str] = None,
    strict: bool = False,
    label: str = "run",
) -> str:
    """Log the active/used LLM provider loudly and optionally raise on default mismatch.

    Designed for verification scripts and live-UAT harnesses that instantiate
    ``LangChainLLMClient`` directly (or wrap it in ``CachingLLMClient``) so a
    provider mismatch against ``config.default_provider`` cannot pass silently.
    """
    target = getattr(client, "inner_client", None) or client
    actual = (
        getattr(target, "last_provider_used", None)
        or getattr(target, "primary_provider", None)
        or "unknown"
    )
    actual_norm = str(actual).lower().strip()
    expected = (
        expected_provider
        if expected_provider is not None
        else getattr(config, "default_provider", "")
    )
    expected_norm = str(expected or "").lower().strip()
    reason = getattr(target, "provider_selection_reason", "unknown")
    fallbacks = list(getattr(target, "fallback_domains", None) or [])
    model = (
        getattr(target, "openai_model_name", None)
        if actual_norm == "openai"
        else getattr(target, "model_name", None)
    )
    matches = actual_norm == expected_norm

    msg = (
        f"[PROVIDER CHECK:{label}] actual={actual_norm!r} model={model!r} "
        f"expected_default={expected_norm!r} matches={matches} "
        f"reason={reason!r} fallback_domains={fallbacks}"
    )
    if matches:
        logger.info(msg)
    else:
        logger.warning("PROVIDER MISMATCH %s", msg)
        if strict:
            raise RuntimeError(f"PROVIDER MISMATCH {msg}")
    return actual_norm
