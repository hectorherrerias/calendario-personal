import hmac
import logging
from datetime import datetime, date, timedelta
from typing import List, Literal, Optional
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlmodel import Session, select, desc, func, or_

from pydantic import BaseModel
from backend import ics
from backend.config import settings, OVERRIDES_FILE
from backend.database import get_session
from backend.models import (
    Event, EventCreate, EventRead, EventSeries, EventUpdate,
    Task, TaskCreate, TaskRead, TaskUpdate,
    DailyNote, DailyNoteCreate, DailyNoteRead, DailyNoteUpdate,
    NotificationLog
)
from backend.notifier import dispatch_notification, format_event_notification, format_task_notification
from backend.recurrence import (
    TEMPLATE_FIELDS, clean_rule, close_series, later_events, local_naive, spawn_next_task,
    start_series, undo_next_task, update_template
)
from backend.scheduler import format_time_spanish, format_event_range_spanish, get_local_now

logger = logging.getLogger("routes")
router = APIRouter(prefix="/api")

# -------------------------------------------------------------
# SYSTEM & HEALTH ENDPOINTS
# -------------------------------------------------------------

@router.get("/health", tags=["System"])
def health_check():
    """Health check for Docker container and monitoring"""
    return {
        "status": "ok",
        "auth": bool(settings.APP_PASSWORD),
        "app": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "tz": settings.TZ,
        "server_time": get_local_now().isoformat()
    }

class SettingsUpdate(BaseModel):
    ntfy_topic: Optional[str] = None
    ntfy_server_url: Optional[str] = None
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    timezone: Optional[str] = None

@router.get("/settings", tags=["System"])
def get_system_settings():
    """Returns application configuration status (without exposing secrets)"""
    return {
        "timezone": settings.TZ,
        "scheduler_interval_minutes": settings.SCHEDULER_INTERVAL_MINUTES,
        "ntfy_configured": bool(settings.NTFY_TOPIC),
        "ntfy_topic": settings.NTFY_TOPIC if settings.NTFY_TOPIC else None,
        "ntfy_server": settings.NTFY_SERVER_URL,
        "telegram_configured": bool(settings.TELEGRAM_BOT_TOKEN and settings.TELEGRAM_CHAT_ID),
        "telegram_chat_id": settings.TELEGRAM_CHAT_ID if settings.TELEGRAM_CHAT_ID else None,
        "app_url": settings.APP_URL,
        "local_time": get_local_now().strftime("%Y-%m-%d %H:%M:%S")
    }

@router.post("/settings", tags=["System"])
def update_system_settings(settings_in: SettingsUpdate):
    """Updates settings in memory and persists them to data/settings.env (survives rebuilds)"""
    env_path = OVERRIDES_FILE

    # Read existing overrides
    env_lines = {}
    if env_path.exists():
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        env_lines[k.strip()] = v.strip()
        except Exception as e:
            logger.warning(f"Error leyendo .env existente: {e}")
            
    if settings_in.ntfy_topic is not None:
        val = settings_in.ntfy_topic.strip()
        settings.NTFY_TOPIC = val
        env_lines["NTFY_TOPIC"] = val
        
    if settings_in.ntfy_server_url is not None:
        val = settings_in.ntfy_server_url.strip() or "https://ntfy.sh"
        settings.NTFY_SERVER_URL = val
        env_lines["NTFY_SERVER_URL"] = val
        
    if settings_in.telegram_bot_token is not None:
        val = settings_in.telegram_bot_token.strip()
        settings.TELEGRAM_BOT_TOKEN = val
        env_lines["TELEGRAM_BOT_TOKEN"] = val
        
    if settings_in.telegram_chat_id is not None:
        val = settings_in.telegram_chat_id.strip()
        settings.TELEGRAM_CHAT_ID = val
        env_lines["TELEGRAM_CHAT_ID"] = val
        
    if settings_in.timezone is not None:
        val = settings_in.timezone.strip() or "Europe/Madrid"
        settings.TZ = val
        env_lines["TZ"] = val

    try:
        with open(env_path, "w", encoding="utf-8") as f:
            f.write("# Ajustes guardados desde la interfaz web (tienen prioridad sobre .env)\n")
            for k, v in env_lines.items():
                f.write(f"{k}={v}\n")
    except Exception as e:
        logger.error(f"Error escribiendo en .env: {e}")

    logger.info("Configuración de notificaciones actualizada correctamente.")
    return get_system_settings()

