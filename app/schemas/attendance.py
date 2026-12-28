from datetime import date, datetime, timezone

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from app.models import ATTENDANCE_TYPES


class CheckInBody(BaseModel):
    type: str

    @field_validator("type")
    @classmethod
    def _valid(cls, v: str) -> str:
        if v not in ATTENDANCE_TYPES:
            raise ValueError(f"type must be one of {ATTENDANCE_TYPES}")
        return v


class AttendanceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    date: date
    office_check_in: datetime | None
    departure: datetime | None
    return_to_office: datetime | None
    final_check_out: datetime | None
    # Display name of user_id (filled by the attendance endpoints; null elsewhere).
    user_name: str | None = None
    # Minutes from office_check_in to final_check_out; null until both are recorded.
    working_minutes: int | None = None

    @model_validator(mode="after")
    def _working_minutes(self) -> "AttendanceOut":
        if self.office_check_in is not None and self.final_check_out is not None:
            start, end = self.office_check_in, self.final_check_out
            start = start if start.tzinfo else start.replace(tzinfo=timezone.utc)
            end = end if end.tzinfo else end.replace(tzinfo=timezone.utc)
            self.working_minutes = max(int((end - start).total_seconds() // 60), 0)
        else:
            self.working_minutes = None
        return self


_CHECKPOINTS = ("office_check_in", "departure", "return_to_office", "final_check_out")


class AttendanceCorrection(BaseModel):
    """Admin correction of a day's checkpoints. Only the fields you send change; send
    null to clear one."""

    office_check_in: datetime | None = None
    departure: datetime | None = None
    return_to_office: datetime | None = None
    final_check_out: datetime | None = None


class AttendanceAdminCreate(AttendanceCorrection):
    """Admin: record a day a staff member missed (one row per user per day)."""

    user_id: str
    date: date


class AttendanceSummaryStaff(BaseModel):
    """One staff member in the summary lists. `login` / `logout` are the day's
    office_check_in / final_check_out (null when not recorded)."""

    id: str
    name: str
    employee_id: str | None = None
    login: datetime | None = None
    logout: datetime | None = None


class AttendanceSummaryOut(BaseModel):
    """GET /attendance/summary: one day's attendance across the firm's active staff.

    total_staff counts active accounts of the firm, excluding admins (the Company
    Admin). attended = distinct counted staff with a login (office check-in) that
    day; not_attended = total_staff - attended; attendance_percentage =
    attended / total_staff * 100 rounded to 2 decimals (0 when total_staff is 0)."""

    date: date
    total_staff: int
    attended: int
    not_attended: int
    attendance_percentage: float
    attended_staff: list[AttendanceSummaryStaff] = []
    not_attended_staff: list[AttendanceSummaryStaff] = []
