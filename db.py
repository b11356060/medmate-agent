"""資料庫：用 SQLite 存使用者、藥物、服藥時間與服藥紀錄。
整個資料庫就是專案資料夾裡的 medmate.db 一個檔案（已被 .gitignore 排除）。
"""
import os
import secrets
from datetime import date, datetime, timedelta

from sqlalchemy import (
    Boolean, Date, DateTime, Float, ForeignKey, Integer, String, create_engine, inspect, select, text,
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
    """每一次「該吃藥」的紀錄：排程器在服藥時間前後建立，使用者打卡後改成 taken。"""
    __tablename__ = "dose_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_id: Mapped[int] = mapped_column(ForeignKey("schedules.id"))
    due_at: Mapped[datetime] = mapped_column(DateTime)
    taken_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String, default="pending")  # pending/taken/missed/unconfirmed
    method: Mapped[str | None] = mapped_column(String, nullable=True)  # reply/photo/camera/pillbox
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    remind_count: Mapped[int] = mapped_column(Integer, default=0)
    next_remind_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    schedule: Mapped[Schedule] = relationship()


class Caregiver(Base):
    """家屬綁定。狀態：invited 已產生邀請碼 → pending 家屬輸入了邀請碼，等長輩同意 → active 生效 → removed 解除。"""
    __tablename__ = "caregivers"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    caregiver_line_id: Mapped[str | None] = mapped_column(String, nullable=True)
    invite_code: Mapped[str | None] = mapped_column(String, nullable=True)
    invite_expires: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String, default="invited")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    patient: Mapped[User] = relationship()


def init_db():
    Base.metadata.create_all(engine)
    _migrate()


def _migrate():
    """舊的資料庫沒有新欄位時自動補上（SQLite 的 create_all 不會幫已存在的表加欄位）。"""
    columns = {c["name"] for c in inspect(engine).get_columns("dose_logs")}
    if "next_remind_at" not in columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE dose_logs ADD COLUMN next_remind_at DATETIME"))


# ---------- 提醒與打卡 ----------

# 超過服藥時間多久還沒打卡 → 漏服（並通知家屬）。測試時可以在 .env 設小一點，例如 5
LATE_LIMIT = timedelta(minutes=int(os.getenv("MISSED_AFTER_MINUTES", "60")))


def _log_info(log: DoseLog) -> dict:
    med = log.schedule.medication
    return {
        "id": log.id, "line_user_id": med.user.line_user_id, "medication_id": med.id,
        "permission_level": med.user.permission_level,
        "name": med.name, "dose_amount": med.dose_amount, "dose_unit": med.dose_unit,
        "due_at": log.due_at, "taken_at": log.taken_at, "status": log.status,
    }


def _applies_on(s: Schedule, day: date) -> bool:
    return s.active and s.medication.active and s.start_date <= day and (s.end_date is None or s.end_date >= day)


def ensure_dose_logs(now: datetime) -> int:
    """替今天「還來得及提醒」的服藥時間建立紀錄（不補建伺服器沒開時錯過的）。回傳新建筆數。"""
    day = now.date()
    created = 0
    with Session(engine) as session:
        for s in session.scalars(select(Schedule).where(Schedule.active)).all():
            if not _applies_on(s, day):
                continue
            h, m = map(int, s.time_of_day.split(":"))
            due = datetime.combine(day, datetime.min.time()).replace(hour=h, minute=m)
            if due < now - LATE_LIMIT:
                continue
            exists = session.scalar(select(DoseLog.id).where(DoseLog.schedule_id == s.id, DoseLog.due_at == due))
            if exists is None:
                session.add(DoseLog(schedule_id=s.id, due_at=due, next_remind_at=due))
                created += 1
        session.commit()
    return created


def pop_due_reminders(now: datetime, repeat_minutes: int, max_reminders: int = 2) -> list[dict]:
    """找出現在該提醒的紀錄，並先更新提醒次數與下次提醒時間（避免重複發送）。"""
    with Session(engine) as session:
        logs = session.scalars(select(DoseLog).where(
            DoseLog.status == "pending", DoseLog.next_remind_at.is_not(None), DoseLog.next_remind_at <= now,
        )).all()
        result = []
        for log in logs:
            if now - log.due_at > LATE_LIMIT:  # 太晚了就不再提醒，交給漏服判斷
                log.next_remind_at = None
                continue
            log.remind_count += 1
            log.next_remind_at = now + timedelta(minutes=repeat_minutes) if log.remind_count < max_reminders else None
            info = _log_info(log)
            info["remind_count"] = log.remind_count
            result.append(info)
        session.commit()
        return result


