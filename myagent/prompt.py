"""System prompt：身份 + 规则 + 环境 + 项目说明（AGENTS.md）+ skills 目录。coding sub-agent 用这一份。"""
import os
import platform
from datetime import date
from pathlib import Path

RULES = [
    "Read a file before editing it. Prefer edit_file for existing files; use write_file only for new files or full rewrites.",
    "After changing code, run the relevant tests or commands to verify the change.",
    "If a tool call fails, read the error and change your approach instead of repeating the same call.",
    "Keep responses concise and show file paths clearly.",
]


def find_agents_md(cwd: Path) -> list[Path]:
    """从根目录到 cwd，越具体的越靠后（后出现的优先级更高）。"""
    found = [d / "AGENTS.md" for d in [cwd, *cwd.parents] if (d / "AGENTS.md").is_file()]
    return list(reversed(found))


def load_skills(cwd: Path) -> list[dict]:
    """skills/<name>/SKILL.md，frontmatter 里有 name 和 description。只把目录放进 prompt，正文按需读取。"""
    skills = []
    for f in sorted((cwd / ".myagent" / "skills").glob("*/SKILL.md")):
        meta = {}
        lines = f.read_text(encoding="utf-8").splitlines()
        if lines and lines[0] == "---":
            for line in lines[1:]:
                if line == "---":
                    break
                key, _, value = line.partition(":")
                meta[key.strip()] = value.strip()
        skills.append({"name": meta.get("name", f.parent.name),
                       "description": meta.get("description", ""),
                       "path": f.relative_to(cwd).as_posix()})
    return skills


def environment_section(cwd: Path | None = None) -> str:
    shell = "PowerShell" if os.name == "nt" else "bash"
    lines = [f"cwd: {cwd.as_posix()}"] if cwd else []
    lines += [f"os: {platform.system()} {platform.release()}", f"shell: {shell}", f"date: {date.today()}"]
    return "<environment>\n" + "\n".join(lines) + "\n</environment>"


def build_system_prompt(cwd: Path, skills: list[dict] = (), environment: str = "") -> str:
    """environment：命令不在这台电脑上跑时（沙箱，D98），换成那边的情况。"""
    sections = [
        "You are MyAgent, a coding agent working in the user's repository. "
        "You read files, edit code and run commands through tools.",
        "<rules>\n" + "\n".join(f"- {r}" for r in RULES) + "\n</rules>",
        environment or environment_section(cwd),
    ]
    for path in find_agents_md(cwd):
        sections.append(f'<project_instructions path="{path.as_posix()}">\n'
                        f'{path.read_text(encoding="utf-8")}\n</project_instructions>')
    if skills:
        listing = "\n".join(f"- {s['name']}: {s['description']} (file: {s['path']})" for s in skills)
        sections.append("<skills>\nWhen a task matches a skill, read its file with read_file "
                        f"before starting.\n{listing}\n</skills>")
    return "\n\n".join(sections)