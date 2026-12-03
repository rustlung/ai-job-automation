"""Read-only aggregate counts for analyses without a persisted PipelineRun."""

import json

from app.database.session import SessionLocal
from app.repositories.vacancy_analysis import VacancyAnalysisRepository


def main() -> None:
    with SessionLocal() as session:
        print(json.dumps(VacancyAnalysisRepository(session).count_analyses_without_pipeline_run(), sort_keys=True))


if __name__ == "__main__":
    main()
