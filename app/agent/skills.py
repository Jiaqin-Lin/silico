from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml

MAX_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024


class SkillError(Exception):
    pass


class UnknownSkill(SkillError, LookupError):
    pass


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    file_path: Path
    base_dir: Path
    disable_model_invocation: bool = False


@dataclass(frozen=True, slots=True)
class SkillDiagnostic:
    type: Literal["warning", "collision"]
    message: str
    path: Path


@dataclass(slots=True)
class LoadedSkills:
    skills: list[Skill] = field(default_factory=list)
    diagnostics: list[SkillDiagnostic] = field(default_factory=list)


def split_frontmatter(content: str) -> tuple[dict[str, object], str]:
    normalized = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---"):
        return {}, normalized
    end = normalized.find("\n---", 3)
    if end == -1:
        return {}, normalized
    data = yaml.safe_load(normalized[4:end])
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("frontmatter must be a mapping")
    return data, normalized[end + 4 :].strip()


def load_skills(
    paths: Sequence[str | Path], *, cwd: Path | None = None
) -> LoadedSkills:
    base = Path(cwd) if cwd is not None else Path.cwd()
    result = LoadedSkills()
    seen_files: set[Path] = set()
    seen_dirs: set[Path] = set()
    by_name: dict[str, Skill] = {}

    def add_file(file_path: Path) -> None:
        resolved = file_path.resolve()
        if resolved in seen_files:
            return
        seen_files.add(resolved)
        skill, diagnostics = _load_skill(resolved)
        result.diagnostics.extend(diagnostics)
        if skill is None:
            return
        existing = by_name.get(skill.name)
        if existing is not None:
            result.diagnostics.append(
                SkillDiagnostic(
                    type="collision",
                    message=f'name "{skill.name}" collision',
                    path=skill.file_path,
                )
            )
            return
        by_name[skill.name] = skill
        result.skills.append(skill)

    def scan(directory: Path) -> None:
        resolved = directory.resolve()
        if resolved in seen_dirs:
            return
        seen_dirs.add(resolved)

        skill_file = resolved / "SKILL.md"
        if skill_file.is_file():
            add_file(skill_file)
            return

        try:
            entries = sorted(resolved.iterdir(), key=lambda entry: entry.name)
        except OSError:
            return

        for entry in entries:
            if entry.name.startswith(".") or entry.name in (
                "node_modules",
                "README.md",
            ):
                continue
            if entry.is_dir():
                scan(entry)
            elif entry.suffix == ".md":
                add_file(entry)

    for raw in paths:
        path = Path(raw)
        if not path.is_absolute():
            path = base / path
        path = path.resolve()

        if not path.exists():
            result.diagnostics.append(
                SkillDiagnostic(
                    type="warning",
                    message="skill path does not exist",
                    path=path,
                )
            )
            continue
        if path.is_file():
            if path.suffix == ".md":
                add_file(path)
            else:
                result.diagnostics.append(
                    SkillDiagnostic(
                        type="warning",
                        message="skill path is not a markdown file",
                        path=path,
                    )
                )
            continue
        if path.is_dir():
            scan(path)
            continue
        result.diagnostics.append(
            SkillDiagnostic(
                type="warning",
                message="skill path is not a file or directory",
                path=path,
            )
        )

    return result


