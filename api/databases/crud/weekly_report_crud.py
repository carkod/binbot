from datetime import date

from sqlmodel import Session, col, select

from api.charts.models import WeeklyReport
from api.databases.tables.weekly_report_table import WeeklyReportTable
from api.databases.utils import get_db_session
from api.tools.utils import utc_now


class WeeklyReportCrud:
    """
    CRUD operations for `weekly_report_table`: one research report per
    report date, posted by the scheduled weekly report job.
    """

    def __init__(self, session: Session | None = None):
        self._external_session = session

    def save_report(self, report: WeeklyReport) -> WeeklyReportTable:
        """
        Store the report for its `report_date`. A second POST for the same date
        replaces the stored report, so the scheduled job can retry or correct it.
        """
        values = report.model_dump(mode="json")
        values["report_date"] = report.report_date
        with get_db_session(self._external_session) as session:
            row = session.exec(
                select(WeeklyReportTable).where(
                    WeeklyReportTable.report_date == report.report_date
                )
            ).first()
            if row is None:
                row = WeeklyReportTable(**values)
            else:
                for field, value in values.items():
                    setattr(row, field, value)
                row.updated_at = utc_now()
            session.add(row)
            session.flush()
            saved = WeeklyReportTable(**row.model_dump())
            if self._external_session is not None:
                session.commit()
        return saved

    def get_report(self, report_date: date | None = None) -> WeeklyReportTable | None:
        """The report for `report_date`, or the most recent one when omitted."""
        statement = select(WeeklyReportTable)
        if report_date is None:
            statement = statement.order_by(col(WeeklyReportTable.report_date).desc())
        else:
            statement = statement.where(WeeklyReportTable.report_date == report_date)
        with get_db_session(self._external_session) as session:
            row = session.exec(statement.limit(1)).first()
            return None if row is None else WeeklyReportTable(**row.model_dump())
