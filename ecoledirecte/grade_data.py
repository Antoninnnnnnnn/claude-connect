"""Preserve EcoleDirecte subject and period identities when formatting grades."""

from datetime import date as Date
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo


def clean_label(value) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def number(value) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = Decimal(str(value).strip().replace(",", "."))
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def _date(value) -> Date | None:
    try:
        return Date.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def general_averages_allowed(params: dict, period: dict, today: Date) -> bool:
    # Disabled fields may still contain numerical dummy values upstream. The
    # existence or plausibility of a number does not establish publication.
    if (
        params.get("affichageMoyenne") is not True
        or params.get("moyenneGenerale") is not True
    ):
        return False
    if (
        params.get("moyenneUniquementPeriodeCloture") is not False
        and period.get("cloture") is not True
    ):
        return False
    publication = (
        "moyennePeriodeAnnuelle"
        if period.get("annuel") is True
        else "moyennePeriodeReleve"
    )
    if params.get(publication) is not True:
        return False
    start = _date(period.get("dateDebut"))
    if start is not None and start > today:
        return False
    delay = number(period.get("moyNbreJoursApresConseil"))
    if delay is not None and delay > 0:
        council = _date(period.get("dateConseil"))
        if council is None:
            return False
        try:
            available_on = council + timedelta(days=float(delay))
        except OverflowError:
            return False
        if today < available_on:
            return False
    return True


def published_average(value, scale) -> str | int | float | None:
    parsed, maximum = number(value), number(scale)
    if parsed is None or maximum is None or maximum <= 0 or not 0 <= parsed <= maximum:
        return None
    return value.strip() if isinstance(value, str) else value


def unique_label(catalog: dict, key) -> str | None:
    candidates = catalog.get(key, set())
    return next(iter(candidates)) if len(candidates) == 1 else None


def records(value) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(x, dict) for x in value):
        raise ValueError("Invalid grade list")
    return value


def format_grades(data: dict, school_year: str, *, today: Date | None = None) -> dict:
    today = today or datetime.now(ZoneInfo("Europe/Paris")).date()
    params = data.get("parametrage") or {}
    if not isinstance(params, dict):
        raise TypeError("Invalid publication settings")
    periods = []
    period_lookup = {}
    global_parents: dict[str, set[str]] = {}
    global_subjects: dict[tuple, set[str]] = {}
    raw_notes = records(data.get("notes"))
    for note in raw_notes:
        code = clean_label(note.get("codeMatiere"))
        sub_code = clean_label(note.get("codeSousMatiere"))
        label = clean_label(note.get("libelleMatiere"))
        if code and label:
            global_subjects.setdefault((code, sub_code), set()).add(label)
            if sub_code is None:
                global_parents.setdefault(code, set()).add(label)
    for period in records(data.get("periodes")):
        ensemble = period.get("ensembleMatieres") or {}
        if not isinstance(ensemble, dict):
            raise TypeError("Invalid period summary")
        parents = {}
        subjects = {}
        for discipline in records(ensemble.get("disciplines")):
            code = clean_label(discipline.get("codeMatiere"))
            sub_code = clean_label(discipline.get("codeSousMatiere"))
            label = clean_label(discipline.get("discipline"))
            if code and label and not discipline.get("groupeMatiere"):
                subjects[(code, sub_code)] = label
                global_subjects.setdefault((code, sub_code), set()).add(label)
            if (
                code
                and label
                and not sub_code
                and not discipline.get("sousMatiere")
                and not discipline.get("groupeMatiere")
            ):
                parents[code] = label
                global_parents.setdefault(code, set()).add(label)
        allowed = general_averages_allowed(params, period, today)
        student_average = None
        class_average = None
        if allowed:
            scale = params.get("moyenneSur")
            if (
                params.get("moyenneEleve") is True
                and params.get("moyenneEleveDansMoyenne") is True
            ):
                student_average = next(
                    (
                        checked
                        for key in ("moyenneGenerale", "moyenneEleve")
                        if (checked := published_average(ensemble.get(key), scale))
                        is not None
                    ),
                    None,
                )
            if params.get("moyenneClasse") is True:
                class_average = published_average(ensemble.get("moyenneClasse"), scale)
        entry = {
            "id": period.get("idPeriode"),
            "code": period.get("codePeriode"),
            "nom": period.get("periode"),
            "is_annual": period.get("annuel")
            if isinstance(period.get("annuel"), bool)
            else None,
            "start_date": period.get("dateDebut"),
            "end_date": period.get("dateFin"),
            "moyenne_eleve": student_average,
            "moyenne_classe": class_average,
        }
        periods.append(entry)
        for alias in (entry["id"], entry["code"]):
            if alias not in (None, ""):
                period_lookup[str(alias)] = (entry, parents, subjects)

    grades = []
    for note in raw_notes:
        subject_code = clean_label(note.get("codeMatiere"))
        sub_code = clean_label(note.get("codeSousMatiere"))
        period_code = note.get("codePeriode") or None
        period, parents, subjects = period_lookup.get(str(period_code), ({}, {}, {}))
        subject = clean_label(note.get("libelleMatiere"))
        if subject is None:
            subject = subjects.get((subject_code, sub_code)) or unique_label(
                global_subjects, (subject_code, sub_code)
            )
        parent = parents.get(subject_code)
        if parent is None:
            parent = unique_label(global_parents, subject_code)
            if parent is None and not sub_code:
                parent = subject
        grades.append(
            {
                "id": note.get("id"),
                "date": note.get("date"),
                "subject": subject,
                "subject_code": subject_code,
                "parent_subject": parent,
                "sub_subject_code": sub_code,
                "period_code": period_code,
                "period_id": period.get("id"),
                "non_significant": bool(note.get("nonSignificatif", False)),
                "name": note.get("devoir"),
                "grade": note.get("valeur"),
                "out_of": note.get("noteSur"),
                "coef": note.get("coef"),
                "class_avg": note.get("moyenneClasse"),
            }
        )
    return {"annee_scolaire": school_year, "periodes": periods, "notes": grades}
