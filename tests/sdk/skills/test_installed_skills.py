"""Tests for installed skills management.

These tests verify the public API in ``openhands.sdk.skills.installed``
delegates correctly to ``InstallationManager``.  Internal metadata and
sync logic is already covered by ``tests/sdk/extensions/installation/``.
"""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from openhands.sdk.extensions.installation import (
    InstallationMetadata,
    metadata as metadata_module,
)
from openhands.sdk.marketplace import Marketplace, MarketplaceRegistration
from openhands.sdk.skills import (
    Skill,
    disable_skill,
    enable_skill,
    get_installed_skill,
    get_installed_skills_dir,
    install_skill,
    install_skills_from_marketplace,
    list_installed_skills,
    load_installed_skills,
    load_marketplace_standalone_skills,
    uninstall_skill,
    update_skill,
)
from openhands.sdk.skills.exceptions import SkillValidationError


def _create_skill_dir(
    base_dir: Path,
    dir_name: str,
    *,
    description: str = "A test skill",
) -> Path:
    skill_dir = base_dir / dir_name
    skill_dir.mkdir(parents=True)
    skill_md = f"---\nname: {dir_name}\ndescription: {description}\n---\n# {dir_name}\n"
    (skill_dir / "SKILL.md").write_text(skill_md)
    return skill_dir


@pytest.fixture
def installed_dir(tmp_path: Path) -> Path:
    installed = tmp_path / "installed"
    installed.mkdir(parents=True)
    return installed


@pytest.fixture
def sample_skill_dir(tmp_path: Path) -> Path:
    return _create_skill_dir(tmp_path, "sample-skill")


# ============================================================================
# Public API smoke tests
# ============================================================================


def test_get_installed_skills_dir_returns_default_path() -> None:
    path = get_installed_skills_dir()
    assert ".openhands" in str(path)
    assert "skills" in str(path)
    assert "installed" in str(path)


def test_install_from_local_path(sample_skill_dir: Path, installed_dir: Path) -> None:
    info = install_skill(source=str(sample_skill_dir), installed_dir=installed_dir)

    assert info.name == "sample-skill"
    assert info.source == str(sample_skill_dir)
    assert info.description == "A test skill"
    assert (installed_dir / "sample-skill" / "SKILL.md").exists()


@pytest.mark.parametrize(
    "source,repo_path,name",
    [
        ("github:skill-tests/extensions/skills/sample-skill/", None, "sample-skill"),
        ("github:skill-tests/extensions", "skills/sample-skill", "sample-skill"),
        ("github:skill-tests/extensions", None, "extensions"),
    ],
)
def test_install_and_update_github_skill(
    tmp_path: Path,
    installed_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    repo_path: str | None,
    name: str,
) -> None:
    repo = _create_skill_dir(tmp_path, "extensions")
    nested = _create_skill_dir(repo / "skills", "sample-skill")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "initial skills"], check=True)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{repo.as_uri()}.insteadOf")
    monkeypatch.setenv(
        "GIT_CONFIG_VALUE_0", "https://github.com/skill-tests/extensions.git"
    )
    monkeypatch.setattr(
        "openhands.sdk.extensions.installation.manager.DEFAULT_CACHE_DIR",
        tmp_path / "cache",
    )

    info = install_skill(source, repo_path=repo_path, installed_dir=installed_dir)

    assert info.name == name
    assert info.source == source
    assert info.repo_path == repo_path
    assert (installed_dir / name / "SKILL.md").exists()
    disable_skill(name, installed_dir=installed_dir)
    for skill_dir in (repo, nested):
        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text(skill_md.read_text().replace("A test skill", "Updated"))
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "update skills"], check=True)

    updated = update_skill(name, installed_dir=installed_dir)

    assert updated is not None
    assert updated.name == name
    assert updated.description == "Updated"
    assert updated.source == source
    assert updated.repo_path == repo_path
    assert updated.resolved_ref != info.resolved_ref
    assert updated.enabled is False
    assert "Updated" in (installed_dir / name / "SKILL.md").read_text()
    assert [skill.name for skill in list_installed_skills(installed_dir)] == [name]