def _load_skill(file_path: Path) -> tuple[Skill | None, list[SkillDiagnostic]]:
    diagnostics: list[SkillDiagnostic] = []
    declared = file_path.name == "SKILL.md"

    try:
        content = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        diagnostics.append(
            SkillDiagnostic(
                type="warning",
                message=f"failed to read skill file: {exc}",
                path=file_path,
            )
        )
        return None, diagnostics

    try:
        frontmatter, _ = split_frontmatter(content)
    except (yaml.YAMLError, ValueError) as exc:
        if declared:
            diagnostics.append(
                SkillDiagnostic(
                    type="warning",
                    message=f"invalid frontmatter: {exc}",
                    path=file_path,
                )
            )
        return None, diagnostics

    description = frontmatter.get("description")
    has_description = isinstance(description, str) and bool(description.strip())
    if not declared and not has_description:
        return None, diagnostics

    for error in _description_errors(description):
        diagnostics.append(
            SkillDiagnostic(type="warning", message=error, path=file_path)
        )
    if not has_description:
        return None, diagnostics

    raw_name = frontmatter.get("name")
    name = (
        raw_name
        if isinstance(raw_name, str) and raw_name
        else file_path.parent.name
    )
    for error in _name_errors(name):
        diagnostics.append(
            SkillDiagnostic(type="warning", message=error, path=file_path)
        )

    return (
        Skill(
            name=name,
            description=description,
            file_path=file_path,
            base_dir=file_path.parent,
            disable_model_invocation=(
                frontmatter.get("disable-model-invocation") is True
            ),
        ),
        diagnostics,
    )


def _name_errors(name: str) -> list[str]:
    errors: list[str] = []
    if len(name) > MAX_NAME_LENGTH:
        errors.append(f"name exceeds {MAX_NAME_LENGTH} characters ({len(name)})")
    if not re.fullmatch(r"[a-z0-9-]+", name):
        errors.append(
            "name contains invalid characters (must be lowercase a-z, 0-9, "
            "hyphens only)"
        )
    if name.startswith("-") or name.endswith("-"):
        errors.append("name must not start or end with a hyphen")
    if "--" in name:
        errors.append("name must not contain consecutive hyphens")
    return errors


def _description_errors(description: object) -> list[str]:
    if not isinstance(description, str) or not description.strip():
        return ["description is required"]
    if len(description) > MAX_DESCRIPTION_LENGTH:
        return [
            f"description exceeds {MAX_DESCRIPTION_LENGTH} characters "
            f"({len(description)})"
        ]
    return []


def format_skills_for_prompt(skills: Sequence[Skill]) -> str:
    visible = [skill for skill in skills if not skill.disable_model_invocation]
    if not visible:
        return ""

    lines = [
        "",
        "",
        "The following skills provide specialized instructions for specific "
        "tasks.",
        "Use the read tool to load a skill's file when the task matches its "
        "description.",
        "Resolve relative paths against the skill's directory (parent of "
        "SKILL.md). Use absolute paths in tool calls.",
        "",
        "<available_skills>",
    ]
    for skill in visible:
        lines.extend(
            [
                "  <skill>",
                f"    <name>{_escape_xml(skill.name)}</name>",
                f"    <description>{_escape_xml(skill.description)}</description>",
                f"    <location>{_escape_xml(str(skill.file_path))}</location>",
                "  </skill>",
            ]
        )
    lines.append("</available_skills>")
    return "\n".join(lines)


def find_skill(skills: Sequence[Skill], name: str) -> Skill:
    for skill in skills:
        if skill.name == name:
            return skill
    known = ", ".join(sorted(skill.name for skill in skills)) or "none"
    raise UnknownSkill(f"unknown skill '{name}'; available skills: {known}")


def read_skill_body(skill: Skill) -> str:
    try:
        content = skill.file_path.read_text(encoding="utf-8")
        _, body = split_frontmatter(content)
    except (OSError, yaml.YAMLError, ValueError) as exc:
        raise SkillError(f"cannot read skill '{skill.name}': {exc}") from exc
    return body


def format_skill_block(skill: Skill, args: str = "") -> str:
    body = read_skill_body(skill)
    block = (
        f'<skill name="{skill.name}" location="{skill.file_path}">\n'
        f"References are relative to {skill.base_dir}.\n\n"
        f"{body}\n</skill>"
    )
    args = args.strip()
    return f"{block}\n\n{args}" if args else block


def _escape_xml(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


__all__ = [
    "LoadedSkills",
    "Skill",
    "SkillDiagnostic",
    "SkillError",
    "UnknownSkill",
    "find_skill",
    "format_skill_block",
    "format_skills_for_prompt",
    "load_skills",
    "read_skill_body",
    "split_frontmatter",
]
