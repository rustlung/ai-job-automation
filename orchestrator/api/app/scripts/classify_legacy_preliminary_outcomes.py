"""One-time pre-Side Work preliminary classification; dry-run by default."""
import argparse
import json

from sqlalchemy import select, text

from app.database.session import SessionLocal
from app.models.vacancy_preliminary_outcome import VacancyPreliminaryOutcome
from app.scripts.classify_legacy_analyses import _assert_no_side_work

CHECKPOINT = "pre_side_work_preliminary_v1"


def backfill_preliminary(session, *, apply: bool = False) -> dict:
    if session.get_bind().dialect.name != "sqlite":
        raise ValueError("SQLite is required")
    if apply:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    checkpoint = session.execute(text("SELECT classified_count FROM legacy_analysis_backfill_checkpoints WHERE name=:name"), {"name": CHECKPOINT}).scalar_one_or_none()
    if checkpoint is not None:
        return {"status": "already_completed", "classified_count": checkpoint}
    _assert_no_side_work(session)
    if session.scalar(select(VacancyPreliminaryOutcome.id).where(VacancyPreliminaryOutcome.search_track == "side_work").limit(1)) is not None:
        raise ValueError("Side Work preliminary outcome detected")
    ids = list(session.scalars(select(VacancyPreliminaryOutcome.id).where(VacancyPreliminaryOutcome.search_track.is_(None)).order_by(VacancyPreliminaryOutcome.id)))
    if not apply:
        return {"status": "dry_run", "eligible_count": len(ids)}
    count = 0
    for outcome_id in ids:
        count += session.execute(text("UPDATE vacancy_preliminary_outcomes SET search_track='career' WHERE id=:id AND search_track IS NULL"), {"id": outcome_id}).rowcount
    if count != len(ids):
        raise ValueError("Backfill count mismatch")
    session.execute(text("INSERT INTO legacy_analysis_backfill_checkpoints (name, classified_count) VALUES (:name, :count)"), {"name": CHECKPOINT, "count": count})
    return {"status": "applied", "classified_count": count}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    with SessionLocal() as session:
        try:
            result = backfill_preliminary(session, apply=args.apply)
            session.commit() if args.apply else session.rollback()
        except Exception:
            session.rollback()
            raise SystemExit("Classification failed; no changes committed") from None
    print(json.dumps(result))


if __name__ == "__main__":
    main()
