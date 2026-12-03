"""One-time pre-Side Work Career backfill; dry-run unless --apply is given."""

import argparse
import json

from sqlalchemy import exists, select, text

from app.database.session import SessionLocal
from app.models.pipeline_run import PipelineRun
from app.models.application import Application
from app.models.vacancy_preliminary_outcome import VacancyPreliminaryOutcome
from app.models.vacancy_analysis import VacancyAnalysis
from app.models.vacancy_user_state import VacancyUserState

CHECKPOINT = "pre_side_work_career_v1"


def _contains_side_work(value) -> bool:
    if isinstance(value, str):
        normalized = value.strip().casefold()
        return normalized == "side_work" or normalized.startswith("side_") or normalized.startswith("test_side_")
    if isinstance(value, dict):
        return any(_contains_side_work(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_side_work(item) for item in value)
    return False


def _assert_no_side_work(session) -> None:
    for snapshot, profiles in session.execute(select(PipelineRun.config_snapshot, PipelineRun.profile_ids)):
        if not isinstance(snapshot, dict) or not isinstance(profiles, list):
            raise ValueError("Invalid run metadata; cannot prove pre-Side Work state")
        if _contains_side_work(snapshot) or _contains_side_work(profiles):
            raise ValueError("Side Work run detected")
        if snapshot.get("search_track") not in (None, "career"):
            raise ValueError("Unknown search track detected")
    for priority, legacy_track, provenance, semantic in session.execute(select(
        VacancyAnalysis.priority, VacancyAnalysis.legacy_search_track,
        VacancyAnalysis.provenance, VacancyAnalysis.semantic_snapshot,
    )):
        if (isinstance(priority, str) and priority.startswith("SP")) or legacy_track == "side_work" or _contains_side_work(provenance) or _contains_side_work(semantic):
            raise ValueError("Side Work analysis detected")
    if session.scalar(select(exists().where(VacancyUserState.side_work_priority.is_not(None)))):
        raise ValueError("Side Work manual priority detected")
    if session.scalar(select(exists().where(Application.search_track == "side_work"))):
        raise ValueError("Side Work application detected")
    if session.scalar(select(exists().where(VacancyPreliminaryOutcome.search_track == "side_work"))):
        raise ValueError("Side Work preliminary outcome detected")


def backfill_pre_side_work(session, *, apply: bool = False) -> dict:
    if session.get_bind().dialect.name != "sqlite":
        raise ValueError("One-time backfill is supported only on SQLite")
    if apply:
        # Acquire the SQLite write lock before reading either guard data or IDs.
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    checkpoint = session.execute(text("SELECT classified_count FROM legacy_analysis_backfill_checkpoints WHERE name=:name"), {"name": CHECKPOINT}).scalar_one_or_none()
    if checkpoint is not None:
        return {"status": "already_completed", "classified_count": checkpoint}
    _assert_no_side_work(session)
    rows = session.execute(
        select(VacancyAnalysis.id, VacancyAnalysis.vacancy_id, VacancyAnalysis.run_id)
        .outerjoin(PipelineRun, VacancyAnalysis.run_id == PipelineRun.run_id)
        .where(VacancyAnalysis.run_id.is_not(None), PipelineRun.id.is_(None), VacancyAnalysis.legacy_search_track.is_(None))
        .order_by(VacancyAnalysis.id)
    ).all()
    items = [{"id": row.id, "vacancy_id": row.vacancy_id, "run_id": row.run_id} for row in rows]
    if not apply:
        return {"status": "dry_run", "eligible_count": len(items)}
    count = apply_manifest(session, items) if items else 0
    if count != len(items):
        raise ValueError("Backfill count mismatch")
    session.execute(text("INSERT INTO legacy_analysis_backfill_checkpoints (name, classified_count) VALUES (:name, :count)"), {"name": CHECKPOINT, "count": count})
    return {"status": "applied", "classified_count": count}


def apply_manifest(session, items: list[dict]) -> int:
    identities: set[tuple[int, int, str]] = set()
    ids: set[int] = set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {"id", "vacancy_id", "run_id"}:
            raise ValueError("Invalid manifest entry")
        analysis_id, vacancy_id, run_id = item["id"], item["vacancy_id"], item["run_id"]
        if type(analysis_id) is not int or analysis_id <= 0 or type(vacancy_id) is not int or vacancy_id <= 0 or not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("Invalid manifest identity")
        if analysis_id in ids:
            raise ValueError("Duplicate manifest analysis ID")
        ids.add(analysis_id)
        identities.add((analysis_id, vacancy_id, run_id))
    if not identities:
        raise ValueError("Manifest must not be empty")
    for analysis_id, vacancy_id, run_id in identities:
        statement = text("""
            UPDATE vacancy_analyses SET legacy_search_track = 'career'
            WHERE id = :analysis_id AND vacancy_id = :vacancy_id AND run_id = :run_id
              AND NOT EXISTS (SELECT 1 FROM pipeline_runs WHERE run_id = :run_id)
              AND (legacy_search_track IS NULL OR legacy_search_track = 'career')
              AND (priority IS NULL OR priority IN ('P1', 'P2', 'P3', 'ALT'))
        """)
        if session.execute(statement, {"analysis_id": analysis_id, "vacancy_id": vacancy_id, "run_id": run_id}).rowcount != 1:
            raise ValueError("Manifest no longer matches an eligible orphan analysis")
    return len(identities)


def main() -> None:
    parser = argparse.ArgumentParser(description="Classify pre-Side Work orphan analyses as Career")
    parser.add_argument("--apply", action="store_true", help="Apply the one-time backfill in one transaction")
    args = parser.parse_args()
    with SessionLocal() as session:
        try:
            result = backfill_pre_side_work(session, apply=args.apply)
            if args.apply:
                session.commit()
            else:
                session.rollback()
        except Exception:
            session.rollback()
            raise SystemExit("Classification failed; no changes committed") from None
    print(json.dumps(result))


if __name__ == "__main__":
    main()
