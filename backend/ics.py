"""Exportar e importar calendarios en formato iCalendar (.ics), el de iPhone, Google y Outlook."""
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr
from sqlmodel import Session, select

from backend.config import DATA_DIR, settings
from backend.models import Event
from backend.recurrence import local_naive, start_series

LINK_FILE = DATA_DIR / ".ics_token"
MAX_EVENTS = 3000


# ---------------------------------------------------------------- enlace privado de suscripción

def link_token() -> Optional[str]:
    return LINK_FILE.read_text().strip() or None if LINK_FILE.exists() else None


def create_link() -> str:
    token = secrets.token_urlsafe(32)
    LINK_FILE.write_text(token)
    LINK_FILE.chmod(0o600)
    return token


def remove_link() -> None:
    LINK_FILE.unlink(missing_ok=True)


# ---------------------------------------------------------------- exportar

def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n")


def _fold(line: str) -> str:
    """Líneas de 75 bytes como mucho, sin partir un carácter"""
    out, cur = [], b""
    for ch in line:
        b = ch.encode()
        if len(cur) + len(b) > (75 if not out else 74):
            out.append(cur.decode())
            cur = b""
        cur += b
    out.append(cur.decode())
    return "\r\n ".join(out)


def _tz() -> ZoneInfo:
    try:
        return ZoneInfo(settings.TZ)
    except Exception:
        return ZoneInfo("Europe/Madrid")


