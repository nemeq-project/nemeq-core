"""G22-R1 (#389): модель навыков — версионируемая инструкция «как решать».

Навык — только данные: у него нет runtime, бюджета, прав и скрытого цикла.
Инструменты и qatum принадлежат инструментам; навык лишь ссылается на них.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

SKILL_KEYS: frozenset[str] = frozenset(
    {"name", "version", "digest", "instructions", "tools", "knowledge"}
)
TOOL_KEYS: frozenset[str] = frozenset({"name", "qatum"})
FORBIDDEN_SKILL_KEYS: frozenset[str] = frozenset(
    {
        "runtime", "budget", "permissions", "permission", "capabilities",
        "capability", "grants", "grant", "rights", "qatum", "loop",
        "max_iterations", "exec", "command", "entrypoint", "spawn", "schedule",
    }
)

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_TOOL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_QATUM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._/-]{0,127}$")
_MAX_INSTRUCTIONS = 65536


class SkillError(ValueError):
    status = 422
    reason = "Invalid"

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _token(value: object, pattern: re.Pattern[str], label: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise SkillError(f"{label} does not match {pattern.pattern}")
    return value


def _knowledge_ref(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise SkillError("knowledge ref must be a non-empty string")
    if value.startswith("/") or "\\" in value:
        raise SkillError(f"unsafe knowledge ref: {value!r}")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise SkillError(f"unsafe knowledge ref: {value!r}")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise SkillError(f"unsafe knowledge ref: {value!r}")
    return value


def validate_skill_entry(entry: object) -> dict[str, Any]:
    """Проверить запись навыка (skill.toml или реестр Zi) и вернуть копию."""
    if not isinstance(entry, dict):
        raise SkillError("skill entry must be an object")
    forbidden = sorted(set(entry) & FORBIDDEN_SKILL_KEYS)
    if forbidden:
        raise SkillError(
            f"skill is instruction-only: field {forbidden[0]!r} is not allowed"
        )
    missing = sorted(SKILL_KEYS - set(entry))
    if missing:
        raise SkillError(f"missing skill field: {missing[0]!r}")
    unknown = sorted(set(entry) - SKILL_KEYS)
    if unknown:
        raise SkillError(f"unknown skill field: {unknown[0]!r}")

    name = _token(entry["name"], _NAME_RE, "skill name")
    version = _token(entry["version"], _VERSION_RE, "skill version")
    digest = _token(entry["digest"], _DIGEST_RE, "skill digest")

    instructions = entry["instructions"]
    if not isinstance(instructions, str) or not instructions.strip():
        raise SkillError("skill instructions must be a non-empty string")
    if len(instructions) > _MAX_INSTRUCTIONS:
        raise SkillError(
            f"skill instructions exceed {_MAX_INSTRUCTIONS} characters"
        )

    raw_tools = entry["tools"]
    if not isinstance(raw_tools, list):
        raise SkillError("skill tools must be a list")
    tools: list[dict[str, str]] = []
    seen_tools: set[str] = set()
    for tool in raw_tools:
        if not isinstance(tool, dict) or set(tool) != TOOL_KEYS:
            raise SkillError("skill tool must be an object with name and qatum")
        tool_name = _token(tool["name"], _TOOL_RE, "tool name")
        qatum = _token(tool["qatum"], _QATUM_RE, "tool qatum")
        if tool_name in seen_tools:
            raise SkillError(f"duplicate tool: {tool_name!r}")
        seen_tools.add(tool_name)
        tools.append({"name": tool_name, "qatum": qatum})

    raw_knowledge = entry["knowledge"]
    if not isinstance(raw_knowledge, list):
        raise SkillError("skill knowledge must be a list")
    knowledge = [_knowledge_ref(ref) for ref in raw_knowledge]

    return {
        "name": name,
        "version": version,
        "digest": digest,
        "instructions": instructions,
        "tools": tools,
        "knowledge": knowledge,
    }


def normalize_tool_catalog(catalog: object) -> dict[str, str]:
    """Привести каталог инструментов к виду {name: qatum}."""
    pairs: list[tuple[object, object]] = []
    if isinstance(catalog, dict):
        for name, value in catalog.items():
            if isinstance(value, str):
                qatum: object = value
            elif isinstance(value, dict):
                qatum = value.get("qatum", value.get("capability"))
            else:
                raise SkillError(f"tool {name!r}: qatum must be a string")
            pairs.append((name, qatum))
    elif isinstance(catalog, list):
        for item in catalog:
            if not isinstance(item, dict):
                raise SkillError("tool catalog entry must be an object")
            pairs.append((item.get("name"), item.get("qatum", item.get("capability"))))
    else:
        raise SkillError("tool catalog must be a mapping or a list")

    result: dict[str, str] = {}
    for name, qatum in pairs:
        tool_name = _token(name, _TOOL_RE, "tool name")
        tool_qatum = _token(qatum, _QATUM_RE, "tool qatum")
        if tool_name in result:
            raise SkillError(f"duplicate tool in catalog: {tool_name!r}")
        result[tool_name] = tool_qatum
    return result


def validate_skill_registry(registry: object, catalog: object) -> list[dict[str, Any]]:
    """Реестр навыков Zi: tools[] существуют, qatum совпадает."""
    if not isinstance(registry, list):
        raise SkillError("skills registry must be a list")
    tools = normalize_tool_catalog(catalog)
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in registry:
        entry = validate_skill_entry(raw)
        name = entry["name"]
        if name in seen:
            raise SkillError(f"duplicate skill: {name!r}")
        seen.add(name)
        for tool in entry["tools"]:
            actual = tools.get(tool["name"])
            if actual is None:
                raise SkillError(
                    f"skill {name!r}: tool {tool['name']!r} is not registered"
                )
            if actual != tool["qatum"]:
                raise SkillError(
                    f"skill {name!r}: tool {tool['name']!r} qatum "
                    f"{tool['qatum']!r} != registered {actual!r}"
                )
        entries.append(entry)
    return entries


def parse_skill_toml(text: str) -> dict[str, Any]:
    if not isinstance(text, str):
        raise SkillError("skill TOML must be text")
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SkillError(f"invalid skill TOML: {exc}") from exc
    return validate_skill_entry(data)


def load_skill(root: str | Path, name: str) -> dict[str, Any]:
    """Прочитать `root/skills/<name>/skill.toml` и проверить модель."""
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise SkillError(f"invalid skill name: {name!r}")
    path = Path(root) / "skills" / name / "skill.toml"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SkillError(f"cannot read skill {name!r}: {exc}") from exc
    entry = parse_skill_toml(text)
    if entry["name"] != name:
        raise SkillError(
            f"skill {name!r}: name {entry['name']!r} does not match directory"
        )
    return entry
