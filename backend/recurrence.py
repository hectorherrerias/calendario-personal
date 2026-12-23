"""Eventos que se repiten y tareas que se repiten.

Cada repetición se guarda como un evento normal, así los avisos, la búsqueda, el briefing y Jarvis
funcionan igual con ellas. La serie (`event_series`) recuerda la regla y la plantilla, y un trabajo diario
va creando las siguientes repeticiones. Una repetición borrada a mano no vuelve a aparecer.
"""
import calendar
import json
import logging
from datetime import datetime, timedelta
from typing import Iterator, Optional
from zoneinfo import ZoneInfo

from sqlmodel import Session, select

from backend.config import settings
from backend.models import Event, EventSeries, Task

logger = logging.getLogger("recurrence")

RULES = ("daily", "weekly", "biweekly", "monthly", "yearly")
# Hasta cuándo se crean repeticiones por adelantado
HORIZON_DAYS = {"daily": 90, "weekly": 365, "biweekly": 365, "monthly": 730, "yearly": 1096}
TEMPLATE_FIELDS = ("title", "description", "all_day", "category", "color", "location", "reminder_minutes")


def clean_rule(rule: Optional[str]) -> Optional[str]:
    """None si no se repite; ValueError si la regla no existe"""
    if rule is None or rule in ("", "none"):
        return None
    if rule not in RULES:
        raise ValueError(f"Repetición no válida: {rule}")
    return rule


def local_naive(dt: Optional[datetime]) -> Optional[datetime]:
    """Las fechas se guardan en hora local sin zona"""
    if dt is None or dt.tzinfo is None:
        return dt
    try:
        tz = ZoneInfo(settings.TZ)
    except Exception:
        tz = ZoneInfo("Europe/Madrid")
    return dt.astimezone(tz).replace(tzinfo=None)


def _now() -> datetime:
    return local_naive(datetime.now(ZoneInfo("UTC")))


def _add_months(anchor: datetime, months: int, day: Optional[int] = None) -> datetime:
    y, m = divmod(anchor.year * 12 + anchor.month - 1 + months, 12)
    last = calendar.monthrange(y, m + 1)[1]
    return anchor.replace(year=y, month=m + 1, day=min(day or anchor.day, last))


def nth(anchor: datetime, rule: str, n: int, day: Optional[int] = None) -> datetime:
    """Repetición n contada SIEMPRE desde la primera: el día 31 no se convierte en 28 para siempre"""
    if rule == "daily":
        return anchor + timedelta(days=n)
    if rule == "weekly":
        return anchor + timedelta(weeks=n)
    if rule == "biweekly":
        return anchor + timedelta(weeks=2 * n)
    return _add_months(anchor, n * (12 if rule == "yearly" else 1), day)


def occurrences(anchor: datetime, rule: str, after: datetime, limit: datetime) -> Iterator[datetime]:
    """Fechas de la serie con after < fecha <= limit"""
    n = 1
    while True:
        dt = nth(anchor, rule, n)
        if dt > limit:
            return
        if dt > after:
            yield dt
        n += 1


def _limit(series: EventSeries) -> datetime:
    limit = max(_now(), series.anchor_start) + timedelta(days=HORIZON_DAYS[series.recurrence])
    if series.until:
        limit = min(limit, series.until.replace(hour=23, minute=59, second=59))
    return limit


def _quiet_flags(rule: str) -> dict:
    """Sin avisos absurdos: nada de «faltan 7 días» en algo semanal ni «mañana» en algo diario"""
    return {"notified_7d": rule != "yearly", "notified_1d": rule == "daily"}


