from datetime import date

import pytest
from grade_data import format_grades


def period(code="P1", parent="ANGLAIS", subject_code="AGL1"):
    return {
        "idPeriode": "id-" + code,
        "codePeriode": code,
        "periode": "Period " + code,
        "cloture": True,
        "annuel": False,
        "dateDebut": "2020-09-01",
        "ensembleMatieres": {
            "moyenneGenerale": "13,25",
            "disciplines": [
                {
                    "codeMatiere": subject_code,
                    "codeSousMatiere": "",
                    "discipline": parent,
                },
                {
                    "codeMatiere": subject_code,
                    "codeSousMatiere": "OR",
                    "discipline": "Oral",
                    "sousMatiere": True,
                },
            ],
        },
    }


def published_data(**data):
    return {
        "parametrage": {
            "affichageMoyenne": True,
            "moyenneGenerale": True,
            "moyenneEleve": True,
            "moyenneEleveDansMoyenne": True,
            "moyenneClasse": True,
            "moyenneUniquementPeriodeCloture": True,
            "moyennePeriodeAnnuelle": True,
            "moyennePeriodeReleve": True,
            "moyenneSur": 20,
        },
        **data,
    }


def note(code="AGL1", sub="OR", label="Oral", **extra):
    return {
        "id": 7,
        "codeMatiere": code,
        "codeSousMatiere": sub,
        "libelleMatiere": label,
        "codePeriode": "P1",
        "valeur": "14,5",
        "noteSur": "20",
        "coef": "2",
        **extra,
    }


def test_official_average_uses_the_actual_general_average_field():
    data = format_grades(published_data(periodes=[period()]), "2026-2027")
    assert data["periodes"][0]["moyenne_eleve"] == "13,25"


def test_missing_average_does_not_become_zero():
    p = period()
    p["ensembleMatieres"]["moyenneGenerale"] = ""
    assert (
        format_grades(published_data(periodes=[p]), "2026-2027")["periodes"][0][
            "moyenne_eleve"
        ]
        is None
    )


def test_official_zero_is_not_discarded():
    p = period()
    p["ensembleMatieres"]["moyenneGenerale"] = 0
    assert (
        format_grades(published_data(periodes=[p]), "2026-2027")["periodes"][0][
            "moyenne_eleve"
        ]
        == 0
    )


def test_language_subsubjects_keep_their_distinct_parent_identity():
    data = format_grades(
        {
            "periodes": [period(), period("P2", "ALLEMAND", "ALL2")],
            "notes": [note(), note("ALL2", codePeriode="P2")],
        },
        "2026-2027",
    )
    english, german = data["notes"]
    assert english["subject"] == german["subject"] == "Oral"
    assert english["parent_subject"] == "ANGLAIS"
    assert german["parent_subject"] == "ALLEMAND"
    assert english["subject_code"] != german["subject_code"]
    assert english["period_code"] == "P1"
    assert english["period_id"] == "id-P1"


def test_physics_specialty_is_not_merged_with_scientific_education():
    data = format_grades(
        {
            "periodes": [period("P1", "ENSEIGN.SCIENTIFIQUE", "G-SCI")],
            "notes": [
                note("G-SCI", "PH", "Physique-Chimie"),
                note("PH-CH", "", "PHYSIQUE-CHIMIE"),
            ],
        },
        "2026-2027",
    )
    science, specialty = data["notes"]
    assert science["parent_subject"] == "ENSEIGN.SCIENTIFIQUE"
    assert specialty["parent_subject"] == "PHYSIQUE-CHIMIE"
    assert science["subject_code"] != specialty["subject_code"]


def test_parent_lookup_prefers_the_notes_own_period():
    p1, p2 = period(), period("P2", "ANGLAIS LV1")
    data = format_grades(
        {"periodes": [p1, p2], "notes": [note(), note(codePeriode="P2")]}, "2026-2027"
    )
    assert [n["parent_subject"] for n in data["notes"]] == ["ANGLAIS", "ANGLAIS LV1"]


def test_parent_does_not_guess_a_language_from_just_oral():
    n = format_grades({"notes": [note()]}, "2026-2027")["notes"][0]
    assert n["parent_subject"] is None
    assert n["subject_code"] == "AGL1"


def test_non_significant_and_non_numeric_grades_are_preserved_for_filtering():
    n = format_grades(
        {"notes": [note(valeur="Abs", nonSignificatif=True)]}, "2026-2027"
    )["notes"][0]
    assert n["non_significant"] is True
    assert n["grade"] == "Abs"
    assert n["coef"] == "2"


@pytest.mark.parametrize(
    "data",
    [
        {"notes": {}},
        {"periodes": [], "notes": [None]},
        {"periodes": [{"ensembleMatieres": [1]}]},
    ],
)
def test_invalid_shapes_do_not_silently_lose_grades(data):
    with pytest.raises((TypeError, ValueError)):
        format_grades(data, "2026-2027")


