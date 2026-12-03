"""Memory strategy configuration: normalisation to the GetMemory shape, namespaces and extraction prompts."""

from __future__ import annotations

import re
from typing import Any

from .errors import ValidationException
from .serde import random_suffix, to_epoch, now

SEMANTIC, SUMMARIZATION, USER_PREFERENCE, EPISODIC, CUSTOM = "SEMANTIC", "SUMMARIZATION", "USER_PREFERENCE", "EPISODIC", "CUSTOM"

# CreateMemory input union member -> strategy type
_INPUT_TYPES = {
    "semanticMemoryStrategy": SEMANTIC,
    "summaryMemoryStrategy": SUMMARIZATION,
    "userPreferenceMemoryStrategy": USER_PREFERENCE,
    "episodicMemoryStrategy": EPISODIC,
    "customMemoryStrategy": CUSTOM,
}

# customMemoryStrategy.configuration member -> (override type, effective strategy type, extraction key, consolidation key)
_OVERRIDES = {
    "semanticOverride": ("SEMANTIC_OVERRIDE", SEMANTIC, "semanticExtractionOverride", "semanticConsolidationOverride"),
    "summaryOverride": ("SUMMARY_OVERRIDE", SUMMARIZATION, None, "summaryConsolidationOverride"),
    "userPreferenceOverride": ("USER_PREFERENCE_OVERRIDE", USER_PREFERENCE, "userPreferenceExtractionOverride", "userPreferenceConsolidationOverride"),
    "episodicOverride": ("EPISODIC_OVERRIDE", EPISODIC, "episodicExtractionOverride", "episodicConsolidationOverride"),
}
_OVERRIDE_TO_TYPE = {v[0]: v[1] for v in _OVERRIDES.values()}

_ACTOR_NS = "/strategies/{memoryStrategyId}/actors/{actorId}/"
_SESSION_NS = "/strategies/{memoryStrategyId}/actors/{actorId}/sessions/{sessionId}/"
DEFAULT_NAMESPACES = {SEMANTIC: _ACTOR_NS, USER_PREFERENCE: _ACTOR_NS, SUMMARIZATION: _SESSION_NS, EPISODIC: _SESSION_NS}
_STRATEGY_NAME = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,47}$")


