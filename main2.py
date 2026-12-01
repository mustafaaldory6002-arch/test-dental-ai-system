import asyncio
from datetime import datetime, timedelta
import hashlib
import json
import logging
import os
import sqlite3
from typing import List, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("clinic_system")

app = FastAPI(title="Dental Clinic Smart System", version="3.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DB_NAME = "clinic_database.db"
DEFAULT_OPEN_DAYS = [0, 1, 2, 3, 4, 5]
TRIAL_DAYS = 7

# مفتاح سرّي لتوليد/التحقق من رموز تفعيل الاشتراك لكل عيادة
LICENSE_SECRET = os.getenv("CLINIC_LICENSE_SECRET", "CLINIC-PRO-SECRET-2026")
REMINDER_WEBHOOK_URL = os.getenv("REMINDER_WEBHOOK_URL", "").strip()
REMINDER_WEBHOOK_TOKEN = os.getenv("REMINDER_WEBHOOK_TOKEN", "").strip()


def generate_license_key(clinic_id: str) -> str:
  raw = f"{clinic_id.strip().lower()}::{LICENSE_SECRET}".encode("utf-8")
  digest = hashlib.sha256(raw).hexdigest().upper()
  return f"PRO-{digest[:4]}-{digest[4:8]}-{digest[8:12]}"


def get_connection():
  conn = sqlite3.connect(DB_NAME, check_same_thread=False)
  conn.row_factory = sqlite3.Row
  return conn


def ensure_clinic_exists(cursor, clinic_id: str, clinic_name: str | None = None):
  cid = (clinic_id or "default_clinic").strip()
  cursor.execute("SELECT * FROM clinics WHERE clinic_id = ?", (cid,))
  row = cursor.fetchone()
  if not row:
    now_iso = datetime.now().isoformat()
    name = (clinic_name or f"عيادة ({cid})").strip()
    cursor.execute(
        """
            INSERT INTO clinics (
                clinic_id, clinic_name, trial_started_at,
                trial_days, is_subscribed, license_key
            )
            VALUES (?, ?, ?, ?, 0, '')
            """,
        (cid, name, now_iso, TRIAL_DAYS),
    )

  # التأكد من وجود إعدادات خاصة بهذه العيادة
  cursor.execute(
      "SELECT id FROM clinic_settings WHERE clinic_id = ? LIMIT 1", (cid,)
  )
  if not cursor.fetchone():
    cursor.execute(
        """
            INSERT INTO clinic_settings (
                clinic_id, opening_time, closing_time, open_days,
                auto_reminder_enabled, reminder_hours_before
            )
            VALUES (?, '16:00', '21:00', ?, 1, 24)
            """,
        (cid, json.dumps(DEFAULT_OPEN_DAYS)),
    )

  # التأكد من وجود الإجراءات الافتراضية لهذه العيادة
  cursor.execute(
      "SELECT COUNT(*) AS cnt FROM procedures WHERE clinic_id = ?", (cid,)
  )
  if cursor.fetchone()["cnt"] == 0:
    default_procedures = [
        (cid, "تنظيف الأسنان", 20),
        (cid, "حشو أسنان", 30),
        (cid, "خلع أسنان", 20),
        (cid, "علاج عصب", 45),
        (cid, "فحص عام", 15),
    ]
    cursor.executemany(
        """
            INSERT OR IGNORE INTO procedures (clinic_id, service_name, duration_minutes)
            VALUES (?, ?, ?)
            """,
        default_procedures,
    )


def get_subscription_status(cursor, clinic_id: str) -> dict:
  cid = (clinic_id or "default_clinic").strip()
  ensure_clinic_exists(cursor, cid)
  cursor.execute("SELECT * FROM clinics WHERE clinic_id = ?", (cid,))
  c_row = cursor.fetchone()

  started_at_str = c_row["trial_started_at"]
  trial_days = int(c_row["trial_days"] or TRIAL_DAYS)
  is_subscribed = bool(c_row["is_subscribed"])

  try:
    started_dt = datetime.fromisoformat(started_at_str)
  except Exception:
    started_dt = datetime.now()

  expires_dt = started_dt + timedelta(days=trial_days)
  now = datetime.now()
  remaining_seconds = (expires_dt - now).total_seconds()
  days_left = max(0, int((remaining_seconds + 86399) // 86400))
  is_expired = (not is_subscribed) and (now >= expires_dt)

  return {
      "clinic_id": cid,
      "clinic_name": c_row["clinic_name"],
      "is_subscribed": is_subscribed,
      "is_expired": is_expired,
      "trial_days": trial_days,
      "days_left": days_left,
      "trial_started_at": started_dt.strftime("%Y-%m-%d %H:%M"),
      "trial_expires_at": expires_dt.strftime("%Y-%m-%d %H:%M"),
  }


def require_active_subscription(cursor, clinic_id: str):
  status = get_subscription_status(cursor, clinic_id)
  if status["is_expired"]:
    raise HTTPException(
        status_code=402,
        detail=(
            "انتهت الفترة التجريبية المجانية (7 أيام) لهذه العيادة. يرجى"
            " تفعيل الاشتراك للمتابعة."
        ),
    )
  return status


def init_db():
  conn = get_connection()
  cursor = conn.cursor()

  cursor.execute("""
        CREATE TABLE IF NOT EXISTS clinics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            clinic_id TEXT UNIQUE NOT NULL,
            clinic_name TEXT NOT NULL,
            trial_started_at TEXT NOT NULL,
            trial_days INTEGER NOT NULL DEFAULT 7,
            is_subscribed INTEGER NOT NULL DEFAULT 0,
            license_key TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

  cursor.execute("""
        CREATE TABLE IF NOT EXISTS appointments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            clinic_id TEXT NOT NULL DEFAULT 'default_clinic',
            full_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            visited_before TEXT NOT NULL,
            prev_visit_reason TEXT NOT NULL,
            service TEXT NOT NULL,
            medical_notes TEXT NOT NULL,
            allergies TEXT NOT NULL,
            appointment_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'waiting',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

  cursor.execute("PRAGMA table_info(appointments)")
  appt_cols = [col["name"] for col in cursor.fetchall()]
  if "clinic_id" not in appt_cols:
    cursor.execute(
        "ALTER TABLE appointments ADD COLUMN clinic_id TEXT NOT NULL DEFAULT"
        " 'default_clinic'"
    )
  if "status" not in appt_cols:
    cursor.execute(
        "ALTER TABLE appointments ADD COLUMN status TEXT NOT NULL DEFAULT"
        " 'waiting'"
    )

  cursor.execute("""
        CREATE TABLE IF NOT EXISTS clinic_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            clinic_id TEXT UNIQUE NOT NULL DEFAULT 'default_clinic',
            opening_time TEXT NOT NULL,
            closing_time TEXT NOT NULL,
            open_days TEXT NOT NULL DEFAULT '[0, 1, 2, 3, 4, 5]',
            auto_reminder_enabled INTEGER NOT NULL DEFAULT 1,
            reminder_hours_before INTEGER NOT NULL DEFAULT 24
        )
    """)

  cursor.execute("PRAGMA table_info(clinic_settings)")
  set_cols = [col["name"] for col in cursor.fetchall()]
  if "clinic_id" not in set_cols:
    cursor.execute(
        "ALTER TABLE clinic_settings ADD COLUMN clinic_id TEXT NOT NULL DEFAULT"
        " 'default_clinic'"
    )
  if "open_days" not in set_cols:
    cursor.execute(
        "ALTER TABLE clinic_settings ADD COLUMN open_days TEXT NOT NULL DEFAULT"
        " '[0, 1, 2, 3, 4, 5]'"
    )
  if "auto_reminder_enabled" not in set_cols:
    cursor.execute(
        "ALTER TABLE clinic_settings ADD COLUMN auto_reminder_enabled INTEGER"
        " NOT NULL DEFAULT 1"
    )
  if "reminder_hours_before" not in set_cols:
    cursor.execute(
        "ALTER TABLE clinic_settings ADD COLUMN reminder_hours_before INTEGER"
        " NOT NULL DEFAULT 24"
    )

  cursor.execute("""
        CREATE TABLE IF NOT EXISTS procedures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            clinic_id TEXT NOT NULL DEFAULT 'default_clinic',
            service_name TEXT NOT NULL,
            duration_minutes INTEGER NOT NULL,
            UNIQUE(clinic_id, service_name)
        )
    """)

  cursor.execute("PRAGMA table_info(procedures)")
  proc_cols = [col["name"] for col in cursor.fetchall()]
  if "clinic_id" not in proc_cols:
    cursor.execute(
        "ALTER TABLE procedures ADD COLUMN clinic_id TEXT NOT NULL DEFAULT"
        " 'default_clinic'"
    )

  cursor.execute("""
        CREATE TABLE IF NOT EXISTS patient_care_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            clinic_id TEXT NOT NULL DEFAULT 'default_clinic',
            patient_phone TEXT NOT NULL,
            patient_name TEXT NOT NULL,
            diagnosis_or_service TEXT NOT NULL DEFAULT '',
            treatment_plan TEXT NOT NULL DEFAULT '',
            xray_notes TEXT NOT NULL DEFAULT '',
            medication_notes TEXT NOT NULL DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(clinic_id, patient_phone)
        )
    """)

  cursor.execute("PRAGMA table_info(patient_care_plans)")
  plan_cols = [col["name"] for col in cursor.fetchall()]
  if "clinic_id" not in plan_cols:
    cursor.execute(
        "ALTER TABLE patient_care_plans ADD COLUMN clinic_id TEXT NOT NULL"
        " DEFAULT 'default_clinic'"
    )

  cursor.execute("""
        CREATE TABLE IF NOT EXISTS patient_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            clinic_id TEXT NOT NULL DEFAULT 'default_clinic',
            patient_phone TEXT NOT NULL,
            patient_name TEXT NOT NULL,
            session_number INTEGER NOT NULL DEFAULT 1,
            session_date TEXT NOT NULL,
            procedure_summary TEXT NOT NULL,
            session_status TEXT NOT NULL DEFAULT 'scheduled',
            notes TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

  cursor.execute("PRAGMA table_info(patient_sessions)")
  sess_cols = [col["name"] for col in cursor.fetchall()]
  if "clinic_id" not in sess_cols:
    cursor.execute(
        "ALTER TABLE patient_sessions ADD COLUMN clinic_id TEXT NOT NULL"
        " DEFAULT 'default_clinic'"
    )

  cursor.execute("""
        CREATE TABLE IF NOT EXISTS appointment_reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            clinic_id TEXT NOT NULL DEFAULT 'default_clinic',
            appointment_id INTEGER UNIQUE NOT NULL,
            phone TEXT NOT NULL,
            scheduled_for TEXT NOT NULL,
            reminder_status TEXT NOT NULL DEFAULT 'pending',
            message_preview TEXT NOT NULL DEFAULT '',
            sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

  cursor.execute("PRAGMA table_info(appointment_reminders)")
  rem_cols = [col["name"] for col in cursor.fetchall()]
  if "clinic_id" not in rem_cols:
    cursor.execute(
        "ALTER TABLE appointment_reminders ADD COLUMN clinic_id TEXT NOT NULL"
        " DEFAULT 'default_clinic'"
    )

  ensure_clinic_exists(cursor, "default_clinic", "العيادة الافتراضية")
  conn.commit()
  conn.close()


init_db()


def parse_open_days(raw_days: str | None) -> List[int]:
  if not raw_days:
    return DEFAULT_OPEN_DAYS.copy()
  try:
    parsed = json.loads(raw_days)
    if isinstance(parsed, list):
      return sorted({
          int(d)
          for d in parsed
          if isinstance(d, (int, str)) and str(d).isdigit() and 0 <= int(d) <= 6
      })
  except Exception:
    pass
  return DEFAULT_OPEN_DAYS.copy()


def python_weekday_to_clinic_day(py_weekday: int) -> int:
  return (py_weekday + 2) % 7


def normalize_appointment_slot(raw_date_str: str) -> tuple[str | None, str | None]:
  s = (raw_date_str or "").strip()
  for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M"):
    try:
      dt = datetime.strptime(s, fmt)
      return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M")
    except ValueError:
      continue
  return None, None


def parse_appointment_datetime(raw_date_str: str) -> datetime | None:
  s = (raw_date_str or "").strip()
  for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M"):
    try:
      return datetime.strptime(s, fmt)
    except ValueError:
      continue
  return None


def sync_initial_session_for_patient(
    cursor, clinic_id: str, phone: str, name: str, service: str, appt_date: str
):
  clean_phone = (phone or "").strip()
  if not clean_phone:
    return
  cursor.execute(
      """
        SELECT COUNT(*) AS cnt FROM patient_sessions
        WHERE clinic_id = ? AND patient_phone = ?
        """,
      (clinic_id, clean_phone),
  )
  if cursor.fetchone()["cnt"] == 0:
    cursor.execute(
        """
            INSERT INTO patient_sessions (
                clinic_id, patient_phone, patient_name, session_number,
                session_date, procedure_summary, session_status, notes
            )
            VALUES (?, ?, ?, 1, ?, ?, 'scheduled', 'تم إنشاؤها تلقائياً مع الحجز')
            """,
        (clinic_id, clean_phone, name.strip(), appt_date, service.strip()),
    )


def dispatch_automatic_reminder(
    phone: str, patient_name: str, service: str, appointment_date: str
) -> tuple[str, str]:
  msg = (
      f"تذكير تلقائي من العيادة: مرحباً {patient_name}، نذكرك بموعد جلسة"
      f" ({service}) بتاريخ {appointment_date}."
  )
  if REMINDER_WEBHOOK_URL:
    try:
      import requests

      headers = {"Content-Type": "application/json"}
      if REMINDER_WEBHOOK_TOKEN:
        headers["Authorization"] = f"Bearer {REMINDER_WEBHOOK_TOKEN}"
      resp = requests.post(
          REMINDER_WEBHOOK_URL,
          json={
              "phone": phone,
              "patient_name": patient_name,
              "service": service,
              "appointment_date": appointment_date,
              "message": msg,
          },
          headers=headers,
          timeout=10,
          proxies={"http": None, "https": None},
      )
      if 200 <= resp.status_code < 300:
        return "sent", msg
      return "failed", msg
    except Exception as exc:
      logger.error(f"Automatic reminder webhook failed for {phone}: {exc}")
      return "failed", msg

  logger.info(f"[AUTO-REMINDER TRIGGERED] {msg} | Phone: {phone}")
  return "auto_dispatched", msg


async def reminder_scheduler_loop():
  while True:
    try:
      conn = get_connection()
      cursor = conn.cursor()

      cursor.execute("""
                SELECT a.id, a.clinic_id, a.full_name, a.phone, a.service, a.appointment_date
                FROM appointments a
                LEFT JOIN appointment_reminders r ON r.appointment_id = a.id
                WHERE LOWER(TRIM(a.status)) != 'completed'
                  AND r.id IS NULL
            """)
      candidates = cursor.fetchall()
      now = datetime.now()

      for row in candidates:
        cid = row["clinic_id"] or "default_clinic"
        sub_status = get_subscription_status(cursor, cid)
        if sub_status["is_expired"]:
          continue

        cursor.execute(
            """
                    SELECT auto_reminder_enabled, reminder_hours_before
                    FROM clinic_settings WHERE clinic_id = ? LIMIT 1
                    """,
            (cid,),
        )
        s_row = cursor.fetchone()
        enabled = bool(s_row["auto_reminder_enabled"]) if s_row else True
        hours_before = (
            int(s_row["reminder_hours_before"])
            if s_row and s_row["reminder_hours_before"]
            else 24
        )
        if not enabled:
          continue

        appt_dt = parse_appointment_datetime(row["appointment_date"])
        if not appt_dt:
          continue
        trigger_time = appt_dt - timedelta(hours=hours_before)
        if now >= trigger_time:
          status_val, preview = dispatch_automatic_reminder(
              phone=row["phone"],
              patient_name=row["full_name"],
              service=row["service"],
              appointment_date=row["appointment_date"],
          )
          cursor.execute(
              """
                            INSERT OR IGNORE INTO appointment_reminders (
                                clinic_id, appointment_id, phone, scheduled_for,
                                reminder_status, message_preview
                            )
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
              (
                  cid,
                  row["id"],
                  row["phone"],
                  row["appointment_date"],
                  status_val,
                  preview,
              ),
          )
      conn.commit()
      conn.close()
    except Exception as e:
      logger.error(f"Reminder scheduler error: {e}")

    await asyncio.sleep(60)


@app.on_event("startup")
async def on_startup():
  asyncio.create_task(reminder_scheduler_loop())


class PatientIntake(BaseModel):
  clinic_id: str = "default_clinic"
  full_name: str = Field(..., min_length=1)
  phone: str = Field(..., min_length=1)
  visited_before: str = "لا"
  prev_visit_reason: str = "لا يوجد"
  service: str = Field(..., min_length=1)
  medical_notes: str = "لا يوجد"
  allergies: str = "لا يوجد"
  appointment_date: str = Field(..., min_length=1)


class ClinicSettingsModel(BaseModel):
  clinic_id: str = "default_clinic"
  opening_time: str
  closing_time: str
  open_days: List[int] = Field(default_factory=lambda: DEFAULT_OPEN_DAYS.copy())
  auto_reminder_enabled: bool = True
  reminder_hours_before: int = Field(default=24, ge=1, le=168)


class ProcedureModel(BaseModel):
  clinic_id: str = "default_clinic"
  service_name: str
  duration_minutes: int = Field(..., gt=0)


class AppointmentStatusModel(BaseModel):
  clinic_id: str = "default_clinic"
  status: Literal["waiting", "in_chair", "completed"]


class CarePlanSaveModel(BaseModel):
  clinic_id: str = "default_clinic"
  patient_phone: str = Field(..., min_length=1)
  patient_name: str = Field(..., min_length=1)
  diagnosis_or_service: str = ""
  treatment_plan: str = ""
  xray_notes: str = ""
  medication_notes: str = ""


class PatientSessionCreateModel(BaseModel):
  clinic_id: str = "default_clinic"
  patient_phone: str = Field(..., min_length=1)
  patient_name: str = Field(..., min_length=1)
  session_date: str = Field(..., min_length=1)
  procedure_summary: str = Field(..., min_length=1)
  session_status: Literal["scheduled", "completed"] = "scheduled"
  notes: str = ""


class SubscriptionActivateModel(BaseModel):
  clinic_id: str = "default_clinic"
  clinic_name: str = ""
  license_key: str = Field(..., min_length=4)


class ClinicRegisterModel(BaseModel):
  clinic_id: str = Field(..., min_length=2)
  clinic_name: str = Field(..., min_length=2)


@app.post("/admin/register-clinic")
def register_clinic(payload: ClinicRegisterModel):
  """إنشاء حساب عيادة جديد مع بدء فترة تجريبية مجانية لمدة 7 أيام"""
  try:
    cid = payload.clinic_id.strip().lower().replace(" ", "_")
    conn = get_connection()
    cursor = conn.cursor()
    ensure_clinic_exists(cursor, cid, payload.clinic_name.strip())
    cursor.execute(
        "UPDATE clinics SET clinic_name = ? WHERE clinic_id = ?",
        (payload.clinic_name.strip(), cid),
    )
    conn.commit()
    sub_info = get_subscription_status(cursor, cid)
    conn.close()
    return {"status": "success", "subscription": sub_info}
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@app.get("/admin/subscription")
def check_subscription(clinic_id: str = Query("default_clinic")):
  """فحص حالة الفترة التجريبية المجانية أو الاشتراك للعيادة"""
  try:
    conn = get_connection()
    cursor = conn.cursor()
    sub_info = get_subscription_status(cursor, clinic_id)
    conn.close()
    return {"subscription": sub_info}
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@app.post("/admin/activate-subscription")
def activate_subscription(payload: SubscriptionActivateModel):
  """تفعيل الاشتراك السنوي/الشهري أو الشراء عبر رمز التفعيل الخاص بالعيادة"""
  try:
    cid = payload.clinic_id.strip() or "default_clinic"
    expected_key = generate_license_key(cid)
    entered_key = payload.license_key.strip().upper()

    conn = get_connection()
    cursor = conn.cursor()
    ensure_clinic_exists(cursor, cid, payload.clinic_name or None)

    # يقبل الرمز المطابق للعيادة أو رمز التفعيل الرئيسي للمالك
    master_key = os.getenv("CLINIC_MASTER_KEY", "DENTAL-UNLOCK-2026").upper()
    if entered_key not in {expected_key, master_key}:
      conn.close()
      raise HTTPException(
          status_code=400,
          detail="رمز التفعيل غير صحيح لهذه العيادة.",
      )

    if payload.clinic_name.strip():
      cursor.execute(
          "UPDATE clinics SET clinic_name = ? WHERE clinic_id = ?",
          (payload.clinic_name.strip(), cid),
      )

    cursor.execute(
        """
            UPDATE clinics
            SET is_subscribed = 1, license_key = ?
            WHERE clinic_id = ?
            """,
        (entered_key, cid),
    )
    conn.commit()
    sub_info = get_subscription_status(cursor, cid)
    conn.close()
    return {
        "status": "success",
        "message": "تم تفعيل الاشتراك بنجاح وفتح النظام بالكامل.",
        "subscription": sub_info,
    }
  except HTTPException:
    raise
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@app.post("/patient-intake")
def receive_patient(data: PatientIntake):
  try:
    cid = (data.clinic_id or "default_clinic").strip()
    conn = get_connection()
    cursor = conn.cursor()
    require_active_subscription(cursor, cid)

    cursor.execute(
        """
            SELECT opening_time, closing_time, open_days
            FROM clinic_settings WHERE clinic_id = ? LIMIT 1
            """,
        (cid,),
    )
    settings_row = cursor.fetchone()
    open_days = parse_open_days(
        settings_row["open_days"] if settings_row else None
    )
    opening_time = (
        settings_row["opening_time"]
        if settings_row and settings_row["opening_time"]
        else "16:00"
    )
    closing_time = (
        settings_row["closing_time"]
        if settings_row and settings_row["closing_time"]
        else "21:00"
    )

    date_part, time_part = normalize_appointment_slot(data.appointment_date)
    if date_part and time_part:
      dt_obj = datetime.strptime(f"{date_part} {time_part}", "%Y-%m-%d %H:%M")
      clinic_day_idx = python_weekday_to_clinic_day(dt_obj.weekday())

      if clinic_day_idx not in open_days:
        conn.close()
        raise HTTPException(
            status_code=400,
            detail="اليوم المختار مغلق ولا يقع ضمن أيام عمل العيادة.",
        )

      if not (opening_time <= time_part < closing_time):
        conn.close()
        raise HTTPException(
            status_code=400,
            detail=(
                "الوقت المختار خارج ساعات عمل العيادة"
                f" ({opening_time} - {closing_time})."
            ),
        )

      cursor.execute(
          """
                SELECT id FROM appointments
                WHERE clinic_id = ?
                  AND appointment_date = ?
                  AND LOWER(TRIM(status)) != 'completed'
                """,
          (cid, f"{date_part} {time_part}"),
      )
      if cursor.fetchone():
        conn.close()
        raise HTTPException(
            status_code=409,
            detail=(
                "هذا الوقت محجوز مسبقاً من قِبل مريض آخر — يرجى اختيار وقت"
                " آخر متاح."
            ),
        )
      normalized_slot = f"{date_part} {time_part}"
    else:
      normalized_slot = data.appointment_date.strip()

    cursor.execute(
        """
            INSERT INTO appointments (
                clinic_id, full_name, phone, visited_before, prev_visit_reason,
                service, medical_notes, allergies, appointment_date, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'waiting')
            """,
        (
            cid,
            data.full_name.strip(),
            data.phone.strip(),
            data.visited_before.strip() or "لا",
            data.prev_visit_reason.strip() or "لا يوجد",
            data.service.strip(),
            data.medical_notes.strip() or "لا يوجد",
            data.allergies.strip() or "لا يوجد",
            normalized_slot,
        ),
    )
    appointment_id = cursor.lastrowid

    sync_initial_session_for_patient(
        cursor=cursor,
        clinic_id=cid,
        phone=data.phone,
        name=data.full_name,
        service=data.service,
        appt_date=normalized_slot,
    )

    cursor.execute(
        """
            SELECT duration_minutes FROM procedures
            WHERE clinic_id = ? AND service_name = ?
            """,
        (cid, data.service.strip()),
    )
    proc_row = cursor.fetchone()
    estimated_duration = proc_row["duration_minutes"] if proc_row else 30

    conn.commit()
    conn.close()
    return {
        "status": "success",
        "message": "Patient appointment saved successfully!",
        "appointment_id": appointment_id,
        "estimated_duration_minutes": estimated_duration,
    }
  except HTTPException:
    raise
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@app.get("/booking/availability")
def get_booking_availability(
    date: str = Query(..., description="YYYY-MM-DD"),
    clinic_id: str = Query("default_clinic"),
):
  try:
    cid = (clinic_id or "default_clinic").strip()
    conn = get_connection()
    cursor = conn.cursor()
    sub_info = get_subscription_status(cursor, cid)

    cursor.execute(
        """
            SELECT opening_time, closing_time, open_days
            FROM clinic_settings WHERE clinic_id = ? LIMIT 1
            """,
        (cid,),
    )
    row = cursor.fetchone()
    opening_time = row["opening_time"] if row else "16:00"
    closing_time = row["closing_time"] if row else "21:00"
    open_days = parse_open_days(row["open_days"] if row else None)

    cursor.execute(
        """
            SELECT id, service_name, duration_minutes
            FROM procedures WHERE clinic_id = ? ORDER BY id ASC
            """,
        (cid,),
    )
    procedures = [dict(p) for p in cursor.fetchall()]

    cursor.execute(
        """
            SELECT appointment_date FROM appointments
            WHERE clinic_id = ?
              AND appointment_date LIKE ?
              AND LOWER(TRIM(status)) != 'completed'
            """,
        (cid, f"{date}%"),
    )
    booked_times: List[str] = []
    for r in cursor.fetchall():
      _, t_part = normalize_appointment_slot(r["appointment_date"])
      if t_part:
        booked_times.append(t_part)

    conn.close()
    return {
        "clinic_id": cid,
        "clinic_name": sub_info["clinic_name"],
        "is_expired": sub_info["is_expired"],
        "date": date,
        "opening_time": opening_time,
        "closing_time": closing_time,
        "open_days": open_days,
        "booked_times": sorted(set(booked_times)),
        "procedures": procedures,
    }
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@app.post("/admin/set-hours")
def set_clinic_hours(settings: ClinicSettingsModel):
  try:
    cid = (settings.clinic_id or "default_clinic").strip()
    conn = get_connection()
    cursor = conn.cursor()
    require_active_subscription(cursor, cid)

    clean_days = sorted({
        int(d)
        for d in settings.open_days
        if isinstance(d, int) and 0 <= d <= 6
    })
    days_json = json.dumps(clean_days)
    auto_rem = 1 if settings.auto_reminder_enabled else 0
    hours_before = max(1, min(168, int(settings.reminder_hours_before)))

    cursor.execute(
        "SELECT id FROM clinic_settings WHERE clinic_id = ? LIMIT 1", (cid,)
    )
    row = cursor.fetchone()
    if row:
      cursor.execute(
          """
                UPDATE clinic_settings
                SET opening_time = ?, closing_time = ?, open_days = ?,
                    auto_reminder_enabled = ?, reminder_hours_before = ?
                WHERE clinic_id = ?
                """,
          (
              settings.opening_time,
              settings.closing_time,
              days_json,
              auto_rem,
              hours_before,
              cid,
          ),
      )
    else:
      cursor.execute(
          """
                INSERT INTO clinic_settings (
                    clinic_id, opening_time, closing_time, open_days,
                    auto_reminder_enabled, reminder_hours_before
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
          (
              cid,
              settings.opening_time,
              settings.closing_time,
              days_json,
              auto_rem,
              hours_before,
          ),
      )

    conn.commit()
    conn.close()
    return {
        "status": "success",
        "message": "Clinic settings updated successfully!",
        "clinic_id": cid,
        "opening_time": settings.opening_time,
        "closing_time": settings.closing_time,
        "open_days": clean_days,
        "auto_reminder_enabled": settings.auto_reminder_enabled,
        "reminder_hours_before": hours_before,
    }
  except HTTPException:
    raise
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@app.post("/admin/set-procedure")
def set_procedure_duration(proc: ProcedureModel):
  try:
    cid = (proc.clinic_id or "default_clinic").strip()
    conn = get_connection()
    cursor = conn.cursor()
    require_active_subscription(cursor, cid)

    cursor.execute(
        """
            INSERT INTO procedures (clinic_id, service_name, duration_minutes)
            VALUES (?, ?, ?)
            ON CONFLICT(clinic_id, service_name) DO UPDATE SET duration_minutes = excluded.duration_minutes
            """,
        (cid, proc.service_name, proc.duration_minutes),
    )

    conn.commit()
    conn.close()
    return {"status": "success"}
  except HTTPException:
    raise
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@app.get("/admin/appointments")
def get_appointments(clinic_id: str = Query("default_clinic")):
  try:
    cid = (clinic_id or "default_clinic").strip()
    conn = get_connection()
    cursor = conn.cursor()
    ensure_clinic_exists(cursor, cid)

    cursor.execute(
        """
            SELECT
                a.id,
                a.clinic_id,
                a.full_name,
                a.phone,
                a.visited_before,
                a.prev_visit_reason,
                a.service,
                a.medical_notes,
                a.allergies,
                a.appointment_date,
                a.status,
                a.created_at,
                COALESCE(p.duration_minutes, 30) AS estimated_duration,
                COALESCE(r.reminder_status, 'pending') AS reminder_status,
                COALESCE(r.sent_at, '') AS reminder_sent_at
            FROM appointments a
            LEFT JOIN procedures p
              ON a.service = p.service_name AND p.clinic_id = a.clinic_id
            LEFT JOIN appointment_reminders r
              ON r.appointment_id = a.id
            WHERE a.clinic_id = ?
            ORDER BY a.id ASC
            """,
        (cid,),
    )
    rows = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return {"appointments": rows}
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@app.patch("/admin/appointments/{appointment_id}/status")
def update_appointment_status(
    appointment_id: int, payload: AppointmentStatusModel
):
  try:
    cid = (payload.clinic_id or "default_clinic").strip()
    conn = get_connection()
    cursor = conn.cursor()
    require_active_subscription(cursor, cid)

    cursor.execute(
        "UPDATE appointments SET status = ? WHERE id = ? AND clinic_id = ?",
        (payload.status, appointment_id, cid),
    )
    if cursor.rowcount == 0:
      conn.close()
      raise HTTPException(status_code=404, detail="Appointment not found")

    conn.commit()
    conn.close()
    return {
        "status": "success",
        "appointment_id": appointment_id,
        "new_status": payload.status,
    }
  except HTTPException:
    raise
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@app.get("/admin/settings")
def get_clinic_settings(clinic_id: str = Query("default_clinic")):
  try:
    cid = (clinic_id or "default_clinic").strip()
    conn = get_connection()
    cursor = conn.cursor()
    sub_info = get_subscription_status(cursor, cid)

    cursor.execute(
        """
            SELECT opening_time, closing_time, open_days,
                   auto_reminder_enabled, reminder_hours_before
            FROM clinic_settings WHERE clinic_id = ? LIMIT 1
            """,
        (cid,),
    )
    hours_row = cursor.fetchone()
    if hours_row:
      hours = {
          "opening_time": hours_row["opening_time"],
          "closing_time": hours_row["closing_time"],
          "open_days": parse_open_days(hours_row["open_days"]),
          "auto_reminder_enabled": bool(hours_row["auto_reminder_enabled"]),
          "reminder_hours_before": int(hours_row["reminder_hours_before"] or 24),
      }
    else:
      hours = {
          "opening_time": "16:00",
          "closing_time": "21:00",
          "open_days": DEFAULT_OPEN_DAYS.copy(),
          "auto_reminder_enabled": True,
          "reminder_hours_before": 24,
      }

    cursor.execute(
        """
            SELECT id, service_name, duration_minutes
            FROM procedures WHERE clinic_id = ? ORDER BY id ASC
            """,
        (cid,),
    )
    procedures = [dict(row) for row in cursor.fetchall()]

    conn.close()
    return {
        "working_hours": hours,
        "procedures": procedures,
        "subscription": sub_info,
    }
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@app.get("/admin/patient-care")
def get_patient_care(
    phone: str = Query(..., min_length=1),
    clinic_id: str = Query("default_clinic"),
):
  try:
    cid = (clinic_id or "default_clinic").strip()
    clean_phone = phone.strip()
    conn = get_connection()
    cursor = conn.cursor()
    ensure_clinic_exists(cursor, cid)

    cursor.execute(
        """
            SELECT * FROM patient_care_plans
            WHERE clinic_id = ? AND patient_phone = ?
            """,
        (cid, clean_phone),
    )
    plan_row = cursor.fetchone()
    plan = dict(plan_row) if plan_row else None

    cursor.execute(
        """
            SELECT id, patient_phone, patient_name, session_number,
                   session_date, procedure_summary, session_status, notes, created_at
            FROM patient_sessions
            WHERE clinic_id = ? AND patient_phone = ?
            ORDER BY session_number ASC, id ASC
            """,
        (cid, clean_phone),
    )
    sessions = [dict(r) for r in cursor.fetchall()]

    conn.close()
    return {"care_plan": plan, "sessions": sessions}
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@app.post("/admin/patient-care/plan")
def save_patient_care_plan(payload: CarePlanSaveModel):
  try:
    cid = (payload.clinic_id or "default_clinic").strip()
    clean_phone = payload.patient_phone.strip()
    conn = get_connection()
    cursor = conn.cursor()
    require_active_subscription(cursor, cid)

    cursor.execute(
        """
            INSERT INTO patient_care_plans (
                clinic_id, patient_phone, patient_name, diagnosis_or_service,
                treatment_plan, xray_notes, medication_notes, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(clinic_id, patient_phone) DO UPDATE SET
                patient_name = excluded.patient_name,
                diagnosis_or_service = excluded.diagnosis_or_service,
                treatment_plan = excluded.treatment_plan,
                xray_notes = excluded.xray_notes,
                medication_notes = excluded.medication_notes,
                updated_at = CURRENT_TIMESTAMP
            """,
        (
            cid,
            clean_phone,
            payload.patient_name.strip(),
            payload.diagnosis_or_service.strip(),
            payload.treatment_plan.strip(),
            payload.xray_notes.strip(),
            payload.medication_notes.strip(),
        ),
    )

    conn.commit()
    conn.close()
    return {"status": "success", "message": "Care plan saved successfully."}
  except HTTPException:
    raise
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))


@app.post("/admin/patient-care/sessions")
def add_patient_session(payload: PatientSessionCreateModel):
  try:
    cid = (payload.clinic_id or "default_clinic").strip()
    clean_phone = payload.patient_phone.strip()
    conn = get_connection()
    cursor = conn.cursor()
    require_active_subscription(cursor, cid)

    cursor.execute(
        """
            SELECT COALESCE(MAX(session_number), 0) AS max_num
            FROM patient_sessions
            WHERE clinic_id = ? AND patient_phone = ?
            """,
        (cid, clean_phone),
    )
    next_num = int(cursor.fetchone()["max_num"] or 0) + 1

    cursor.execute(
        """
            INSERT INTO patient_sessions (
                clinic_id, patient_phone, patient_name, session_number,
                session_date, procedure_summary, session_status, notes
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
        (
            cid,
            clean_phone,
            payload.patient_name.strip(),
            next_num,
            payload.session_date.strip(),
            payload.procedure_summary.strip(),
            payload.session_status,
            payload.notes.strip(),
        ),
    )
    session_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return {
        "status": "success",
        "session_id": session_id,
        "session_number": next_num,
    }
  except HTTPException:
    raise
  except Exception as e:
    raise HTTPException(status_code=500, detail=str(e))