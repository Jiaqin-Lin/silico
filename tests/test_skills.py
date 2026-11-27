from pathlib import Path

import pytest
import yaml

from app.agent.skills import (
    MAX_DESCRIPTION_LENGTH,
    Skill,
    UnknownSkill,
    find_skill,
    format_skill_block,
    format_skills_for_prompt,
    load_skills,
    read_skill_body,
    split_frontmatter,
)


def write_skill(
    directory: Path,
    *,
    name: str | None = None,
    description: str | None = "A test skill.",
    body: str = "# Skill\n\nDo the thing.",
    disable_model_invocation: bool = False,
    raw_frontmatter: str | None = None,
    filename: str = "SKILL.md",
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    if raw_frontmatter is not None:
        content = f"---\n{raw_frontmatter}\n---\n\n{body}"
    else:
        fields: dict[str, object] = {}
        if name is not None:
            fields["name"] = name
        if description is not None:
            fields["description"] = description
        if disable_model_invocation:
            fields["disable-model-invocation"] = True
        frontmatter = yaml.safe_dump(fields, sort_keys=False) if fields else ""
        content = f"---\n{frontmatter}---\n\n{body}" if fields else body
    path = directory / filename
    path.write_text(content, encoding="utf-8")
    return path


def test_loads_a_skill_directory(tmp_path: Path) -> None:
    path = write_skill(
        tmp_path / "pdf-tools",
        name="pdf-tools",
        description="Extract text from PDF files.",
        body="# PDF tools\n\nRead the reference first.",
    )

    loaded = load_skills([tmp_path])

    assert loaded.diagnostics == []
    assert [skill.name for skill in loaded.skills] == ["pdf-tools"]
    skill = loaded.skills[0]
    assert skill.description == "Extract text from PDF files."
    assert skill.file_path == path.resolve()
    assert skill.base_dir == path.parent.resolve()
    assert skill.disable_model_invocation is False


def test_loads_root_markdown_and_nested_skills(tmp_path: Path) -> None:
    skills = tmp_path / "skills"
    write_skill(
        skills / "one",
        name="one",
        description="First.",
    )
    write_skill(
        skills / "two" / "nested",
        name="nested",
        description="Nested.",
    )
    write_skill(
        skills,
        name="loose",
        description="A standalone markdown skill.",
        filename="loose.md",
    )

    loaded = load_skills([skills])

    assert [skill.name for skill in loaded.skills] == ["loose", "one", "nested"]
    assert loaded.diagnostics == []


def test_root_skill_stops_recursion(tmp_path: Path) -> None:
    write_skill(tmp_path, name="root", description="Root wins.")
    write_skill(tmp_path / "child", name="child", description="Child loses.")

    loaded = load_skills([tmp_path])

    assert [skill.name for skill in loaded.skills] == ["root"]


def test_skips_skill_without_description(tmp_path: Path) -> None:
    write_skill(tmp_path, name="no-description", description=None)

    loaded = load_skills([tmp_path])

    assert loaded.skills == []
    assert any("description is required" in item.message for item in loaded.diagnostics)


def test_skips_standalone_markdown_without_description_silently(
    tmp_path: Path,
) -> None:
    (tmp_path / "loose.md").write_text("# Just notes\n", encoding="utf-8")

    loaded = load_skills([tmp_path])

    assert loaded.skills == []
    assert loaded.diagnostics == []


def test_skips_invalid_yaml(tmp_path: Path) -> None:
    write_skill(tmp_path, raw_frontmatter="name: [unclosed")

    loaded = load_skills([tmp_path])

    assert loaded.skills == []
    assert any("invalid frontmatter" in item.message for item in loaded.diagnostics)


def test_preserves_multiline_description(tmp_path: Path) -> None:
    write_skill(
        tmp_path,
        name="multiline",
        description="First line.\nSecond line.",
    )

    loaded = load_skills([tmp_path])

    assert "\n" in loaded.skills[0].description
    assert "Second line." in loaded.skills[0].description


def test_name_falls_back_to_directory(tmp_path: Path) -> None:
    write_skill(tmp_path / "fallback", name=None, description="No name field.")

    loaded = load_skills([tmp_path])

    assert loaded.skills[0].name == "fallback"


def test_invalid_name_loads_with_a_warning(tmp_path: Path) -> None:
    write_skill(tmp_path, name="Bad_Name", description="Still loads.")

    loaded = load_skills([tmp_path])

    assert loaded.skills[0].name == "Bad_Name"
    assert any(
        "invalid characters" in item.message for item in loaded.diagnostics
    )


def test_long_description_loads_with_a_warning(tmp_path: Path) -> None:
    write_skill(
        tmp_path,
        name="long-description",
        description="x" * (MAX_DESCRIPTION_LENGTH + 1),
    )

    loaded = load_skills([tmp_path])

    assert len(loaded.skills) == 1
    assert any("description exceeds" in item.message for item in loaded.diagnostics)


def test_disable_model_invocation_is_parsed(tmp_path: Path) -> None:
    write_skill(
        tmp_path,
        name="hidden",
        description="Only by command.",
        disable_model_invocation=True,
    )

    loaded = load_skills([tmp_path])

    assert loaded.skills[0].disable_model_invocation is True


def test_collision_keeps_the_first_skill(tmp_path: Path) -> None:
    write_skill(
        tmp_path / "first" / "calendar",
        name="calendar",
        description="First calendar.",
    )
    write_skill(
        tmp_path / "second" / "calendar",
        name="calendar",
        description="Second calendar.",
    )

    loaded = load_skills([tmp_path / "first", tmp_path / "second"])

    assert [skill.description for skill in loaded.skills] == ["First calendar."]
    assert any(
        item.type == "collision" and 'name "calendar" collision' in item.message
        for item in loaded.diagnostics
    )


def test_missing_path_is_reported(tmp_path: Path) -> None:
    loaded = load_skills([tmp_path / "missing"])

    assert loaded.skills == []
    assert any(
        "skill path does not exist" in item.message for item in loaded.diagnostics
    )


def test_non_markdown_file_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("notes", encoding="utf-8")

    loaded = load_skills([path])

    assert loaded.skills == []
    assert any(
        "skill path is not a markdown file" in item.message
        for item in loaded.diagnostics
    )


def test_the_same_path_is_loaded_once(tmp_path: Path) -> None:
    write_skill(tmp_path, name="once", description="Only once.")

    loaded = load_skills([tmp_path, tmp_path])

    assert [skill.name for skill in loaded.skills] == ["once"]
    assert loaded.diagnostics == []


def test_format_returns_empty_without_visible_skills() -> None:
    hidden = Skill(
        name="hidden",
        description="Hidden.",
        file_path=Path("/tmp/hidden/SKILL.md"),
        base_dir=Path("/tmp/hidden"),
        disable_model_invocation=True,
    )

    assert format_skills_for_prompt([]) == ""
    assert format_skills_for_prompt([hidden]) == ""


def test_format_renders_the_catalog() -> None:
    skill = Skill(
        name="pdf-tools",
        description='A skill with <special> & "characters".',
        file_path=Path("/tmp/pdf-tools/SKILL.md"),
        base_dir=Path("/tmp/pdf-tools"),
    )

    text = format_skills_for_prompt([skill])

    assert text.startswith(
        "\n\nThe following skills provide specialized instructions for specific tasks."
    )
    assert "Use the read tool to load a skill's file" in text
    assert "<available_skills>" in text
    assert "<name>pdf-tools</name>" in text
    assert "&lt;special&gt;" in text
    assert "&amp;" in text
    assert "&quot;characters&quot;" in text
    assert "<location>/tmp/pdf-tools/SKILL.md</location>" in text
    assert text.endswith("</available_skills>")


def test_format_renders_multiple_skills() -> None:
    skills = [
        Skill(
            name="one",
            description="First.",
            file_path=Path("/tmp/one/SKILL.md"),
            base_dir=Path("/tmp/one"),
        ),
        Skill(
            name="two",
            description="Second.",
            file_path=Path("/tmp/two/SKILL.md"),
            base_dir=Path("/tmp/two"),
        ),
    ]

    text = format_skills_for_prompt(skills)

    assert "<name>one</name>" in text
    assert "<name>two</name>" in text


def test_read_skill_body_strips_frontmatter(tmp_path: Path) -> None:
    path = write_skill(
        tmp_path,
        name="body",
        description="Body test.",
        body="# Heading\n\nInstructions.",
    )
    loaded = load_skills([tmp_path])

    assert read_skill_body(loaded.skills[0]) == "# Heading\n\nInstructions."
    assert path.exists()


def test_format_skill_block_appends_args(tmp_path: Path) -> None:
    write_skill(
        tmp_path,
        name="pdf-tools",
        description="Extract PDFs.",
        body="# PDF tools\n\nUse the reference.",
    )
    skill = load_skills([tmp_path]).skills[0]

    block = format_skill_block(skill, "extract report.pdf")

    assert block.startswith(
        f'<skill name="pdf-tools" location="{skill.file_path}">\n'
    )
    assert f"References are relative to {skill.base_dir}." in block
    assert "# PDF tools\n\nUse the reference." in block
    assert block.endswith("</skill>\n\nextract report.pdf")

    bare = format_skill_block(skill)
    assert bare.endswith("</skill>")


def test_find_skill_raises_for_an_unknown_name(tmp_path: Path) -> None:
    write_skill(tmp_path, name="known", description="Known.")

    with pytest.raises(UnknownSkill, match="unknown skill 'missing'"):
        find_skill(load_skills([tmp_path]).skills, "missing")


def test_split_frontmatter_handles_missing_and_crlf() -> None:
    data, body = split_frontmatter("no frontmatter")
    assert data == {}
    assert body == "no frontmatter"

    data, body = split_frontmatter("---\r\nname: crlf\r\n---\r\n\r\nbody\r\n")
    assert data == {"name": "crlf"}
    assert body == "body"