@router.post("/settings/test-notification", tags=["System"])
async def trigger_test_notification(
    title: str = "🧪 Notificación de Prueba",
    message: str = "¡Funciona perfectamente! Tu Calendario Personal está conectado con tu iPhone.",
    priority: str = "high"
):
    """Sends an immediate test push notification to verify iOS delivery"""
    result = await dispatch_notification(
        title=title,
        message=message,
        priority=priority,
        tags=["white_check_mark", "iphone", "calendar"],
        trigger_type="manual_test"
    )
    if not result.get("success"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result.get("error", "Error al enviar notificación de prueba. Revisa la configuración en .env")
        )
    return {"message": "Notificación de prueba enviada exitosamente", "result": result}


# -------------------------------------------------------------
# EVENT CRUD ENDPOINTS (Soporte Multidía y Rango de Fechas)
# -------------------------------------------------------------

@router.get("/events", response_model=List[EventRead], tags=["Events"])
def list_events(
    start_date: Optional[datetime] = Query(None, description="Filter events overlapping on or after date"),
    end_date: Optional[datetime] = Query(None, description="Filter events overlapping on or before date"),
    category: Optional[str] = Query(None, description="Filter by category"),
    search: Optional[str] = Query(None, description="Search term in title or description"),
    session: Session = Depends(get_session)
):
    """List all events with multi-day range overlap filtering"""
    stmt = select(Event)
    
    # Overlap logic for multi-day events:
    # An event overlaps [start_date, end_date] if:
    # event.start_time <= end_date AND effective_end >= start_date
    if start_date:
        effective_end = func.coalesce(Event.end_date, Event.end_time, Event.start_time)
        stmt = stmt.where(effective_end >= start_date)
    if end_date:
        stmt = stmt.where(Event.start_time <= end_date)
        
    if category and category.lower() != "todas":
        stmt = stmt.where(Event.category == category)
    if search:
        search_fmt = f"%{search}%"
        stmt = stmt.where((Event.title.ilike(search_fmt)) | (Event.description.ilike(search_fmt)) | (Event.location.ilike(search_fmt)))
        
    stmt = stmt.order_by(Event.start_time.asc())
    events = session.exec(stmt).all()
    return events

