"""Ventana mínima desde la publicación oficial de la versión exacta."""

from datetime import UTC, datetime, timedelta


def hold_reason(row, *, now=None):
    stamp = row.get("published_at")
    try:
        published = datetime.fromisoformat(stamp)
        if published.tzinfo is None or published.utcoffset() is None:
            raise ValueError
        age = (now or datetime.now(UTC)) - published.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return "Sin fecha de publicación verificable para esta versión."
    if age < timedelta(0):
        return "La fecha de publicación está en el futuro."
    if age <= timedelta(days=1):
        return "En espera hasta que hayan pasado más de 24 horas desde la publicación."
    return ""


def require_mature(row):
    reason = hold_reason(row)
    if reason:
        raise ValueError(reason)
