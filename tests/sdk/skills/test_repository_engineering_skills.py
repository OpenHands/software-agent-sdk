from pathlib import Path

from openhands.sdk.skills import load_project_skills


EXPECTED_SKILLS = {
    "engineering-guidelines",
    "technical-proposal",
    "implementation",
    "review-and-verification",
}


def test_repository_engineering_skills_are_discoverable() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    skills = {skill.name: skill for skill in load_project_skills(repo_root)}

    assert EXPECTED_SKILLS <= skills.keys()
    for name in EXPECTED_SKILLS:
        skill = skills[name]
        assert skill.is_agentskills_format
        assert skill.description
        assert skill.content.strip()