@router.get("/events/{event_id}", response_model=EventRead, tags=["Events"])
def get_event(event_id: int, session: Session = Depends(get_session)):
    """Get single event details by ID"""
    event = session.get(Event, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Evento no encontrado")
    return event

def _naive(dt: Optional[datetime]) -> Optional[datetime]:
    return dt.replace(tzinfo=None) if dt and dt.tzinfo else dt


def ensure_end_after_start(start: Optional[datetime], end: Optional[datetime]) -> None:
    """An event cannot end before it starts (the calendar would show it with 0 days)"""
    if start and end and _naive(end) < _naive(start):
        raise HTTPException(status_code=422, detail="La fecha de fin no puede ser anterior a la de inicio.")


@router.post("/events", response_model=EventRead, status_code=status.HTTP_201_CREATED, tags=["Events"])
def create_event(event_in: EventCreate, session: Session = Depends(get_session)):
    """Create a new event with optional multi-day range"""
    event = Event.model_validate(event_in)
    event.start_time = local_naive(event.start_time)
    event.end_time = local_naive(event.end_time)
    event.end_date = local_naive(event.end_date)
    event.repeat_until = local_naive(event.repeat_until)
    event.recurrence = valid_rule(event.recurrence)
    event.reminder_minutes = valid_reminder(event.reminder_minutes)
    if not event.recurrence:
        event.repeat_until = None

    # Keep end_time and end_date in sync for cross-compatibility
    if event.end_date and not event.end_time:
        event.end_time = event.end_date
    elif event.end_time and not event.end_date:
        event.end_date = event.end_time
    ensure_end_after_start(event.start_time, event.end_date or event.end_time)
    ensure_until_after_start(event)

    event.created_at = datetime.utcnow()
    event.updated_at = datetime.utcnow()

    session.add(event)
    session.flush()
    if event.recurrence:
        start_series(session, event)
    session.commit()
    session.refresh(event)
    logger.info(f"Evento creado: #{event.id} (repetición: {event.recurrence or 'no'})")
    return event

def valid_rule(rule: Optional[str]) -> Optional[str]:
    try:
        return clean_rule(rule)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


def valid_reminder(minutes: Optional[int]) -> Optional[int]:
    if not minutes:
        return None
    if not 0 < minutes <= 7 * 24 * 60:
        raise HTTPException(status_code=422, detail="El aviso puede ser como mucho 7 días antes.")
    return minutes


def ensure_until_after_start(event: Event) -> None:
    if event.recurrence and event.repeat_until and event.repeat_until.date() < event.start_time.date():
        raise HTTPException(status_code=422, detail="La repetición no puede terminar antes de empezar.")


@router.put("/events/{event_id}", response_model=EventRead, tags=["Events"])
def update_event(
    event_id: int,
    event_update: EventUpdate,
    scope: Literal["one", "following"] = Query("one", description="En una serie: solo este, o este y los siguientes"),
    session: Session = Depends(get_session)
):
    """Update an existing event (optionally with the following ones of its series)"""
    event = session.get(Event, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Evento no encontrado")

    update_data = event_update.model_dump(exclude_unset=True)
    for key in ("start_time", "end_time", "end_date", "repeat_until"):
        if key in update_data:
            update_data[key] = local_naive(update_data[key])
    if update_data.get("start_time", event.start_time) is None:
        update_data.pop("start_time")

    # Moving only the start keeps the length of the event
    old_end = event.end_date or event.end_time
    if "start_time" in update_data and old_end and not {"end_time", "end_date"} & update_data.keys():
        update_data["end_time"] = old_end + (update_data["start_time"] - event.start_time)

    # Sync end_time and end_date
    if "end_date" in update_data and "end_time" not in update_data:
        update_data["end_time"] = update_data["end_date"]
    elif "end_time" in update_data and "end_date" not in update_data:
        update_data["end_date"] = update_data["end_time"]
    ensure_end_after_start(
        update_data.get("start_time", event.start_time),
        update_data.get("end_date", event.end_date) or update_data.get("end_time", event.end_time),
    )
    if "recurrence" in update_data:
        update_data["recurrence"] = valid_rule(update_data["recurrence"])
    if "reminder_minutes" in update_data:
        update_data["reminder_minutes"] = valid_reminder(update_data["reminder_minutes"])
        if update_data["reminder_minutes"] != event.reminder_minutes:
            update_data.setdefault("notified_reminder", False)

    in_series = event.series_id is not None
    if in_series and scope == "one":
        # Changing one occurrence never touches the rule of the series
        update_data.pop("recurrence", None)
        update_data.pop("repeat_until", None)

    old_start = event.start_time
    old_shape = (event.start_time, event.end_date, event.recurrence, event.repeat_until)

    # If the start_time changes, reset notification flags if in the future
    if update_data.get("start_time", old_start) != old_start:
        if update_data["start_time"] > get_local_now().replace(tzinfo=None):
            for flag in ("notified_7d", "notified_1d", "notified_day", "notified_reminder"):
                update_data.setdefault(flag, False)

    for key, val in update_data.items():
        setattr(event, key, val)
    if not event.recurrence:
        event.repeat_until = None
    ensure_until_after_start(event)
    event.updated_at = datetime.utcnow()
    session.add(event)

    new_shape = (event.start_time, event.end_date, event.recurrence, event.repeat_until)
    if in_series and scope == "following":
        if new_shape == old_shape:
            # Same dates: only copy the text, colour, reminder... to the following ones
            for other in later_events(session, event, old_start):
                for key in TEMPLATE_FIELDS:
                    if key in update_data:
                        setattr(other, key, update_data[key])
                if "notified_reminder" in update_data:
                    other.notified_reminder = False
                other.updated_at = event.updated_at
                session.add(other)
            update_template(session, event)
        else:
            # New dates: the old series ends before this one and a new series starts here
            old_series = event.series_id
            for other in later_events(session, event, old_start):
                session.delete(other)
            event.series_id = None
            session.flush()
            close_series(session, old_series, old_start - timedelta(days=1))
            if event.recurrence:
                start_series(session, event)
    elif not in_series and event.recurrence:
        start_series(session, event)

    session.commit()
    session.refresh(event)
    logger.info(f"Evento actualizado: #{event.id} ({scope})")
    return event

@router.delete("/events/{event_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Events"])
def delete_event(
    event_id: int,
    scope: Literal["one", "following", "all"] = Query("one", description="En una serie: solo este, este y los siguientes, o todos"),
    session: Session = Depends(get_session)
):
    """Delete an event (optionally with more occurrences of its series)"""
    event = session.get(Event, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Evento no encontrado")

    if event.series_id and scope == "following":
        for other in later_events(session, event, event.start_time):
            session.delete(other)
        close_series(session, event.series_id, event.start_time - timedelta(days=1))
    elif event.series_id and scope == "all":
        for other in session.exec(select(Event).where(Event.series_id == event.series_id, Event.id != event.id)).all():
            session.delete(other)
        series = session.get(EventSeries, event.series_id)
        if series:
            session.delete(series)
    session.delete(event)
    session.commit()
    logger.info(f"Evento eliminado: #{event_id} ({scope})")
    return None

@router.post("/events/{event_id}/trigger-notify", tags=["Events"])
async def force_event_notification(event_id: int, session: Session = Depends(get_session)):
    """Manually dispatch instant push notification for this event"""
    event = session.get(Event, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Evento no encontrado")
        
    try:
        tz = ZoneInfo(settings.TZ)
    except Exception:
        tz = ZoneInfo("Europe/Madrid")
        
    if event.start_time.tzinfo is None:
        event_local = event.start_time.replace(tzinfo=tz)
    else:
        event_local = event.start_time.astimezone(tz)
        
    effective_end = event.end_date or event.end_time
    end_local = None
    if effective_end:
        if effective_end.tzinfo is None:
            end_local = effective_end.replace(tzinfo=tz)
        else:
            end_local = effective_end.astimezone(tz)
        
    time_str = format_event_range_spanish(event_local, end_local, event.all_day)
    title, body, priority, tags = format_event_notification(
        event_title=event.title,
        event_time_str=time_str,
        trigger_label="day",
        description=event.description,
        location=event.location,
        category=event.category
    )
    
    res = await dispatch_notification(
        title=f"🔔 [Recordatorio] {title}",
        message=body,
        priority=priority,
        tags=tags,
        event_id=event.id,
        trigger_type="manual_event"
    )
    return {"message": "Notificación manual disparada", "result": res}


# -------------------------------------------------------------
# CALENDARIO .ICS: descargar, suscribirse desde el iPhone e importar
# -------------------------------------------------------------

ICS_HEADERS = {"Content-Disposition": 'attachment; filename="calendario-personal.ics"', "Cache-Control": "no-store"}


def _ics(session: Session) -> str:
    return ics.export(list(session.exec(select(Event).order_by(Event.start_time)).all()))


@router.get("/calendar.ics", tags=["Calendario .ics"])
def download_ics(session: Session = Depends(get_session)):
    """Todos los eventos en un archivo que abren iPhone, Google Calendar y Outlook"""
    return Response(_ics(session), media_type="text/calendar; charset=utf-8", headers=ICS_HEADERS)


@router.get("/ics/{token}.ics", tags=["Calendario .ics"])
def subscribed_ics(token: str, session: Session = Depends(get_session)):
    """Enlace privado de solo lectura para suscribirse. Sin activar no existe."""
    current = ics.link_token()
    if not current or not hmac.compare_digest(token.encode(), current.encode()):
        raise HTTPException(status_code=404, detail="No encontrado")
    return Response(_ics(session), media_type="text/calendar; charset=utf-8", headers={"Cache-Control": "no-store"})


@router.get("/ics-link", tags=["Calendario .ics"])
def get_ics_link():
    token = ics.link_token()
    return {"path": f"/api/ics/{token}.ics" if token else None}


@router.post("/ics-link", tags=["Calendario .ics"])
def create_ics_link():
    """Crea el enlace; si ya había uno, deja de valer"""
    return {"path": f"/api/ics/{ics.create_link()}.ics"}


@router.delete("/ics-link", status_code=status.HTTP_204_NO_CONTENT, tags=["Calendario .ics"])
def delete_ics_link():
    ics.remove_link()
    return None


class IcsImport(BaseModel):
    text: str
    category: str = "General"
    dry_run: bool = True


@router.post("/import-ics", tags=["Calendario .ics"])
def import_ics(data: IcsImport, session: Session = Depends(get_session)):
    """Importa un .ics. Con dry_run solo cuenta lo que se añadiría. No duplica eventos."""
    if len(data.text) > 5_000_000:
        raise HTTPException(status_code=413, detail="El archivo es demasiado grande.")
    if "BEGIN:VCALENDAR" not in data.text:
        raise HTTPException(status_code=422, detail="Eso no es un archivo de calendario (.ics).")
    return ics.import_events(session, data.text, data.category.strip() or "General", data.dry_run)


# -------------------------------------------------------------
# TASK CRUD ENDPOINTS (Checklist / To-Do & Hábitos)
# -------------------------------------------------------------

@router.get("/tasks", response_model=List[TaskRead], tags=["Tasks"])
def list_tasks(
    completed: Optional[bool] = Query(None, description="Filter by completion status"),
    priority: Optional[str] = Query(None, description="Filter by priority: low, medium, high"),
    category: Optional[str] = Query(None, description="Filter by category"),
    date: Optional[str] = Query(None, description="Filter tasks due on date (YYYY-MM-DD)"),
    search: Optional[str] = Query(None, description="Search term in title or description"),
    session: Session = Depends(get_session)
):
    """List tasks with status, priority, category, and date filters"""
    stmt = select(Task)
    
    if completed is not None:
        stmt = stmt.where(Task.completed == completed)
    if priority and priority.lower() != "todas":
        stmt = stmt.where(Task.priority == priority.lower())
    if category and category.lower() != "todas":
        stmt = stmt.where(Task.category_id == category)
    if search:
        search_fmt = f"%{search}%"
        stmt = stmt.where((Task.title.ilike(search_fmt)) | (Task.description.ilike(search_fmt)))
    if date:
        # Match due_date on specific day "YYYY-MM-DD"
        try:
            d_start = datetime.strptime(f"{date} 00:00:00", "%Y-%m-%d %H:%M:%S")
            d_end = datetime.strptime(f"{date} 23:59:59", "%Y-%m-%d %H:%M:%S")
            stmt = stmt.where(Task.due_date >= d_start, Task.due_date <= d_end)
        except Exception:
            pass

    # Order: pending first, then by due_date ascending (nulls last), then created_at desc
    stmt = stmt.order_by(Task.completed.asc(), Task.due_date.asc().nulls_last(), Task.created_at.desc())
    tasks = session.exec(stmt).all()
    return tasks

@router.get("/tasks/{task_id}", response_model=TaskRead, tags=["Tasks"])
def get_task(task_id: int, session: Session = Depends(get_session)):
    """Get single task details by ID"""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Tarea no encontrada")
    return task

@router.post("/tasks", response_model=TaskRead, status_code=status.HTTP_201_CREATED, tags=["Tasks"])
def create_task(task_in: TaskCreate, session: Session = Depends(get_session)):
    """Create a new task"""
    task = Task.model_validate(task_in)
    task.due_date = local_naive(task.due_date)
    task.recurrence = valid_rule(task.recurrence)
    task.recur_day = task.due_date.day if task.recurrence and task.due_date else None
    task.created_at = datetime.utcnow()
    if task.completed:
        task.completed_at = datetime.utcnow()
        
    session.add(task)
    session.commit()
    session.refresh(task)
    logger.info(f"Tarea creada: #{task.id} - '{task.title}' (Prioridad: {task.priority})")
    return task

@router.put("/tasks/{task_id}", response_model=TaskRead, tags=["Tasks"])
def update_task(task_id: int, task_update: TaskUpdate, session: Session = Depends(get_session)):
    """Update task details"""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Tarea no encontrada")

    update_data = task_update.model_dump(exclude_unset=True)
    if "due_date" in update_data:
        update_data["due_date"] = local_naive(update_data["due_date"])
    if "recurrence" in update_data:
        update_data["recurrence"] = valid_rule(update_data["recurrence"])
    was_completed = task.completed
    
    # Handle completion status timestamps
    if "completed" in update_data:
        if update_data["completed"] and not task.completed:
            update_data["completed_at"] = datetime.utcnow()
        elif not update_data["completed"] and task.completed:
            update_data["completed_at"] = None
            update_data["notified"] = False

    # If due date changed to future, reset notified
    if "due_date" in update_data and update_data["due_date"] != task.due_date:
        update_data.setdefault("notified", False)

    for key, val in update_data.items():
        setattr(task, key, val)
    if "due_date" in update_data or "recurrence" in update_data:
        task.recur_day = task.due_date.day if task.recurrence and task.due_date else None
    if task.completed and not was_completed:
        spawn_next_task(session, task)
    elif was_completed and not task.completed:
        undo_next_task(session, task)

    session.add(task)
    session.commit()
    session.refresh(task)
    logger.info(f"Tarea actualizada: #{task.id} - '{task.title}' (Completada: {task.completed})")
    return task

@router.patch("/tasks/{task_id}/toggle", response_model=TaskRead, tags=["Tasks"])
def toggle_task_completed(task_id: int, session: Session = Depends(get_session)):
    """Quick toggle completion status for a task"""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Tarea no encontrada")

    task.completed = not task.completed
    if task.completed:
        task.completed_at = datetime.utcnow()
        spawn_next_task(session, task)
    else:
        task.completed_at = None
        task.notified = False
        undo_next_task(session, task)

    session.add(task)
    session.commit()
    session.refresh(task)
    logger.info(f"Tarea toggleada: #{task.id} - completada={task.completed}")
    return task

@router.delete("/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Tasks"])
def delete_task(task_id: int, session: Session = Depends(get_session)):
    """Delete a task"""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Tarea no encontrada")

    for parent in session.exec(select(Task).where(Task.next_task_id == task_id)).all():
        parent.next_task_id = None
        session.add(parent)
    session.delete(task)
    session.commit()
    logger.info(f"Tarea eliminada: #{task_id}")
    return None

@router.post("/tasks/{task_id}/trigger-notify", tags=["Tasks"])
async def force_task_notification(task_id: int, session: Session = Depends(get_session)):
    """Manually dispatch instant push notification for this task"""
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Tarea no encontrada")

    try:
        tz = ZoneInfo(settings.TZ)
    except Exception:
        tz = ZoneInfo("Europe/Madrid")

    time_str = None
    if task.due_date:
        if task.due_date.tzinfo is None:
            task_local = task.due_date.replace(tzinfo=tz)
        else:
            task_local = task.due_date.astimezone(tz)
        time_str = format_time_spanish(task_local, all_day=False)

    title, body, priority, tags = format_task_notification(
        task_title=task.title,
        due_time_str=time_str,
        priority=task.priority,
        description=task.description,
        category=task.category_id
    )

    res = await dispatch_notification(
        title=f"🔔 [Recordatorio Tarea] {title}",
        message=body,
        priority=priority,
        tags=tags,
        task_id=task.id,
        trigger_type="manual_task"
    )
    return {"message": "Notificación manual de tarea enviada", "result": res}


# -------------------------------------------------------------
# JOURNAL & DAILY NOTE ENDPOINTS (Bitácora / Registro Diario)
# -------------------------------------------------------------

@router.get("/journal", response_model=List[DailyNoteRead], tags=["Journal"])
def list_journal_entries(limit: int = 60, session: Session = Depends(get_session)):
    """List recent daily journal entries ordered by date descending"""
    stmt = select(DailyNote).order_by(desc(DailyNote.date)).limit(limit)
    return session.exec(stmt).all()

@router.get("/journal/{date_str}", response_model=DailyNoteRead, tags=["Journal"])
def get_journal_entry(date_str: str, session: Session = Depends(get_session)):
    """Get journal / daily note for a specific date (YYYY-MM-DD)"""
    stmt = select(DailyNote).where(DailyNote.date == date_str)
    entry = session.exec(stmt).first()
    if not entry:
        # Return empty virtual entry if not saved yet
        return DailyNoteRead(
            id=0,
            date=date_str,
            content="",
            summary=None,
            mood=None,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow()
        )
    return entry

@router.put("/journal/{date_str}", response_model=DailyNoteRead, tags=["Journal"])
def upsert_journal_entry(date_str: str, note_in: DailyNoteUpdate, session: Session = Depends(get_session)):
    """Create or update daily note / journal entry for a specific date"""
    stmt = select(DailyNote).where(DailyNote.date == date_str)
    entry = session.exec(stmt).first()

    now = datetime.utcnow()
    if not entry:
        entry = DailyNote(
            date=date_str,
            content=note_in.content or "",
            summary=note_in.summary,
            mood=note_in.mood,
            created_at=now,
            updated_at=now
        )
        session.add(entry)
    else:
        if note_in.content is not None:
            entry.content = note_in.content
        if note_in.summary is not None:
            entry.summary = note_in.summary
        if note_in.mood is not None:
            entry.mood = note_in.mood
        entry.updated_at = now
        session.add(entry)

    session.commit()
    session.refresh(entry)
    logger.info(f"Bitácora guardada para {date_str} ({len(entry.content)} caracteres)")
    return entry

@router.delete("/journal/{date_str}", status_code=status.HTTP_204_NO_CONTENT, tags=["Journal"])
def delete_journal_entry(date_str: str, session: Session = Depends(get_session)):
    """Delete a daily journal entry"""
    stmt = select(DailyNote).where(DailyNote.date == date_str)
    entry = session.exec(stmt).first()
    if entry:
        session.delete(entry)
        session.commit()
    return None


# -------------------------------------------------------------
# NOTIFICATION LOGS
# -------------------------------------------------------------

@router.get("/logs", response_model=List[NotificationLog], tags=["Logs"])
def list_notification_logs(limit: int = 50, session: Session = Depends(get_session)):
    """Get history of dispatched notifications"""
    stmt = select(NotificationLog).order_by(desc(NotificationLog.sent_at)).limit(limit)
    return session.exec(stmt).all()
