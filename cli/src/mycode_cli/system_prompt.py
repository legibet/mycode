"""System prompt construction.

This module owns the full runtime system prompt:

- base prompt text (inlined below as _BASE_PROMPT)
- project instructions from AGENTS.md
- available skills from SKILL.md files
"""

from __future__ import annotations

import html
import logging
import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import yaml

from mycode.messages import ContentBlock, text_block
from mycode_cli.config import project_dirs, resolve_mycode_home

logger = logging.getLogger(__name__)

_MAX_SCAN_DEPTH = 3
_MAX_DIRS_PER_ROOT = 200
_SKIP_DIRS = frozenset({"node_modules", "__pycache__", ".git"})
_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_NAME_MAX_LEN = 64
_DESCRIPTION_MAX_LEN = 1024  # Agent Skills spec limit
_SKILLS_PROMPT_WARN_CHARS = 16_000  # ~4k tokens; the catalog is always loaded into the system prompt
_BUILTIN_SLASH_NAMES = (
    "compact",
    "new",
    "clear",
    "resume",
    "rewind",
    "model",
    "effort",
    "agents",
    "quit",
    "exit",
)
_RESERVED_SLASH_NAMES = frozenset(name[:length] for name in _BUILTIN_SLASH_NAMES for length in range(1, len(name) + 1))

_BASE_PROMPT = "You are mycode, a coding agent working in the user's workspace. {calls}"

_SUBAGENT_PROMPT = (
    "You are a subagent in mycode, started by another agent to carry out the task in the first message. "
    "Your final message is returned to that agent and is not shown to the user, so make it self-contained "
    "and concise. Include the result and the facts the agent needs to use it. {calls}"
)

_DIRECT_CALLS = "Run independent tool calls in parallel."
_FULL_CODE_CALLS = "Combine related steps into one `python` call."


# ---------------------------------------------------------------------
# Full system prompt assembly
# ---------------------------------------------------------------------