def fill_series(session: Session, series: EventSeries) -> int:
    """Crea las repeticiones que faltan hasta el horizonte. No hace commit."""
    tpl = json.loads(series.template)
    minutes = tpl.pop("duration_minutes", None)
    created = 0
    # Si la primera fecha es muy antigua, no llena el pasado: solo el último año
    after = max(series.last_generated, _now() - timedelta(days=366))
    for start in occurrences(series.anchor_start, series.recurrence, after, _limit(series)):
        end = start + timedelta(minutes=minutes) if minutes is not None else None
        session.add(Event(
            **tpl, start_time=start, end_time=end, end_date=end, series_id=series.id,
            recurrence=series.recurrence, repeat_until=series.until, **_quiet_flags(series.recurrence)
        ))
        series.last_generated = start
        created += 1
    session.add(series)
    return created


def _template(event: Event) -> str:
    tpl = {f: getattr(event, f) for f in TEMPLATE_FIELDS}
    end = event.end_date or event.end_time
    tpl["duration_minutes"] = int((end - event.start_time).total_seconds() // 60) if end else None
    return json.dumps(tpl, ensure_ascii=False)


def start_series(session: Session, event: Event) -> EventSeries:
    """Convierte `event` (ya guardado, con su regla puesta) en la primera repetición de una serie nueva"""
    series = EventSeries(
        recurrence=event.recurrence, until=event.repeat_until, anchor_start=event.start_time,
        last_generated=event.start_time, template=_template(event)
    )
    session.add(series)
    session.flush()
    event.series_id = series.id
    for flag, quiet in _quiet_flags(series.recurrence).items():
        if quiet:
            setattr(event, flag, True)
    session.add(event)
    fill_series(session, series)
    return series


def later_events(session: Session, event: Event, start: datetime) -> list[Event]:
    """Las otras repeticiones de la serie que van después de `start`"""
    return list(session.exec(select(Event).where(
        Event.series_id == event.series_id, Event.start_time > start, Event.id != event.id
    )).all())


def close_series(session: Session, series_id: Optional[int], last: datetime) -> None:
    """La serie deja de crear repeticiones a partir de `last` (las anteriores se quedan)"""
    series = session.get(EventSeries, series_id) if series_id else None
    if series:
        series.until = last
        series.last_generated = max(series.last_generated, last)
        session.add(series)
        for ev in session.exec(select(Event).where(Event.series_id == series_id)).all():
            ev.repeat_until = last
            session.add(ev)


def update_template(session: Session, event: Event) -> None:
    series = session.get(EventSeries, event.series_id) if event.series_id else None
    if series:
        series.template = _template(event)
        session.add(series)


def extend_all_series() -> None:
    """Trabajo diario: añade las repeticiones que van entrando en el horizonte"""
    from backend.database import engine
    with Session(engine) as session:
        for series in session.exec(select(EventSeries)).all():
            try:
                n = fill_series(session, series)
                session.commit()
                if n:
                    logger.info(f"Serie #{series.id}: {n} repeticiones nuevas")
            except Exception as e:
                session.rollback()
                logger.error(f"No se pudo ampliar una serie de eventos: {e}")


# ---------------------------------------------------------------- tareas

def spawn_next_task(session: Session, task: Task) -> None:
    """Al completar una tarea que se repite, crea la siguiente (la primera fecha que quede por venir)"""
    if not task.recurrence or task.next_task_id:
        return
    now = _now()
    anchor = task.due_date or now.replace(hour=18, minute=0, second=0, microsecond=0)
    n = 1
    while True:
        due = nth(anchor, task.recurrence, n, task.recur_day)
        if due > now:
            break
        n += 1
    nxt = Task(
        title=task.title, description=task.description, due_date=due, priority=task.priority,
        category_id=task.category_id, color=task.color, recurrence=task.recurrence, recur_day=task.recur_day
    )
    session.add(nxt)
    session.flush()
    task.next_task_id = nxt.id
    session.add(task)


def undo_next_task(session: Session, task: Task) -> None:
    """Al reabrir la tarea, quita la siguiente si sigue pendiente (si no, habría dos)"""
    nxt = session.get(Task, task.next_task_id) if task.next_task_id else None
    if nxt and nxt.completed:
        return
    if nxt:
        session.delete(nxt)
    task.next_task_id = None
    session.add(task)
