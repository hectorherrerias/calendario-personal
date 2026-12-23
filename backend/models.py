from datetime import datetime, timezone
from typing import Optional
from sqlalchemy import DateTime  # hora local sin zona; el tipo por defecto de sqlmodel la guardaría en UTC
from sqlmodel import SQLModel, Field

# =====================================================================
# EVENT MODELS (Soporte Rango de Fechas / Multidía)
# =====================================================================

class EventBase(SQLModel):
    title: str
    description: Optional[str] = None
    start_time: datetime = Field(sa_type=DateTime)
    end_time: Optional[datetime] = Field(default=None, sa_type=DateTime)
    end_date: Optional[datetime] = Field(default=None, sa_type=DateTime)
    all_day: bool = False
    category: str = "General"
    color: str = "#6366f1"
    location: Optional[str] = None
    # Repetición: daily, weekly, biweekly, monthly, yearly (vacío = no se repite)
    recurrence: Optional[str] = None
    repeat_until: Optional[datetime] = Field(default=None, sa_type=DateTime)
    # Aviso extra tantos minutos antes de empezar
    reminder_minutes: Optional[int] = None

class Event(EventBase, table=True):
    __tablename__ = "events"

    id: Optional[int] = Field(default=None, primary_key=True)
    
    # Notification tracking flags
    notified_7d: bool = Field(default=False, index=True)
    notified_1d: bool = Field(default=False, index=True)
    notified_day: bool = Field(default=False, index=True)
    notified_reminder: bool = Field(default=False)
    series_id: Optional[int] = Field(default=None, index=True)
    
    # Timestamps
    created_at: datetime = Field(sa_type=DateTime, default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(sa_type=DateTime, default_factory=lambda: datetime.now(timezone.utc))

class EventSeries(SQLModel, table=True):
    """Regla y plantilla de los eventos que se repiten (ver backend/recurrence.py)"""
    __tablename__ = "event_series"

    id: Optional[int] = Field(default=None, primary_key=True)
    recurrence: str
    until: Optional[datetime] = Field(default=None, sa_type=DateTime)
    anchor_start: datetime = Field(sa_type=DateTime)
    last_generated: datetime = Field(sa_type=DateTime)
    template: str

class EventCreate(EventBase):
    pass

class EventUpdate(SQLModel):
    title: Optional[str] = None
    description: Optional[str] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    end_date: Optional[datetime] = None
    all_day: Optional[bool] = None
    category: Optional[str] = None
    color: Optional[str] = None
    location: Optional[str] = None
    recurrence: Optional[str] = None
    repeat_until: Optional[datetime] = None
    reminder_minutes: Optional[int] = None
    notified_7d: Optional[bool] = None
    notified_1d: Optional[bool] = None
    notified_day: Optional[bool] = None

class EventRead(EventBase):
    id: int
    notified_7d: bool
    notified_1d: bool
    notified_day: bool
    series_id: Optional[int] = None
    created_at: datetime
    updated_at: datetime


# =====================================================================
# TASK MODELS (Módulo de Tareas / Checklist / To-Do)
# =====================================================================

class TaskBase(SQLModel):
    title: str
    description: Optional[str] = None
    due_date: Optional[datetime] = Field(default=None, sa_type=DateTime)
    completed: bool = False
    priority: str = "medium"  # "low", "medium", "high"
    category_id: Optional[str] = "General"
    color: Optional[str] = "#6366f1"
    # Al completarla se crea la siguiente: daily, weekly, biweekly, monthly, yearly
    recurrence: Optional[str] = None

class Task(TaskBase, table=True):
    __tablename__ = "tasks"

    id: Optional[int] = Field(default=None, primary_key=True)
    
    # Push notification tracking flag
    notified: bool = Field(default=False, index=True)

    # Timestamps
    created_at: datetime = Field(sa_type=DateTime, default_factory=lambda: datetime.now(timezone.utc))
    completed_at: Optional[datetime] = Field(default=None, sa_type=DateTime)

    # Repetición: la tarea creada al completar esta y el día del mes original (31 → 28 → 31)
    next_task_id: Optional[int] = None
    recur_day: Optional[int] = None

class TaskCreate(TaskBase):
    pass

class TaskUpdate(SQLModel):
    title: Optional[str] = None
    description: Optional[str] = None
    due_date: Optional[datetime] = None
    completed: Optional[bool] = None
    priority: Optional[str] = None
    category_id: Optional[str] = None
    color: Optional[str] = None
    recurrence: Optional[str] = None
    notified: Optional[bool] = None
    completed_at: Optional[datetime] = None

class TaskRead(TaskBase):
    id: int
    notified: bool
    created_at: datetime
    completed_at: Optional[datetime] = None


# =====================================================================
# JOURNAL / DAILY NOTE MODELS (Bitácora / Registro Diario)
# =====================================================================

class DailyNoteBase(SQLModel):
    date: str = Field(index=True, unique=True)  # Formato "YYYY-MM-DD"
    content: str = ""
    summary: Optional[str] = None
    mood: Optional[str] = None

class DailyNote(DailyNoteBase, table=True):
    __tablename__ = "daily_notes"

    id: Optional[int] = Field(default=None, primary_key=True)
    created_at: datetime = Field(sa_type=DateTime, default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(sa_type=DateTime, default_factory=lambda: datetime.now(timezone.utc))

class DailyNoteCreate(DailyNoteBase):
    pass

class DailyNoteUpdate(SQLModel):
    content: Optional[str] = None
    summary: Optional[str] = None
    mood: Optional[str] = None

class DailyNoteRead(DailyNoteBase):
    id: int
    created_at: datetime
    updated_at: datetime


# =====================================================================
# NOTIFICATION LOGS
# =====================================================================

class NotificationLog(SQLModel, table=True):
    __tablename__ = "notification_logs"

    id: Optional[int] = Field(default=None, primary_key=True)
    event_id: Optional[int] = Field(default=None, index=True)
    task_id: Optional[int] = Field(default=None, index=True)
    trigger_type: str  # "7d", "1d", "day", "task_due", "manual_test", "manual_event", "manual_task"
    channel: str       # "ntfy", "telegram", "both"
    title: str
    message: str
    status: str        # "sent", "failed"
    error_details: Optional[str] = None
    sent_at: datetime = Field(sa_type=DateTime, default_factory=lambda: datetime.now(timezone.utc))
