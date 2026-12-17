"""G22-R1 (#389): модель навыков — skill.toml, реестр Zi, проверка tools/qatum."""

from __future__ import annotations

from pathlib import Path

import pytest

from apiserver.skills import (
    SKILL_KEYS,
    SkillError,
    load_skill,
    normalize_tool_catalog,
    parse_skill_toml,
    validate_skill_entry,
    validate_skill_registry,
)

DIGEST = "sha256:" + "a" * 64
CATALOG = {"web_fetch": "web:fetch", "browser_fetch": "web.browser.fetch"}


def skill(name: str = "web-sources", **overrides) -> dict:
    entry = {
        "name": name,
        "version": "1.0.0",
        "digest": DIGEST,
        "instructions": "Use web_fetch for static pages, browser_fetch for JS.",
        "tools": [{"name": "web_fetch", "qatum": "web:fetch"}],
        "knowledge": ["knowledge/web-sources.md"],
    }
    entry.update(overrides)
    return entry


def test_validate_skill_entry_returns_normalized_copy() -> None:
    entry = skill()
    result = validate_skill_entry(entry)
    assert result == entry
    assert result is not entry
    assert result["tools"] is not entry["tools"]
    assert result["tools"][0] is not entry["tools"][0]
    result["tools"][0]["name"] = "tampered"
    assert entry["tools"][0]["name"] == "web_fetch"


@pytest.mark.parametrize("missing", sorted(SKILL_KEYS))
def test_validate_skill_entry_requires_all_fields(missing: str) -> None:
    entry = skill()
    del entry[missing]
    with pytest.raises(SkillError):
        validate_skill_entry(entry)


def test_validate_skill_entry_rejects_unknown_field() -> None:
    entry = skill()
    entry["description"] = "not in the skill model"
    with pytest.raises(SkillError, match="unknown"):
        validate_skill_entry(entry)


@pytest.mark.parametrize(
    "key",
    [
        "runtime", "budget", "permissions", "qatum", "loop", "exec",
        "command", "entrypoint", "spawn", "schedule", "capabilities", "grants",
    ],
)
def test_skill_cannot_declare_runtime_budget_or_rights(key: str) -> None:
    entry = skill()
    entry[key] = ["allow"]
    with pytest.raises(SkillError, match="instruction-only"):
        validate_skill_entry(entry)


@pytest.mark.parametrize("name", ["", "Web", "bad/name", "../escape", "a" * 64])
def test_skill_name_is_a_directory_name(name: str) -> None:
    with pytest.raises(SkillError):
        validate_skill_entry(skill(name=name))


@pytest.mark.parametrize("version", ["1.0", "v1.0.0", "1.0.0.", ""])
def test_skill_version_is_semver_like(version: str) -> None:
    with pytest.raises(SkillError):
        validate_skill_entry(skill(version=version))


@pytest.mark.parametrize(
    "digest",
    ["sha256:abc", "md5:" + "a" * 64, "sha256:" + "A" * 64, "sha256:" + "a" * 63],
)
def test_skill_digest_is_sha256_hex(digest: str) -> None:
    with pytest.raises(SkillError):
        validate_skill_entry(skill(digest=digest))


@pytest.mark.parametrize("instructions", ["", "   ", 42, "x" * 65537])
def test_skill_instructions_must_be_bounded_text(instructions: object) -> None:
    with pytest.raises(SkillError):
        validate_skill_entry(skill(instructions=instructions))


def test_tools_must_be_objects_with_name_and_qatum() -> None:
    for tools in (
        "web_fetch",
        [{"name": "web_fetch"}],
        [{"name": "web_fetch", "qatum": "web:fetch", "extra": 1}],
        [{"name": "Web Fetch", "qatum": "web:fetch"}],
        [{"name": "web_fetch", "qatum": "web fetch"}],
    ):
        with pytest.raises(SkillError):
            validate_skill_entry(skill(tools=tools))


def test_duplicate_tool_references_are_rejected() -> None:
    tool = {"name": "web_fetch", "qatum": "web:fetch"}
    with pytest.raises(SkillError):
        validate_skill_entry(skill(tools=[tool, dict(tool)]))


@pytest.mark.parametrize(
    "ref",
    ["", "/abs/path", "knowledge/../secret", "knowledge//a", "knowledge\\a", "a\x00b", "."],
)
def test_knowledge_refs_are_safe_relative_paths(ref: str) -> None:
    with pytest.raises(SkillError):
        validate_skill_entry(skill(knowledge=[ref]))


def test_knowledge_refs_accept_plain_relative_paths() -> None:
    result = validate_skill_entry(skill(knowledge=["knowledge/a.md", "facts/recent"]))
    assert result["knowledge"] == ["knowledge/a.md", "facts/recent"]