def test_install_already_exists_raises_error(
    sample_skill_dir: Path, installed_dir: Path
) -> None:
    install_skill(source=str(sample_skill_dir), installed_dir=installed_dir)
    with pytest.raises(FileExistsError, match="already installed"):
        install_skill(source=str(sample_skill_dir), installed_dir=installed_dir)


def test_install_malformed_frontmatter_raises_validation_error(
    tmp_path: Path, installed_dir: Path
) -> None:
    skill_dir = tmp_path / "bad-yaml"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: bad-yaml\ndescription: [unclosed\n---\nBody\n"
    )

    with pytest.raises(SkillValidationError, match="frontmatter"):
        install_skill(source=str(skill_dir), installed_dir=installed_dir)
    assert not (installed_dir / "bad-yaml").exists()


def test_install_with_force_overwrites(
    sample_skill_dir: Path, installed_dir: Path
) -> None:
    install_skill(source=str(sample_skill_dir), installed_dir=installed_dir)
    marker = installed_dir / "sample-skill" / "marker.txt"
    marker.write_text("original")

    install_skill(
        source=str(sample_skill_dir),
        installed_dir=installed_dir,
        force=True,
    )
    assert not marker.exists()


def test_uninstall_existing_skill(sample_skill_dir: Path, installed_dir: Path) -> None:
    install_skill(source=str(sample_skill_dir), installed_dir=installed_dir)
    assert uninstall_skill("sample-skill", installed_dir=installed_dir)
    assert not (installed_dir / "sample-skill").exists()


def test_list_installed_skills(sample_skill_dir: Path, installed_dir: Path) -> None:
    install_skill(source=str(sample_skill_dir), installed_dir=installed_dir)
    skills = list_installed_skills(installed_dir=installed_dir)
    assert len(skills) == 1
    assert skills[0].name == "sample-skill"


def test_load_installed_skills(sample_skill_dir: Path, installed_dir: Path) -> None:
    install_skill(source=str(sample_skill_dir), installed_dir=installed_dir)
    skills = load_installed_skills(installed_dir=installed_dir)
    assert len(skills) == 1
    assert isinstance(skills[0], Skill)
    assert skills[0].name == "sample-skill"


def test_load_installed_skills_skips_skill_that_fails_to_load(
    sample_skill_dir: Path, installed_dir: Path, tmp_path: Path
) -> None:
    broken_skill_dir = _create_skill_dir(tmp_path, "broken-skill")
    install_skill(source=str(broken_skill_dir), installed_dir=installed_dir)
    install_skill(source=str(sample_skill_dir), installed_dir=installed_dir)
    (installed_dir / "broken-skill" / "SKILL.md").write_text(
        "---\nname: broken-skill\ndescription: [unclosed\n---\nBody\n"
    )

    skills = load_installed_skills(installed_dir=installed_dir)

    assert [skill.name for skill in skills] == ["sample-skill"]


