import json
import re
import subprocess
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

import pytest
import yaml
from skill_package import build_package, parse_guide, personalize_guide, skill_files

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def source():
    return (ROOT / "LLM_ECOLEDIRECTE_USAGE.md").read_text(), (
        ROOT / "ecoledirecte/estimated_average.jq"
    ).read_text()


def test_metadata_is_available_before_the_skill_body_is_read(source):
    name, files = skill_files(*source)
    metadata, _ = parse_guide(files["SKILL.md"])
    assert name == metadata["name"] == "ecoledirecte"
    assert 1 <= len(metadata["description"]) <= 200
    assert "demain" in metadata["description"] and "maths" in metadata["description"]


def test_all_linked_resources_are_present_and_resolve_inside_the_package(source):
    _, files = skill_files(*source)
    for relative, text in files.items():
        if not relative.endswith(".md"):
            continue
        for target in re.findall(r"\]\(([^)]+)\)", text):
            if target.startswith(("https://", "http://")):
                continue
            parts = []
            for part in (PurePosixPath(relative).parent / target).parts:
                if part == "..":
                    assert parts, "Reference escapes the package"
                    parts.pop()
                elif part != ".":
                    parts.append(part)
            assert "/".join(parts) in files


def test_filter_is_bundled_and_detailed_instructions_are_loaded_only_as_needed(source):
    _, files = skill_files(*source)
    assert files["scripts/estimated_average.jq"] == source[1]
    assert "```jq" not in files["SKILL.md"]
    assert "```jq" not in files["references/averages.md"]
    assert "references/session-and-errors.md" in files["SKILL.md"]
    assert "-f scripts/estimated_average.jq" in files["references/averages.md"]
    assert len(files["SKILL.md"].encode()) < len(source[0].encode()) / 2


def test_personal_base_url_and_key_are_kept_in_the_entrypoint_without_real_credentials(
    source,
):
    guide = source[0].replace("http://127.0.0.1:8093", "https://school.example")
    guide = guide.replace("URL utilisée dans les exemples :", "Base URL à utiliser :")
    guide = guide.replace(
        "## Connexion et commande type",
        "## Connexion et commande type\n\n```http\nX-API-Key: example-owner-key\n```",
    )
    _, files = skill_files(guide, source[1])
    assert "Base URL à utiliser : `https://school.example`" in files["SKILL.md"]
    assert "X-API-Key: example-owner-key" in files["SKILL.md"]


def test_personal_rebuild_refreshes_rules_and_keeps_its_configured_connection(source):
    configured = (
        "# Instructions personnelles\n\nRéférence version **0.0.0**.\n\n"
        "Base URL à utiliser : `https://school.example/connector`.\n\n"
        "```http\nX-API-Key: example-owner-key\n```\n\n"
        "Exemple de lecture avec contenu des devoirs :\n\nOutdated instructions."
    )
    refreshed = personalize_guide(source[0], configured)
    assert "Outdated instructions." not in refreshed
    assert "http://127.0.0.1:8093" not in refreshed
    assert "<API_KEY>" not in refreshed
    assert "version **0.0.0**" not in refreshed
    assert re.search(r"version \*\*[^*]+\*\*", source[0])[0] in refreshed
    assert "https://school.example/connector/homework" in refreshed
    assert parse_guide(refreshed)[0] == parse_guide(source[0])[0]
    _, files = skill_files(refreshed, source[1])
    assert "X-API-Key: example-owner-key" in files["SKILL.md"]
    assert "professeur indiqué" in files["SKILL.md"]


@pytest.mark.parametrize(
    "url",
    [
        "http://school.example",
        "https://user:password@school.example",
        "https://school.example?api_key=example",
    ],
)
def test_personal_rebuild_rejects_unsafe_connection_urls(source, url):
    configured = (
        f"Base URL à utiliser : `{url}`.\n\n"
        "X-API-Key: example-owner-key\n\n"
        "Exemple de lecture avec contenu des devoirs :\n\nOutdated instructions."
    )
    with pytest.raises(ValueError):
        personalize_guide(source[0], configured)


def test_zip_has_one_skill_folder_and_no_missing_or_extra_files(source, tmp_path):
    folder, archive = build_package(*source, tmp_path)
    _, expected = skill_files(*source)
    with ZipFile(archive) as z:
        assert z.testzip() is None
        assert set(z.namelist()) == {"ecoledirecte/" + path for path in expected}
        for path, content in expected.items():
            assert z.read("ecoledirecte/" + path).decode() == content
            assert (folder / path).read_text() == content
            assert (folder / path).stat().st_mode & 0o777 == 0o600
    assert archive.stat().st_mode & 0o777 == 0o600


def test_packaged_filter_runs_after_extraction_without_repository_access(
    source, tmp_path
):
    _, archive = build_package(*source, tmp_path / "build")
    with ZipFile(archive) as z:
        z.extractall(tmp_path / "isolated")
    working = tmp_path / "isolated/ecoledirecte"
    sample = {
        "ok": True,
        "data": {
            "annee_scolaire": "2026-2027",
            "notes": [
                {
                    "subject_code": "MAT",
                    "period_code": "P1",
                    "grade": "12,5",
                    "out_of": "20",
                    "coef": "1",
                },
                {
                    "subject_code": "MAT",
                    "period_code": "P2",
                    "grade": "17,5",
                    "out_of": "20",
                    "coef": "1",
                },
            ],
        },
    }
    result = subprocess.run(
        [
            "jq",
            "-c",
            "--arg",
            "subject",
            "MAT",
            "--arg",
            "period",
            "",
            "--arg",
            "sub",
            "",
            "-f",
            "scripts/estimated_average.jq",
        ],
        cwd=working,
        input=json.dumps(sample),
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(result.stdout)["data"]["estimated_average"] == 15


@pytest.mark.parametrize(
    "name,description",
    [("../escape", "valid"), ("ecoledirecte", ""), ("ecoledirecte", "a" * 201)],
)
def test_invalid_metadata_is_rejected(name, description):
    guide = (
        "---\n"
        + yaml.safe_dump({"name": name, "description": description})
        + "---\n# Body\n"
    )
    with pytest.raises(ValueError):
        parse_guide(guide)