def mark_missed(now: datetime) -> list[dict]:
    """超過時間還沒打卡的改成漏服，回傳這些紀錄（第二階段會拿來通知家屬）。"""
    with Session(engine) as session:
        logs = session.scalars(select(DoseLog).where(
            DoseLog.status.in_(("pending", "unconfirmed")), DoseLog.due_at < now - LATE_LIMIT,
        )).all()
        for log in logs:
            log.status = "missed"
            log.next_remind_at = None
        session.commit()
        return [_log_info(log) for log in logs]


def take_dose(log_id: int, line_user_id: str, now: datetime, method: str = "reply") -> tuple[str, dict | None]:
    """打卡一筆紀錄。回傳 ("ok" | "already" | "notfound", 紀錄資訊)。"""
    with Session(engine) as session:
        log = session.get(DoseLog, log_id)
        if log is None or log.schedule.medication.user.line_user_id != line_user_id:
            return "notfound", None
        if log.status == "taken":
            return "already", _log_info(log)
        log.status, log.taken_at, log.method, log.next_remind_at = "taken", now, method, None
        session.commit()
        return "ok", _log_info(log)


def snooze_dose(log_id: int, line_user_id: str, now: datetime, minutes: int) -> dict | None:
    with Session(engine) as session:
        log = session.get(DoseLog, log_id)
        if log is None or log.schedule.medication.user.line_user_id != line_user_id or log.status != "pending":
            return None
        log.next_remind_at = now + timedelta(minutes=minutes)
        log.remind_count = min(log.remind_count, 1)  # 稍後會再提醒一次
        session.commit()
        return _log_info(log)


def _user_logs(session: Session, line_user_id: str, start: datetime, end: datetime) -> list[DoseLog]:
    return session.scalars(
        select(DoseLog).join(Schedule).join(Medication).join(User)
        .where(User.line_user_id == line_user_id, DoseLog.due_at >= start, DoseLog.due_at <= end)
        .order_by(DoseLog.due_at)
    ).all()


def takeable_doses(line_user_id: str, now: datetime, name: str | None = None) -> list[dict]:
    """使用者說「吃了」時，可以打卡的紀錄：前 3 小時到後 30 分鐘內、還沒打卡的。"""
    with Session(engine) as session:
        logs = _user_logs(session, line_user_id, now - timedelta(hours=3), now + timedelta(minutes=30))
        result = [_log_info(log) for log in logs if log.status in ("pending", "missed", "unconfirmed")]
    if name:
        key = name.strip().lower()
        result = [r for r in result if key in r["name"].lower() or r["name"].lower() in key]
    return result


def recently_taken(line_user_id: str, now: datetime, name: str | None = None, minutes: int = 60) -> list[dict]:
    """最近 N 分鐘內已經打卡的紀錄，用來偵測重複服藥。"""
    with Session(engine) as session:
        logs = _user_logs(session, line_user_id, now - timedelta(hours=6), now + timedelta(minutes=30))
        result = [_log_info(log) for log in logs
                  if log.status == "taken" and log.taken_at and now - log.taken_at <= timedelta(minutes=minutes)]
    if name:
        key = name.strip().lower()
        result = [r for r in result if key in r["name"].lower() or r["name"].lower() in key]
    return result


def day_status(line_user_id: str, day: date) -> list[dict]:
    """今天每個服藥時間的狀態：taken / pending / missed / none（還沒建立紀錄）。"""
    start = datetime.combine(day, datetime.min.time())
    with Session(engine) as session:
        logs = {(log.schedule_id, log.due_at.strftime("%H:%M")): log
                for log in _user_logs(session, line_user_id, start, start + timedelta(days=1))}
        schedules = session.scalars(
            select(Schedule).join(Medication).join(User).where(User.line_user_id == line_user_id)
        ).all()
        result = []
        for s in schedules:
            if not _applies_on(s, day):
                continue
            log = logs.get((s.id, s.time_of_day))
            m = s.medication
            result.append({
                "time": s.time_of_day, "name": m.name, "dose_amount": m.dose_amount, "dose_unit": m.dose_unit,
                "status": log.status if log else "none",
                "taken_at": log.taken_at if log else None,
            })
    return sorted(result, key=lambda r: (r["time"], r["name"]))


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
                end_date=start if draft["repeat"] == "once" else (
                    date.fromisoformat(draft["end_date"]) if draft.get("end_date") else None),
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
            "repeat": next((s.repeat for s in m.schedules if s.active), "daily"),
        }