def test_load_installed_skills_does_not_wait_for_the_skills_lock(
    sample_skill_dir: Path, installed_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``POST /api/skills`` loads installed skills while an install or toggle
    may hold the lock."""
    install_skill(source=str(sample_skill_dir), installed_dir=installed_dir)
    monkeypatch.setattr(metadata_module, "_LOCK_TIMEOUT_SECONDS", 0.2)

    with InstallationMetadata.open(installed_dir):
        with ThreadPoolExecutor(max_workers=1) as pool:
            skills = pool.submit(load_installed_skills, installed_dir).result(10)

    assert [skill.name for skill in skills] == ["sample-skill"]


def test_disable_skill_filters_load(
    sample_skill_dir: Path, installed_dir: Path
) -> None:
    install_skill(source=str(sample_skill_dir), installed_dir=installed_dir)
    assert disable_skill("sample-skill", installed_dir=installed_dir)

    assert load_installed_skills(installed_dir=installed_dir) == []
    info = get_installed_skill("sample-skill", installed_dir=installed_dir)
    assert info is not None
    assert info.enabled is False


def test_enable_skill_restores_load(
    sample_skill_dir: Path, installed_dir: Path
) -> None:
    install_skill(source=str(sample_skill_dir), installed_dir=installed_dir)
    disable_skill("sample-skill", installed_dir=installed_dir)
    assert enable_skill("sample-skill", installed_dir=installed_dir)

    skills = load_installed_skills(installed_dir=installed_dir)
    assert len(skills) == 1
    assert skills[0].name == "sample-skill"


def test_get_installed_skill(sample_skill_dir: Path, installed_dir: Path) -> None:
    install_skill(source=str(sample_skill_dir), installed_dir=installed_dir)
    info = get_installed_skill("sample-skill", installed_dir=installed_dir)
    assert info is not None
    assert info.name == "sample-skill"


def test_get_nonexistent_skill(installed_dir: Path) -> None:
    assert get_installed_skill("nonexistent", installed_dir=installed_dir) is None


def test_update_skill_reinstalls_from_source(
    sample_skill_dir: Path, installed_dir: Path
) -> None:
    install_skill(source=str(sample_skill_dir), installed_dir=installed_dir)
    disable_skill("sample-skill", installed_dir=installed_dir)

    (sample_skill_dir / "SKILL.md").write_text(
        "---\nname: sample-skill\ndescription: Updated description\n"
        "---\n# sample-skill\n"
    )

    info = update_skill("sample-skill", installed_dir=installed_dir)
    assert info is not None
    assert info.description == "Updated description"
    assert info.enabled is False
    content = (installed_dir / "sample-skill" / "SKILL.md").read_text()
    assert "Updated description" in content


def test_update_nonexistent_skill(installed_dir: Path) -> None:
    assert update_skill("nonexistent", installed_dir=installed_dir) is None


# ============================================================================
# Marketplace tests
# ============================================================================


def _create_marketplace(
    base_dir: Path,
    skills: list[dict[str, str]],
    plugins: list[dict[str, str]] | None = None,
) -> Path:
    marketplace_dir = base_dir / "marketplace"
    marketplace_dir.mkdir(parents=True)
    plugin_dir = marketplace_dir / ".plugin"
    plugin_dir.mkdir()
    manifest = {
        "name": "test-marketplace",
        "owner": {"name": "Test"},
        "skills": skills,
        "plugins": plugins or [],
    }
    (plugin_dir / "marketplace.json").write_text(json.dumps(manifest))
    return marketplace_dir


class TestInstallSkillsFromMarketplace:
    def test_install_local_skills(self, tmp_path: Path) -> None:
        marketplace_dir = _create_marketplace(
            tmp_path,
            skills=[{"name": "my-skill", "source": "./skills/my-skill"}],
        )
        skill_dir = marketplace_dir / "skills" / "my-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: my-skill\ndescription: Test\n---\n# my-skill"
        )
        installed_dir = tmp_path / "installed"
        installed_dir.mkdir()

        installed = install_skills_from_marketplace(
            marketplace_dir, installed_dir=installed_dir
        )
        assert len(installed) == 1
        assert installed[0].name == "my-skill"

    def test_install_skills_force_overwrite(self, tmp_path: Path) -> None:
        marketplace_dir = _create_marketplace(
            tmp_path,
            skills=[{"name": "my-skill", "source": "./skills/my-skill"}],
        )
        skill_dir = marketplace_dir / "skills" / "my-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: my-skill\ndescription: Original\n---\n# my-skill"
        )
        installed_dir = tmp_path / "installed"
        installed_dir.mkdir()

        install_skills_from_marketplace(marketplace_dir, installed_dir=installed_dir)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: my-skill\ndescription: Updated\n---\n# my-skill"
        )

        # Without force — already exists
        installed = install_skills_from_marketplace(
            marketplace_dir, installed_dir=installed_dir, force=False
        )
        assert len(installed) == 0

        # With force — overwrites
        installed = install_skills_from_marketplace(
            marketplace_dir, installed_dir=installed_dir, force=True
        )
        assert len(installed) == 1
        content = (installed_dir / "my-skill" / "SKILL.md").read_text()
        assert "Updated" in content

    def test_install_handles_missing_skill_source(self, tmp_path: Path) -> None:
        marketplace_dir = _create_marketplace(
            tmp_path,
            skills=[{"name": "missing", "source": "./does-not-exist"}],
        )
        installed_dir = tmp_path / "installed"
        installed_dir.mkdir()

        installed = install_skills_from_marketplace(
            marketplace_dir, installed_dir=installed_dir
        )
        assert len(installed) == 0

    def test_install_skills_from_plugin_directories(self, tmp_path: Path) -> None:
        marketplace_dir = _create_marketplace(
            tmp_path,
            skills=[],
            plugins=[{"name": "my-plugin", "source": "./plugins/my-plugin"}],
        )
        plugin_dir = marketplace_dir / "plugins" / "my-plugin"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text('{"name": "my-plugin"}')

        skill_dir = plugin_dir / "skills" / "plugin-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: plugin-skill\ndescription: From plugin\n---\n# plugin-skill"
        )
        installed_dir = tmp_path / "installed"
        installed_dir.mkdir()

        installed = install_skills_from_marketplace(
            marketplace_dir, installed_dir=installed_dir
        )
        assert len(installed) == 1
        assert installed[0].name == "plugin-skill"

    def test_install_both_standalone_and_plugin_skills(self, tmp_path: Path) -> None:
        marketplace_dir = _create_marketplace(
            tmp_path,
            skills=[{"name": "standalone", "source": "./skills/standalone"}],
            plugins=[{"name": "my-plugin", "source": "./plugins/my-plugin"}],
        )
        standalone_dir = marketplace_dir / "skills" / "standalone"
        standalone_dir.mkdir(parents=True)
        (standalone_dir / "SKILL.md").write_text(
            "---\nname: standalone\ndescription: Standalone\n---\n# standalone"
        )

        plugin_dir = marketplace_dir / "plugins" / "my-plugin"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text('{"name": "my-plugin"}')

        plugin_skill_dir = plugin_dir / "skills" / "from-plugin"
        plugin_skill_dir.mkdir(parents=True)
        (plugin_skill_dir / "SKILL.md").write_text(
            "---\nname: from-plugin\ndescription: From plugin\n---\n# from-plugin"
        )
        installed_dir = tmp_path / "installed"
        installed_dir.mkdir()

        installed = install_skills_from_marketplace(
            marketplace_dir, installed_dir=installed_dir
        )
        names = {s.name for s in installed}
        assert names == {"standalone", "from-plugin"}


class TestLoadMarketplaceStandaloneSkills:
    """The shared helper used by both marketplace auto-load paths."""

    @staticmethod
    def _marketplace(tmp_path: Path) -> Path:
        marketplace_dir = _create_marketplace(
            tmp_path,
            skills=[
                {"name": "greet", "source": "./skills/greet"},
                {"name": "commit", "source": "./skills/commit"},
            ],
        )
        for name in ("greet", "commit"):
            skill_dir = marketplace_dir / "skills" / name
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: {name}\n---\n# {name}"
            )
        return marketplace_dir

    def test_loads_all_when_auto_load_true(self, tmp_path: Path) -> None:
        d = self._marketplace(tmp_path)
        skills = load_marketplace_standalone_skills(
            Marketplace.load(d),
            d,
            MarketplaceRegistration(name="m", source=str(d), auto_load=True),
        )
        assert {s.name for s in skills} == {"greet", "commit"}

    def test_selects_listed_names(self, tmp_path: Path) -> None:
        d = self._marketplace(tmp_path)
        skills = load_marketplace_standalone_skills(
            Marketplace.load(d),
            d,
            MarketplaceRegistration(name="m", source=str(d), auto_load=["greet"]),
        )
        assert [s.name for s in skills] == ["greet"]

    def test_empty_when_not_auto_load(self, tmp_path: Path) -> None:
        d = self._marketplace(tmp_path)
        skills = load_marketplace_standalone_skills(
            Marketplace.load(d),
            d,
            MarketplaceRegistration(name="m", source=str(d)),
        )
        assert skills == []

    def test_missing_skill_md_is_skipped_not_raised(self, tmp_path: Path) -> None:
        # Skill entry points at a dir with no SKILL.md -> warn-and-skip.
        d = _create_marketplace(
            tmp_path, skills=[{"name": "broken", "source": "./skills/broken"}]
        )
        (d / "skills" / "broken").mkdir(parents=True)
        skills = load_marketplace_standalone_skills(
            Marketplace.load(d),
            d,
            MarketplaceRegistration(name="m", source=str(d), auto_load=True),
        )
        assert skills == []