def build_system_prompt(
    cwd: str,
    skills: list[Skill],
    *,
    full_codemode: bool = False,
    subagent: bool = False,
    role: str = "",
) -> str:
    """Build the runtime system prompt for the workspace ``cwd`` and its discovered ``skills``.

    With ``full_codemode`` it tells the model that workspace tools live inside ``python``.
    With ``subagent`` it frames the prompt for a child agent and places ``role`` ahead of
    project context.
    """

    calls = _FULL_CODE_CALLS if full_codemode else _DIRECT_CALLS
    template = _SUBAGENT_PROMPT if subagent else _BASE_PROMPT
    parts = [template.format(calls=calls)]

    if role.strip():
        parts.append(role.strip())

    instructions_prompt = load_instructions_prompt(cwd)
    if instructions_prompt:
        parts.append(instructions_prompt)

    skills_prompt = format_skills_prompt(skills)
    if skills_prompt:
        parts.append(skills_prompt)

    parts.append(f"Current working directory: {cwd}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------------
# Project instructions from AGENTS.md
# ---------------------------------------------------------------------


def discover_instruction_files(cwd: str) -> list[Path]:
    """Discover global AGENTS.md and project AGENTS.md files."""

    home = Path.home().resolve(strict=False)
    mycode_home = resolve_mycode_home()
    files: list[Path] = []

    global_candidate = mycode_home / "AGENTS.md"
    compat_global_candidate = home / ".agents" / "AGENTS.md"
    if global_candidate.is_file():
        files.append(global_candidate)
    elif compat_global_candidate.is_file():
        files.append(compat_global_candidate)

    for directory in project_dirs(cwd):
        local_candidate = directory / "AGENTS.md"
        if local_candidate.is_file():
            files.append(local_candidate)

    return files


def load_instructions_prompt(cwd: str) -> str:
    """Load AGENTS.md files into one prompt block ordered by specificity."""

    sections: list[str] = []

    for path in discover_instruction_files(cwd):
        try:
            text = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            logger.warning("Failed to read instruction file: %s", path)
            continue

        if text:
            sections.append(f"Instructions from: {path}\n{text}")

    if not sections:
        return ""

    header = (
        ["Files are ordered from global to project to cwd. Later instructions take precedence.", ""]
        if len(sections) > 1
        else []
    )
    return "\n".join(
        [
            "<project_instructions>",
            *header,
            "\n\n".join(sections),
            "</project_instructions>",
        ]
    )


# ---------------------------------------------------------------------
# Skill discovery from SKILL.md
# ---------------------------------------------------------------------


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    path: str
    body: str


def parse_frontmatter(text: str) -> tuple[dict[str, object], str] | None:
    """Extract YAML frontmatter and the instruction body."""

    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None

    closing_index: int | None = None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            closing_index = index
            break

    if closing_index is None:
        return None

    try:
        parsed = yaml.safe_load("\n".join(lines[1:closing_index]))
    except yaml.YAMLError:
        return None

    if not isinstance(parsed, dict):
        return None
    return parsed, "\n".join(lines[closing_index + 1 :]).strip()


def _parse_skill_md(path: Path, fallback_name: str) -> Skill | None:
    """Parse a SKILL.md file and return a Skill, or None if invalid."""

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        logger.warning("Failed to read skill file: %s", path)
        return None

    parsed = parse_frontmatter(text)
    if not parsed:
        logger.debug("No valid frontmatter in %s", path)
        return None
    frontmatter, body = parsed

    name: str | None = None
    for candidate in (frontmatter.get("name"), fallback_name):
        if not isinstance(candidate, str):
            continue
        candidate = candidate.strip()
        if not candidate or len(candidate) > _NAME_MAX_LEN or not _NAME_RE.match(candidate):
            continue
        name = candidate
        break

    if not name:
        logger.warning("Skill missing valid name: %s", path)
        return None

    raw_description = frontmatter.get("description")
    if not isinstance(raw_description, str) or not raw_description.strip():
        logger.warning("Skill missing description: %s (name=%s)", path, name)
        return None
    description = raw_description.strip()
    if len(description) > _DESCRIPTION_MAX_LEN:
        # Over the Agent Skills spec limit: load anyway so the skill stays
        # usable, but flag the bloat to the author.
        logger.warning("Skill description exceeds %d chars (%d): %s", _DESCRIPTION_MAX_LEN, len(description), path)

    return Skill(
        name=name,
        description=description,
        path=str(path.resolve()),
        body=body,
    )


def _scan_skill_root(root: Path) -> list[Skill]:
    """Scan one skills root for direct markdown skills and nested SKILL.md files."""

    if not root.is_dir():
        return []

    skills: list[Skill] = []

    try:
        root_entries = [entry for entry in sorted(root.iterdir()) if not entry.name.startswith(".")]
    except PermissionError:
        logger.warning("Permission denied scanning: %s", root)
        return []

    for entry in root_entries:
        if not entry.is_file() or entry.suffix != ".md":
            continue
        skill = _parse_skill_md(entry, fallback_name=entry.stem)
        if skill:
            skills.append(skill)

    dirs_scanned = 0
    pending_dirs = deque((entry, 1) for entry in root_entries if entry.name not in _SKIP_DIRS and entry.is_dir())

    while pending_dirs and dirs_scanned < _MAX_DIRS_PER_ROOT:
        current, depth = pending_dirs.popleft()
        dirs_scanned += 1

        skill_md = current / "SKILL.md"
        if skill_md.is_file():
            skill = _parse_skill_md(skill_md, fallback_name=current.name)
            if skill:
                skills.append(skill)

        if current.is_symlink() or depth >= _MAX_SCAN_DEPTH:
            continue

        try:
            child_entries = [
                entry
                for entry in sorted(current.iterdir())
                if not entry.name.startswith(".") and entry.name not in _SKIP_DIRS
            ]
        except PermissionError:
            continue

        for entry in child_entries:
            if entry.is_dir():
                pending_dirs.append((entry, depth + 1))

    return skills


def discover_skills(cwd: str) -> list[Skill]:
    """Discover skills from global and project config roots."""

    home = Path.home()
    mycode_home = resolve_mycode_home()

    # Later roots win, so native mycode paths override compat paths and
    # nearer project config overrides global and parent project config.
    roots = [home / ".agents" / "skills", mycode_home / "skills"]
    for directory in project_dirs(cwd):
        roots.append(directory / ".agents" / "skills")
        roots.append(directory / ".mycode" / "skills")

    skills_by_name: dict[str, Skill] = {}
    # A file reachable twice (symlinks, overlapping roots) loads once, from its first root.
    seen_paths: set[str] = set()

    for root in roots:
        for skill in _scan_skill_root(root):
            if skill.path in seen_paths:
                continue
            seen_paths.add(skill.path)
            if skill.name in skills_by_name:
                logger.debug("Skill %r from %s overrides %s", skill.name, skill.path, skills_by_name[skill.name].path)
            skills_by_name[skill.name] = skill

    return sorted(skills_by_name.values(), key=lambda skill: skill.name)


def discover_slash_skills(cwd: str) -> list[Skill]:
    """Return skills whose names do not collide with built-in slash commands."""

    return [skill for skill in discover_skills(cwd) if skill.name not in _RESERVED_SLASH_NAMES]


def build_skill_snapshot_blocks(text: str, cwd: str) -> list[ContentBlock]:
    """Expand standalone ``/<skill-name>`` references in first-use order."""

    names = [token[1:] for token in text.split() if token.startswith("/")]
    if not names:
        return []

    skills = {skill.name: skill for skill in discover_slash_skills(cwd)}
    blocks: list[ContentBlock] = []
    seen: set[str] = set()
    for name in names:
        skill = skills.get(name)
        if not skill or name in seen:
            continue
        seen.add(name)
        base_dir = str(Path(skill.path).parent)
        snapshot = (
            f'<skill name="{skill.name}" location="{skill.path}">\nBase directory: {base_dir}\n\n{skill.body}\n</skill>'
        )
        blocks.append(text_block(snapshot, meta={"skill_snapshot": True}))
    return blocks


def format_skills_prompt(skills: list[Skill]) -> str:
    """Format skills as an <available_skills> block."""

    if not skills:
        return ""
    logger.info("Discovered %d skill(s): %s", len(skills), ", ".join(skill.name for skill in skills))

    lines = [
        "<available_skills>",
        "When a task matches a skill below, read its <location> and follow the instructions.",
        "Relative paths inside a skill file resolve against the skill's directory (dirname of <location>).",
        "",
    ]
    # Escape element content so a description cannot break out of the block.
    for skill in skills:
        lines.append("  <skill>")
        lines.append(f"    <name>{html.escape(skill.name, quote=False)}</name>")
        lines.append(f"    <description>{html.escape(skill.description, quote=False)}</description>")
        lines.append(f"    <location>{html.escape(skill.path, quote=False)}</location>")
        lines.append("  </skill>")
    lines.append("</available_skills>")

    prompt = "\n".join(lines)
    if len(prompt) > _SKILLS_PROMPT_WARN_CHARS:
        logger.warning(
            "Skills catalog is %d chars across %d skills; consider trimming descriptions", len(prompt), len(skills)
        )
    return prompt