def normalize(member: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Turn one CreateMemory/UpdateMemory strategy input into the stored (GetMemory output) form."""
    stype = _INPUT_TYPES.get(member)
    if stype is None:
        raise ValidationException(f"Unsupported memory strategy type: {member}")
    name = spec.get("name") or ""
    if not _STRATEGY_NAME.match(name):
        raise ValidationException(f"Invalid strategy name: {name!r}")

    strategy: dict[str, Any] = {
        "strategyId": f"{name}-{random_suffix()}",
        "name": name,
        "type": stype,
        "status": "ACTIVE",
        "createdAt": to_epoch(now()),
        "updatedAt": to_epoch(now()),
    }
    if spec.get("description"):
        strategy["description"] = spec["description"]
    if stype == CUSTOM:
        strategy["configuration"] = _custom_configuration(spec.get("configuration") or {})
    elif stype == EPISODIC and spec.get("reflectionConfiguration"):
        strategy["configuration"] = {"type": "EPISODIC_OVERRIDE", "reflection": {"episodicReflectionConfiguration": spec["reflectionConfiguration"]}}
    _apply_common(strategy, spec)
    return strategy


def modify(strategy: dict[str, Any], spec: dict[str, Any]) -> None:
    """Apply an UpdateMemory modifyMemoryStrategies entry in place."""
    if "description" in spec:
        strategy["description"] = spec["description"]
    if spec.get("configuration"):
        strategy["configuration"] = _modified_configuration(strategy, spec["configuration"])
    _apply_common(strategy, spec, defaults=False)
    strategy["updatedAt"] = to_epoch(now())


def _modified_configuration(strategy: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """UpdateMemory modifyMemoryStrategies[].configuration (ModifyStrategyConfiguration) merged into the stored form.

    The input is already split by stage (extraction / consolidation / reflection, or selfManagedConfiguration) in the
    same shape the strategy stores, so each given stage replaces the stored one and the others are kept.
    """
    current = dict(strategy.get("configuration") or {})
    if "type" in cfg:  # full stored-form configuration (as returned by GetMemory)
        return cfg
    if "selfManagedConfiguration" in cfg:
        if strategy["type"] != CUSTOM or current.get("type") != "SELF_MANAGED":
            raise ValidationException("selfManagedConfiguration can only modify a self-managed strategy")
        return {"type": "SELF_MANAGED", "selfManagedConfiguration": cfg["selfManagedConfiguration"]}
    stages = {k: cfg[k] for k in ("extraction", "consolidation", "reflection") if cfg.get(k)}
    if not stages:
        raise ValidationException("configuration must contain extraction, consolidation, reflection or selfManagedConfiguration")
    if current.get("type") == "SELF_MANAGED":
        raise ValidationException("a self-managed strategy can only be modified with selfManagedConfiguration")
    if not current.get("type"):
        current["type"] = {SEMANTIC: "SEMANTIC_OVERRIDE", SUMMARIZATION: "SUMMARY_OVERRIDE", USER_PREFERENCE:
                           "USER_PREFERENCE_OVERRIDE", EPISODIC: "EPISODIC_OVERRIDE"}.get(strategy["type"], "SEMANTIC_OVERRIDE")
    current.update(stages)
    return current


def _apply_common(strategy: dict[str, Any], spec: dict[str, Any], defaults: bool = True) -> None:
    templates = spec.get("namespaceTemplates") or spec.get("namespaces")
    if templates:
        strategy["namespaces"] = strategy["namespaceTemplates"] = list(templates)
    elif defaults:
        default = DEFAULT_NAMESPACES.get(effective_type(strategy), _ACTOR_NS)
        strategy["namespaces"] = strategy["namespaceTemplates"] = [default]
    if spec.get("memoryRecordSchema"):
        strategy["memoryRecordSchema"] = spec["memoryRecordSchema"]
    expiry = (spec.get("recordExpirySpecification") or {}).get("recordExpiryDurationDays")
    if expiry:
        strategy["recordExpiryDurationDays"] = int(expiry)


def _custom_configuration(cfg: dict[str, Any]) -> dict[str, Any]:
    if "selfManagedConfiguration" in cfg:
        return {"type": "SELF_MANAGED", "selfManagedConfiguration": cfg["selfManagedConfiguration"]}
    for key, (override_type, _, extraction_key, consolidation_key) in _OVERRIDES.items():
        if key not in cfg:
            continue
        override = cfg[key]
        out: dict[str, Any] = {"type": override_type}
        if extraction_key and override.get("extraction"):
            out["extraction"] = {"customExtractionConfiguration": {extraction_key: override["extraction"]}}
        if override.get("consolidation"):
            out["consolidation"] = {"customConsolidationConfiguration": {consolidation_key: override["consolidation"]}}
        if override.get("reflection"):
            out["reflection"] = {"customReflectionConfiguration": {"episodicReflectionOverride": override["reflection"]}}
        return out
    raise ValidationException("customMemoryStrategy.configuration must contain exactly one override")


def effective_type(strategy: dict[str, Any]) -> str:
    """Strategy type used for extraction (custom strategies resolve to their override's base type)."""
    if strategy["type"] != CUSTOM:
        return strategy["type"]
    cfg = strategy.get("configuration") or {}
    return _OVERRIDE_TO_TYPE.get(cfg.get("type"), "SELF_MANAGED")


def appended_prompt(strategy: dict[str, Any], stage: str) -> str:
    """The customer's ``appendToPrompt`` for ``stage`` in (extraction, consolidation, reflection), if any."""
    cfg = (strategy.get("configuration") or {}).get(stage) or {}
    for container in cfg.values():
        if isinstance(container, dict):
            for override in container.values():
                if isinstance(override, dict) and override.get("appendToPrompt"):
                    return override["appendToPrompt"]
    return ""


def reflection_namespaces(strategy: dict[str, Any]) -> list[str]:
    reflection = (strategy.get("configuration") or {}).get("reflection") or {}
    cfg = reflection.get("episodicReflectionConfiguration") or (reflection.get("customReflectionConfiguration") or {}).get("episodicReflectionOverride") or {}
    return cfg.get("namespaceTemplates") or cfg.get("namespaces") or [_ACTOR_NS]


def resolve_namespace(template: str, variables: dict[str, str]) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: variables.get(m.group(1), m.group(0)), template)


DEFAULT_EPISODE_NAMESPACE = "/strategies/{memoryStrategyId}/actors/{actorId}/sessions/{sessionId}"


def actor_scopes(templates: list[str], variables: dict[str, str]) -> list[str]:
    """Namespace prefixes holding all of one actor's episodes: each episode template cut before `{sessionId}`
    (e.g. `/episodes/{actorId}/{sessionId}` -> `/episodes/alice/`), so reflection works with custom namespaces."""
    scopes = []
    for template in templates or [DEFAULT_EPISODE_NAMESPACE]:
        head = template.split("{sessionId}", 1)[0]
        scope = resolve_namespace(head, variables)
        if scope and scope not in scopes:
            scopes.append(scope)
    return scopes


# Extraction instructions (passed to mem0 as custom instructions, or used directly for summary / episodic).
SEMANTIC_INSTRUCTIONS = (
    "Extract self-contained, factual statements about the user, their environment and the topics discussed "
    "(e.g. facts, decisions, entities, relationships). Each memory must make sense on its own. "
    "Write memories in the same language as the conversation."
)
USER_PREFERENCE_INSTRUCTIONS = (
    "Extract only the user's preferences, likes, dislikes, habits and choices (explicit or clearly implied), "
    "e.g. preferred language, tools, formats, schedules. Ignore general facts that are not preferences. "
    "Write memories in the same language as the conversation."
)
SUMMARY_PROMPT = (
    "You maintain a running summary of a conversation session. Merge the existing summary with the new messages "
    "into one concise summary that keeps all key topics, decisions, open questions and outcomes. "
    "Reply with the summary text only, in the language of the conversation."
)
EPISODE_PROMPT = (
    "Summarize the interaction as one episode with these sections: Situation, Intent, Actions taken "
    "(including tools), Outcome, Lessons. If an existing episode for this session is given, merge the new messages "
    "into it so the result still describes the whole session as one episode. Be concise. Reply with the episode "
    "text only, in the language of the conversation."
)
REFLECTION_PROMPT = (
    "Given recent episodes of an agent working with the same user, write 1-5 short, reusable insights "
    "(what worked, what failed, how to act next time). Write them in the same language as the episodes. "
    "Do not repeat or rephrase any of the existing insights; if nothing new was learned, reply with nothing. "
    "Reply with one insight per line, no numbering."
)
