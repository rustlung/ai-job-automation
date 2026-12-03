from datetime import date
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.vacancy_analysis import VacancyAnalysisPriority
from app.schemas.application import ApplicationStatus
from app.schemas.web import (
    SortDirection,
    VacancyApplicationStatusFilter,
    VacancyListSort,
    VacancyProcessingFilter,
    VacancyStatusFilter,
    VacancyUserPriorityFilter,
    SearchTrack,
)


class ExportFormat(str, Enum):
    XLSX = "xlsx"
    CSV = "csv"


class ExportPeriod(str, Enum):
    ALL = "all"
    DAYS_7 = "7d"
    DAYS_30 = "30d"
    CUSTOM = "custom"


class VacancyExportFilters(BaseModel):
    """The list filters reused by a full, unpaginated vacancy export."""

    model_config = ConfigDict(extra="forbid")

    date_from: date | None = None
    date_to: date | None = None
    priority: list[VacancyAnalysisPriority] | None = None
    search_track: SearchTrack = SearchTrack.CAREER
    track: str | None = None
    profile_id: str | None = None
    application_status: VacancyApplicationStatusFilter | None = None
    vacancy_status: VacancyStatusFilter | None = None
    user_priority: VacancyUserPriorityFilter | None = None
    processing: VacancyProcessingFilter = VacancyProcessingFilter.WORKING
    run_id: str | None = None
    search: str | None = None
    sort: VacancyListSort = VacancyListSort.FIRST_SEEN
    sort_direction: SortDirection = SortDirection.DESC


class ApplicationExportFilters(BaseModel):
    """The list filters reused by a full, unpaginated application export."""

    model_config = ConfigDict(extra="forbid")

    status: ApplicationStatus | None = None
    date_from: date | None = None
    date_to: date | None = None
    platform: str | None = None
    search: str | None = None

    @model_validator(mode="after")
    def validate_date_range(self) -> "ApplicationExportFilters":
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError("date_from must not be after date_to")
        return self


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: ExportFormat = ExportFormat.XLSX
    period: ExportPeriod = ExportPeriod.ALL
    date_from: date | None = None
    date_to: date | None = None
    columns: list[str] | None = Field(default=None, max_length=32)
    vacancy_filters: VacancyExportFilters | None = None
    application_filters: ApplicationExportFilters | None = None

    @model_validator(mode="after")
    def validate_period(self) -> "ExportRequest":
        if self.period == ExportPeriod.CUSTOM:
            if self.date_from is None or self.date_to is None:
                raise ValueError("custom period requires date_from and date_to")
            if self.date_from > self.date_to:
                raise ValueError("date_from must not be after date_to")
        elif self.date_from is not None or self.date_to is not None:
            raise ValueError("preset periods do not accept custom dates")
        if self.vacancy_filters is not None and self.application_filters is not None:
            raise ValueError("only one export filter set may be provided")
        return self


class ExportColumnRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    label: str
    default_enabled: bool
    category: str
    type: str


class ExportSchemaRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vacancies: list[ExportColumnRead]
    applications: list[ExportColumnRead]
    formats: list[ExportFormat]
    periods: list[ExportPeriod]