def update_medication(med_id: int, changes: dict, today: date) -> dict:
    """修改劑量或時間。改時間時，舊的時間停用、從今天起改用新的時間（保留歷史紀錄）。
    回傳修改前的快照，給「撤銷」使用。"""
    with Session(engine) as session:
        med = session.get(Medication, med_id)
        snap = {"dose_amount": med.dose_amount, "dose_unit": med.dose_unit,
                "old_active": [s.id for s in med.schedules if s.active], "new_ids": []}
        if changes.get("dose_amount"):
            med.dose_amount = changes["dose_amount"]
        if changes.get("dose_unit"):
            med.dose_unit = changes["dose_unit"]
        if changes.get("times"):
            old = next((s for s in med.schedules if s.active), None)
            once = old is not None and old.repeat == "once"  # 原本只提醒一次 → 改時間後仍然只提醒一次
            for s in med.schedules:
                s.active = False
            new = [Schedule(medication_id=med.id, time_of_day=t, repeat="once" if once else "daily",
                            start_date=old.start_date if once else today,
                            end_date=old.end_date if once else None)
                   for t in changes["times"]]
            session.add_all(new)
            session.flush()
            snap["new_ids"] = [s.id for s in new]
        session.commit()
        return snap


def deactivate_medication(med_id: int) -> list[int]:
    """停止提醒某個藥（不直接刪除，保留過去的服藥紀錄）。回傳原本啟用的時間，給「撤銷」使用。"""
    with Session(engine) as session:
        med = session.get(Medication, med_id)
        active = [s.id for s in med.schedules if s.active]
        med.active = False
        for s in med.schedules:
            s.active = False
        session.commit()
        return active


# ---------- 撤銷（存檔後 5 分鐘內說「取消」）----------

def _delete_schedules(session: Session, schedule_ids: list[int]):
    for sid in schedule_ids:
        for log in session.scalars(select(DoseLog).where(DoseLog.schedule_id == sid)).all():
            session.delete(log)
        s = session.get(Schedule, sid)
        if s is not None:
            session.delete(s)


def undo_add(med_id: int):
    """撤銷剛新增的藥：整筆刪除（剛建立，沒有需要保留的紀錄）。"""
    with Session(engine) as session:
        med = session.get(Medication, med_id)
        if med is None:
            return
        _delete_schedules(session, [s.id for s in med.schedules])
        session.delete(med)
        session.commit()


def undo_update(med_id: int, snap: dict):
    with Session(engine) as session:
        med = session.get(Medication, med_id)
        med.dose_amount, med.dose_unit = snap["dose_amount"], snap["dose_unit"]
        _delete_schedules(session, snap["new_ids"])
        for sid in snap["old_active"]:
            session.get(Schedule, sid).active = True
        session.commit()


def undo_deactivate(med_id: int, schedule_ids: list[int]):
    with Session(engine) as session:
        med = session.get(Medication, med_id)
        med.active = True
        for sid in schedule_ids:
            session.get(Schedule, sid).active = True
        session.commit()


def undo_take(log_ids: list[int]):
    """撤銷打卡：改回待服（不再重新推播，超過時間會自動變成漏服）。"""
    with Session(engine) as session:
        for lid in log_ids:
            log = session.get(DoseLog, lid)
            if log is not None and log.status == "taken":
                log.status, log.taken_at, log.method = "pending", None, None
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


# ---------- 家屬綁定 ----------

INVITE_MINUTES = 30


def create_invite(patient_line_id: str, now: datetime) -> str:
    """長輩產生一組 6 位數邀請碼（30 分鐘內有效）。舊的未使用邀請碼作廢。"""
    with Session(engine) as session:
        user = get_or_create_user(session, patient_line_id)
        for old in session.scalars(select(Caregiver).where(
                Caregiver.patient_id == user.id, Caregiver.status == "invited")).all():
            old.status = "removed"
        while True:
            code = f"{secrets.randbelow(1_000_000):06d}"
            taken = session.scalar(select(Caregiver.id).where(
                Caregiver.invite_code == code, Caregiver.status == "invited"))
            if taken is None:
                break
        session.add(Caregiver(patient_id=user.id, invite_code=code,
                              invite_expires=now + timedelta(minutes=INVITE_MINUTES)))
        session.commit()
        return code


