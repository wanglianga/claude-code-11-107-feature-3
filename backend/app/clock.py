from .models import SimClock

EPOCH = 0


def get_now(db) -> int:
    row = db.get(SimClock, 1)
    if row is None:
        row = SimClock(id=1, now=EPOCH)
        db.add(row)
        db.flush()
    return row.now


def advance(db, seconds: int) -> int:
    row = db.get(SimClock, 1)
    if row is None:
        row = SimClock(id=1, now=EPOCH)
        db.add(row)
        db.flush()
    row.now += seconds
    db.flush()
    return row.now