def test_disabled_general_averages_hide_numeric_dummy_values_including_class_average():
    p = period()
    p["ensembleMatieres"].update(moyenneGenerale="4", moyenneClasse="10")
    data = published_data(periodes=[p])
    data["parametrage"]["moyenneGenerale"] = False
    result = format_grades(data, "2026-2027")["periodes"][0]
    assert result["moyenne_eleve"] is None
    assert result["moyenne_classe"] is None


def test_missing_publication_settings_do_not_make_a_number_official():
    result = format_grades({"periodes": [period()]}, "2026-2027")["periodes"][0]
    assert result["moyenne_eleve"] is None
    assert result["moyenne_classe"] is None


def test_annual_period_is_identified_without_guessing_from_its_name():
    ordinary, annual = period(), period("A999Z")
    annual["annuel"] = True
    result = format_grades({"periodes": [ordinary, annual]}, "2026-2027")["periodes"]
    assert result[0]["is_annual"] is False
    assert result[1]["is_annual"] is True


@pytest.mark.parametrize(
    "flag", ["affichageMoyenne", "moyenneGenerale", "moyennePeriodeReleve"]
)
def test_all_required_general_publication_permissions_are_checked(flag):
    data = published_data(periodes=[period()])
    data["parametrage"][flag] = False
    assert format_grades(data, "2026-2027")["periodes"][0]["moyenne_eleve"] is None


def test_student_and_class_publication_permissions_are_independent():
    p = period()
    p["ensembleMatieres"]["moyenneClasse"] = "12,5"
    data = published_data(periodes=[p])
    data["parametrage"]["moyenneEleve"] = False
    result = format_grades(data, "2026-2027")["periodes"][0]
    assert result["moyenne_eleve"] is None
    assert result["moyenne_classe"] == "12,5"
    data["parametrage"].update(moyenneEleve=True, moyenneClasse=False)
    result = format_grades(data, "2026-2027")["periodes"][0]
    assert result["moyenne_eleve"] == "13,25"
    assert result["moyenne_classe"] is None


def test_unclosed_period_does_not_publish_when_closed_periods_only_is_enabled():
    p = period()
    p["cloture"] = False
    assert (
        format_grades(published_data(periodes=[p]), "2026-2027")["periodes"][0][
            "moyenne_eleve"
        ]
        is None
    )


def test_publication_before_closure_requires_explicit_permission():
    p = period()
    p["cloture"] = False
    data = published_data(periodes=[p])
    data["parametrage"]["moyenneUniquementPeriodeCloture"] = False
    assert format_grades(data, "2026-2027")["periodes"][0]["moyenne_eleve"] == "13,25"


def test_future_period_is_not_published_even_with_a_numeric_value():
    p = period()
    p["dateDebut"] = "2026-11-28"
    assert (
        format_grades(
            published_data(periodes=[p]), "2026-2027", today=date(2026, 11, 15)
        )["periodes"][0]["moyenne_eleve"]
        is None
    )


def test_annual_period_checks_annual_publication_permission():
    p = period()
    p["annuel"] = True
    data = published_data(periodes=[p])
    data["parametrage"]["moyennePeriodeAnnuelle"] = False
    assert format_grades(data, "2026-2027")["periodes"][0]["moyenne_eleve"] is None


def test_post_council_delay_is_respected():
    p = period()
    p.update(dateConseil="2026-11-14", moyNbreJoursApresConseil=3)
    data = published_data(periodes=[p])
    assert (
        format_grades(data, "2026-2027", today=date(2026, 11, 15))["periodes"][0][
            "moyenne_eleve"
        ]
        is None
    )
    assert (
        format_grades(data, "2026-2027", today=date(2026, 11, 17))["periodes"][0][
            "moyenne_eleve"
        ]
        == "13,25"
    )


@pytest.mark.parametrize(
    "value", ["Abs ", "NaN", "Infinity", "", None, True, "-1", "21"]
)
def test_non_numeric_or_out_of_scale_averages_are_not_published(value):
    p = period()
    p["ensembleMatieres"]["moyenneGenerale"] = value
    assert (
        format_grades(published_data(periodes=[p]), "2026-2027")["periodes"][0][
            "moyenne_eleve"
        ]
        is None
    )


def test_archived_blank_subjects_are_null_when_no_reliable_label_exists():
    n = format_grades({"notes": [note("PH-CH", "", "  ")]}, "2025-2026")["notes"][0]
    assert n["subject"] is None and n["parent_subject"] is None
    assert n["subject_code"] == "PH-CH"


def test_blank_subsubject_name_is_recovered_from_the_same_year_curriculum():
    n = format_grades(
        {"periodes": [period()], "notes": [note(label=" ")]}, "2025-2026"
    )["notes"][0]
    assert n["subject"] == "Oral" and n["parent_subject"] == "ANGLAIS"


def test_blank_parent_name_is_recovered_from_another_note_with_the_same_code():
    data = format_grades(
        {"notes": [note("FRANC", "", " Français "), note("FRANC", "", "")]}, "2025-2026"
    )
    assert data["notes"][1]["subject"] == "Français"
    assert data["notes"][1]["parent_subject"] == "Français"