def claim_invite(code: str, caregiver_line_id: str, now: datetime) -> tuple[str, dict | None]:
    """家屬輸入邀請碼。回傳 ("ok"|"invalid"|"expired"|"self"|"already", {"id", "patient_line_id"})。"""
    with Session(engine) as session:
        cg = session.scalar(select(Caregiver).where(Caregiver.invite_code == code, Caregiver.status == "invited"))
        if cg is None:
            return "invalid", None
        if cg.invite_expires and cg.invite_expires < now:
            cg.status = "removed"
            session.commit()
            return "expired", None
        patient_line_id = cg.patient.line_user_id
        if patient_line_id == caregiver_line_id:
            return "self", None
        dup = session.scalar(select(Caregiver.id).where(
            Caregiver.patient_id == cg.patient_id, Caregiver.caregiver_line_id == caregiver_line_id,
            Caregiver.status.in_(("pending", "active"))))
        if dup is not None:
            return "already", None
        cg.caregiver_line_id, cg.status, cg.invite_code = caregiver_line_id, "pending", None
        session.commit()
        return "ok", {"id": cg.id, "patient_line_id": patient_line_id}


def answer_caregiver(cg_id: int, patient_line_id: str, accept: bool) -> dict | None:
    """長輩同意或拒絕。只有本人能回答，而且只能回答還在等待中的請求。"""
    with Session(engine) as session:
        cg = session.get(Caregiver, cg_id)
        if cg is None or cg.status != "pending" or cg.patient.line_user_id != patient_line_id:
            return None
        cg.status = "active" if accept else "removed"
        session.commit()
        return {"id": cg.id, "caregiver_line_id": cg.caregiver_line_id}


def active_caregivers(patient_line_id: str) -> list[str]:
    with Session(engine) as session:
        return list(session.scalars(
            select(Caregiver.caregiver_line_id).join(User, Caregiver.patient_id == User.id)
            .where(User.line_user_id == patient_line_id, Caregiver.status == "active")).all())


def patients_of(caregiver_line_id: str) -> list[str]:
    """這位家屬照顧的長輩（LINE ID）。"""
    with Session(engine) as session:
        return list(session.scalars(
            select(User.line_user_id).join(Caregiver, Caregiver.patient_id == User.id)
            .where(Caregiver.caregiver_line_id == caregiver_line_id, Caregiver.status == "active")).all())


def remove_caregivers(patient_line_id: str) -> list[str]:
    """長輩解除所有家屬，回傳被解除的家屬 LINE ID。"""
    with Session(engine) as session:
        rows = session.scalars(
            select(Caregiver).join(User, Caregiver.patient_id == User.id)
            .where(User.line_user_id == patient_line_id, Caregiver.status.in_(("active", "pending", "invited")))).all()
        removed = [c.caregiver_line_id for c in rows if c.caregiver_line_id and c.status == "active"]
        for c in rows:
            c.status = "removed"
        session.commit()
        return removed


def leave_as_caregiver(caregiver_line_id: str) -> list[str]:
    """家屬自己退出，回傳原本照顧的長輩 LINE ID。"""
    with Session(engine) as session:
        rows = session.scalars(select(Caregiver).where(
            Caregiver.caregiver_line_id == caregiver_line_id, Caregiver.status == "active")).all()
        patients = [c.patient.line_user_id for c in rows]
        for c in rows:
            c.status = "removed"
        session.commit()
        return patients


# ---------- 權限等級（L0 文字、L1 拍照確認、L2 鏡頭、L3 感測） ----------

def get_permission(line_user_id: str) -> int:
    with Session(engine) as session:
        user = session.scalar(select(User).where(User.line_user_id == line_user_id))
        return user.permission_level if user else 0


def set_permission(line_user_id: str, level: int, now: datetime):
    """設定權限等級；開啟時記錄同意的時間（計劃書：開啟 L1 以上須取得本人同意）。"""
    with Session(engine) as session:
        user = get_or_create_user(session, line_user_id)
        user.permission_level = level
        if level > 0:
            user.consent_at = now
        session.commit()


def dose_for_photo(log_id: int, line_user_id: str) -> dict | None:
    with Session(engine) as session:
        log = session.get(DoseLog, log_id)
        if log is None or log.schedule.medication.user.line_user_id != line_user_id:
            return None
        return _log_info(log)


def record_photo_check(log_id: int, line_user_id: str, now: datetime, taken: bool, confidence: float):
    """拍照確認的結果：通過 → taken（方式 photo）；不確定 → unconfirmed，等使用者手動確認。"""
    with Session(engine) as session:
        log = session.get(DoseLog, log_id)
        if log is None or log.schedule.medication.user.line_user_id != line_user_id or log.status == "taken":
            return
        log.confidence = confidence
        log.method = "photo"
        if taken:
            log.status, log.taken_at, log.next_remind_at = "taken", now, None
        else:
            log.status = "unconfirmed"
        session.commit()