TOML_SKILL = '''\
name = "web-sources"
version = "1.0.0"
digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
instructions = "Use web_fetch for static pages, browser_fetch for JS."
knowledge = ["knowledge/web-sources.md"]

[[tools]]
name = "web_fetch"
qatum = "web:fetch"
'''


def test_parse_skill_toml_accepts_the_model() -> None:
    assert parse_skill_toml(TOML_SKILL) == skill()


def test_parse_skill_toml_rejects_syntax_error() -> None:
    with pytest.raises(SkillError):
        parse_skill_toml("name = [unclosed")


def test_parse_skill_toml_rejects_runtime_field() -> None:
    text = TOML_SKILL.replace(
        'name = "web-sources"', 'name = "web-sources"\nruntime = true', 1
    )
    with pytest.raises(SkillError, match="instruction-only"):
        parse_skill_toml(text)


def test_load_skill_reads_zi_layout(tmp_path: Path) -> None:
    path = tmp_path / "skills" / "web-sources" / "skill.toml"
    path.parent.mkdir(parents=True)
    path.write_text(TOML_SKILL, encoding="utf-8")
    assert load_skill(tmp_path, "web-sources") == skill()


def test_load_skill_requires_directory_name_to_match(tmp_path: Path) -> None:
    path = tmp_path / "skills" / "other" / "skill.toml"
    path.parent.mkdir(parents=True)
    path.write_text(TOML_SKILL, encoding="utf-8")
    with pytest.raises(SkillError, match="does not match"):
        load_skill(tmp_path, "other")


def test_load_skill_rejects_bad_name_and_missing_file(tmp_path: Path) -> None:
    with pytest.raises(SkillError):
        load_skill(tmp_path, "../escape")
    with pytest.raises(SkillError):
        load_skill(tmp_path, "web-sources")


def test_normalize_tool_catalog_accepts_mapping_and_list_forms() -> None:
    assert normalize_tool_catalog({"web_fetch": "web:fetch"}) == {"web_fetch": "web:fetch"}
    assert normalize_tool_catalog({"web_fetch": {"qatum": "web:fetch"}}) == {
        "web_fetch": "web:fetch"
    }
    assert normalize_tool_catalog({"web_fetch": {"capability": "web:fetch"}}) == {
        "web_fetch": "web:fetch"
    }
    assert normalize_tool_catalog(
        [{"name": "web_fetch", "qatum": "web:fetch"}]
    ) == {"web_fetch": "web:fetch"}
    assert normalize_tool_catalog(
        [{"name": "web_fetch", "capability": "web:fetch", "args_schema": {}}]
    ) == {"web_fetch": "web:fetch"}


@pytest.mark.parametrize(
    "catalog",
    [
        None,
        "web_fetch",
        {"Web Fetch": "web:fetch"},
        {"web_fetch": "web fetch"},
        {"web_fetch": {"qatum": ""}},
        [{"name": "web_fetch"}],
        [{"name": "web_fetch", "qatum": "web:fetch"}, "other"],
    ],
)
def test_normalize_tool_catalog_rejects_malformed(catalog: object) -> None:
    with pytest.raises(SkillError):
        normalize_tool_catalog(catalog)


def test_registry_accepts_skills_whose_tools_exist_and_qatum_matches() -> None:
    registry = [
        skill(),
        skill("browser", tools=[{"name": "browser_fetch", "qatum": "web.browser.fetch"}]),
    ]
    result = validate_skill_registry(registry, CATALOG)
    assert [item["name"] for item in result] == ["web-sources", "browser"]


def test_registry_denies_missing_tool() -> None:
    with pytest.raises(SkillError, match="not registered"):
        validate_skill_registry([skill(tools=[{"name": "nope", "qatum": "web:fetch"}])], CATALOG)


def test_registry_denies_qatum_mismatch() -> None:
    with pytest.raises(SkillError, match="!="):
        validate_skill_registry(
            [skill(tools=[{"name": "web_fetch", "qatum": "web:fetch.wrong"}])], CATALOG
        )


def test_registry_denies_duplicate_skill_names() -> None:
    with pytest.raises(SkillError, match="duplicate"):
        validate_skill_registry([skill(), skill()], CATALOG)


def test_registry_denies_runtime_field() -> None:
    entry = skill()
    entry["runtime"] = {"loop": True}
    with pytest.raises(SkillError, match="instruction-only"):
        validate_skill_registry([entry], CATALOG)


@pytest.mark.parametrize("registry", [None, {}, "web-sources"])
def test_registry_must_be_a_list(registry: object) -> None:
    with pytest.raises(SkillError):
        validate_skill_registry(registry, CATALOG)


def test_empty_registry_is_valid() -> None:
    assert validate_skill_registry([], CATALOG) == []
