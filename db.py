"""資料庫：用 SQLite 存使用者、藥物、服藥時間與服藥紀錄。
整個資料庫就是專案資料夾裡的 medmate.db 一個檔案（已被 .gitignore 排除）。
"""
from datetime import date, datetime

from sqlalchemy import (
    Boolean, Date, DateTime, Float, ForeignKey, Integer, String, create_engine, select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship

engine = create_engine("sqlite:///medmate.db")


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    line_user_id: Mapped[str] = mapped_column(String, unique=True)
    permission_level: Mapped[int] = mapped_column(Integer, default=0)  # 0~3，對應 L0~L3
    consent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    medications: Mapped[list["Medication"]] = relationship(back_populates="user")


class Medication(Base):
    __tablename__ = "medications"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String)
    dose_amount: Mapped[float] = mapped_column(Float)
    dose_unit: Mapped[str] = mapped_column(String)          # 顆、錠、包、毫升…
    kind: Mapped[str] = mapped_column(String, default="drug")  # drug 藥物 / supplement 保健品
    remaining: Mapped[int | None] = mapped_column(Integer, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    user: Mapped[User] = relationship(back_populates="medications")
    schedules: Mapped[list["Schedule"]] = relationship(back_populates="medication")


class Schedule(Base):
    __tablename__ = "schedules"
    id: Mapped[int] = mapped_column(primary_key=True)
    medication_id: Mapped[int] = mapped_column(ForeignKey("medications.id"))
    time_of_day: Mapped[str] = mapped_column(String)        # "08:00"
    repeat: Mapped[str] = mapped_column(String, default="daily")  # daily 每天 / once 只有一次
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    medication: Mapped[Medication] = relationship(back_populates="schedules")


class DoseLog(Base):
    """每一次「該吃藥」的紀錄。下一步做提醒時才會開始寫入。"""
    __tablename__ = "dose_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_id: Mapped[int] = mapped_column(ForeignKey("schedules.id"))
    due_at: Mapped[datetime] = mapped_column(DateTime)
    taken_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String, default="pending")  # pending/taken/missed/unconfirmed
    method: Mapped[str | None] = mapped_column(String, nullable=True)  # reply/photo/camera/pillbox
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    remind_count: Mapped[int] = mapped_column(Integer, default=0)


def init_db():
    Base.metadata.create_all(engine)


def get_or_create_user(session: Session, line_user_id: str) -> User:
    user = session.scalar(select(User).where(User.line_user_id == line_user_id))
    if user is None:
        user = User(line_user_id=line_user_id)
        session.add(user)
        session.flush()
    return user


def save_medication(line_user_id: str, draft: dict) -> Medication:
    """把確認過的草稿存成一筆藥物，以及每個服藥時間一筆 Schedule。"""
    with Session(engine) as session:
        user = get_or_create_user(session, line_user_id)
        med = Medication(
            user_id=user.id,
            name=draft["name"],
            dose_amount=draft["dose_amount"],
            dose_unit=draft["dose_unit"],
            kind=draft.get("kind") or "drug",
        )
        session.add(med)
        session.flush()
        start = date.fromisoformat(draft["start_date"])
        for t in draft["times"]:
            session.add(Schedule(
                medication_id=med.id,
                time_of_day=t,
                repeat=draft["repeat"],
                start_date=start,
                end_date=start if draft["repeat"] == "once" else None,
            ))
        session.commit()
        session.refresh(med)
        return med


def find_medication(line_user_id: str, name: str | None = None) -> dict | None:
    """找使用者「目前有效」的藥。有給藥名就比對名稱，沒給就回傳最近新增的那一筆。"""
    with Session(engine) as session:
        meds = session.scalars(
            select(Medication).join(User)
            .where(User.line_user_id == line_user_id, Medication.active)
            .order_by(Medication.created_at.desc(), Medication.id.desc())
        ).all()
        if name:
            key = name.strip().lower()
            meds = [m for m in meds if key in m.name.lower() or m.name.lower() in key]
        if not meds:
            return None
        m = meds[0]
        return {
            "id": m.id, "name": m.name, "dose_amount": m.dose_amount, "dose_unit": m.dose_unit,
            "times": sorted(s.time_of_day for s in m.schedules if s.active),
        }


def update_medication(med_id: int, changes: dict, today: date):
    """修改劑量或時間。改時間時，舊的時間停用、從今天起改用新的時間（保留歷史紀錄）。"""
    with Session(engine) as session:
        med = session.get(Medication, med_id)
        if changes.get("dose_amount"):
            med.dose_amount = changes["dose_amount"]
        if changes.get("dose_unit"):
            med.dose_unit = changes["dose_unit"]
        if changes.get("times"):
            for s in med.schedules:
                s.active = False
            for t in changes["times"]:
                session.add(Schedule(medication_id=med.id, time_of_day=t, repeat="daily", start_date=today))
        session.commit()


def deactivate_medication(med_id: int):
    """停止提醒某個藥（不直接刪除，保留過去的服藥紀錄）。"""
    with Session(engine) as session:
        med = session.get(Medication, med_id)
        med.active = False
        for s in med.schedules:
            s.active = False
        session.commit()


def schedules_for_day(line_user_id: str, day: date) -> list[tuple[str, str, float, str]]:
    """回傳某一天要吃的藥：[(時間, 藥名, 劑量, 單位), ...]，依時間排序。"""
    with Session(engine) as session:
        rows = session.execute(
            select(Schedule.time_of_day, Medication.name, Medication.dose_amount, Medication.dose_unit,
                   Schedule.start_date, Schedule.end_date)
            .join(Medication).join(User)
            .where(User.line_user_id == line_user_id, Schedule.active, Medication.active)
        ).all()
    result = [
        (t, name, amount, unit)
        for t, name, amount, unit, start, end in rows
        if start <= day and (end is None or end >= day)
    ]
    return sorted(result)