def _utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz())
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def export(events: list[Event]) -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Calendario Personal//jarvis-lab//ES",
             "CALSCALE:GREGORIAN", "X-WR-CALNAME:Calendario personal", "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
             "X-PUBLISHED-TTL:PT1H"]
    for ev in events:
        end = ev.end_date or ev.end_time
        updated = ev.updated_at.replace(tzinfo=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        lines += ["BEGIN:VEVENT", f"UID:evento-{ev.id}@calendario-personal", f"DTSTAMP:{updated}"]
        if ev.all_day:
            last = (end or ev.start_time).date()
            lines += [f"DTSTART;VALUE=DATE:{ev.start_time:%Y%m%d}", f"DTEND;VALUE=DATE:{last + timedelta(days=1):%Y%m%d}"]
        else:
            lines += [f"DTSTART:{_utc(ev.start_time)}", f"DTEND:{_utc(end or ev.start_time + timedelta(hours=1))}"]
        lines.append(f"SUMMARY:{_esc(ev.title)}")
        if ev.description:
            lines.append(f"DESCRIPTION:{_esc(ev.description)}")
        if ev.location:
            lines.append(f"LOCATION:{_esc(ev.location)}")
        lines += [f"CATEGORIES:{_esc(ev.category)}", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


# ---------------------------------------------------------------- importar

def _unesc(text: str) -> str:
    return re.sub(r"\\([nN,;\\])", lambda m: "\n" if m[1] in "nN" else m[1], text).strip()


def _when(params: str, value: str) -> tuple[datetime, bool]:
    """(fecha en hora local sin zona, es de día completo)"""
    value = value.strip()
    if "VALUE=DATE" in params.upper().split(";") or len(value) == 8:
        return datetime.strptime(value[:8], "%Y%m%d"), True
    dt = datetime.strptime(value.rstrip("Z"), "%Y%m%dT%H%M%S")
    if value.endswith("Z"):
        return local_naive(dt.replace(tzinfo=timezone.utc)), False
    m = re.search(r'TZID="?([^";:]+)', params)
    if m:
        try:
            return local_naive(dt.replace(tzinfo=ZoneInfo(m[1]))), False
        except Exception:
            pass   # zona desconocida (nombres de Windows): se toma como hora local
    return dt, False


def _duration(text: str) -> timedelta:
    m = re.fullmatch(r"\+?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", text.strip())
    if not m:
        return timedelta(0)
    w, d, h, mi, s = (int(x or 0) for x in m.groups())
    return timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


def parse(text: str) -> list[dict]:
    """Lee los VEVENT; ignora tareas, alarmas y lo que no entienda"""
    text = re.sub(r"\r?\n[ \t]", "", text.lstrip("\ufeff"))
    events, cur, depth = [], None, 0
    for line in text.splitlines():
        if line.startswith("BEGIN:VEVENT"):
            cur, depth = {"exdate": []}, 0
        elif cur is None:
            continue
        elif line.startswith("BEGIN:"):
            depth += 1          # VALARM dentro del evento
        elif line.startswith("END:VEVENT"):
            if "start" in cur:
                events.append(cur)
            cur = None
        elif line.startswith("END:"):
            depth -= 1
        elif depth == 0:
            m = re.match(r'([A-Za-z-]+)((?:;(?:[^":;]|"[^"]*")*)*):(.*)', line)
            if not m:
                continue
            key, params, value = m[1].upper(), m[2], m[3]
            try:
                if key == "DTSTART":
                    cur["start"], cur["all_day"] = _when(params, value)
                elif key == "DTEND":
                    cur["end"] = _when(params, value)[0]
                elif key == "DURATION":
                    cur["duration"] = _duration(value)
                elif key == "EXDATE":
                    cur["exdate"] += [_when(params, v)[0] for v in value.split(",")]
                elif key == "RECURRENCE-ID":
                    cur["replaces"] = _when(params, value)[0]
                elif key in ("SUMMARY", "DESCRIPTION", "LOCATION", "CATEGORIES", "STATUS", "UID", "RRULE"):
                    cur[key.lower()] = value.strip() if key == "RRULE" else _unesc(value)
            except ValueError:
                continue
    return events


def _simple_rule(rrule: str) -> Optional[tuple[str, Optional[datetime]]]:
    """(regla propia, hasta) si la repetición es de las que la app sabe mantener sola"""
    parts = dict(p.split("=", 1) for p in rrule.upper().split(";") if "=" in p)
    interval = parts.get("INTERVAL", "1")
    rule = {"DAILY": "daily", "WEEKLY": "weekly", "MONTHLY": "monthly", "YEARLY": "yearly"}.get(parts.get("FREQ", ""))
    if rule == "weekly" and interval == "2":
        rule, interval = "biweekly", "1"
    if not rule or interval != "1" or "COUNT" in parts or "BYSETPOS" in parts:
        return None
    if "," in parts.get("BYDAY", "") or (rule != "weekly" and "BYDAY" in parts) or "," in parts.get("BYMONTHDAY", ""):
        return None
    until = None
    if "UNTIL" in parts:
        until = _when("", parts["UNTIL"])[0]
    return rule, until


def _expand(ev: dict) -> list[datetime]:
    """Repeticiones raras (martes y jueves, 10 veces…): se guardan como eventos sueltos, 1 año vista"""
    limit = max(datetime.now(), ev["start"]) + timedelta(days=365)
    rule = re.sub(r"UNTIL=(\d{8})(T\d{6})?Z?", lambda m: f"UNTIL={m[1]}{m[2] or 'T235959'}", ev["rrule"], flags=re.I)
    dates = []
    for dt in rrulestr(rule, dtstart=ev["start"]):
        if dt > limit or len(dates) >= 800:
            break
        dates.append(dt)
    return dates or [ev["start"]]


def import_events(session: Session, text: str, category: str, dry_run: bool) -> dict:
    parsed = parse(text)
    def key(title: str, start: datetime, all_day: bool) -> tuple:
        # Los de día completo pueden estar guardados con una hora: se comparan solo por día
        return title.strip().lower(), start.date() if all_day else start

    seen = {key(e.title, e.start_time, e.all_day) for e in session.exec(select(Event)).all()}
    replaced = {(p.get("uid"), p["replaces"]) for p in parsed if "replaces" in p}
    created = repeated = series = 0
    first: Optional[datetime] = None
    last: Optional[datetime] = None
    for ev in parsed:
        if ev.get("status", "").upper() == "CANCELLED":
            continue
        title = (ev.get("summary") or "Sin título")[:300]
        length = ev["end"] - ev["start"] if "end" in ev else ev.get("duration")
        if ev["all_day"]:
            days = max(1, length.days if length else 1)
            length = timedelta(days=days - 1, hours=23, minutes=59)
        elif length is not None and length < timedelta(0):
            length = None
        rule = until = None
        starts = [ev["start"]]
        skip = set(ev["exdate"]) | {r for uid, r in replaced if uid == ev.get("uid") and "replaces" not in ev}
        if ev.get("rrule") and "replaces" not in ev:
            simple = _simple_rule(ev["rrule"])
            if simple and not skip:
                rule, until = simple
            else:
                try:
                    starts = _expand(ev)
                except Exception:
                    starts = [ev["start"]]
        for start in starts:
            if start in skip:
                continue
            if key(title, start, ev["all_day"]) in seen:
                repeated += 1
                continue
            if created >= MAX_EVENTS:
                break
            seen.add(key(title, start, ev["all_day"]))
            created += 1
            series += bool(rule)
            first, last = min(first or start, start), max(last or start, start)
            if dry_run:
                continue
            end = start + length if length is not None else None
            past = start < datetime.now()
            row = Event(
                title=title, description=ev.get("description") or None, location=ev.get("location") or None,
                start_time=start, end_time=end, end_date=end, all_day=ev["all_day"], category=category,
                recurrence=rule, repeat_until=until,
                notified_7d=past, notified_1d=past, notified_day=past
            )
            session.add(row)
            session.flush()
            if rule:
                start_series(session, row)
    if not dry_run:
        session.commit()
    return {
        "found": len(parsed), "new": created, "already": repeated, "series": series,
        "first": first.date().isoformat() if first else None, "last": last.date().isoformat() if last else None
    }
