"""Short-term relay care planning while the original foster household is away.

The coordinator opens a relay request for the night range the animal needs
cover and records which households can take which nights. Planning searches
every way to tile that range with contiguous household segments, then keeps
only the plans on the Pareto front of "fewest moves" and "highest minimum
segment completion probability": a plan is dropped whenever another plan is no
worse on both objectives and strictly better on one. Nights that no eligible
household can cover are reported as gaps. No bed is ever created by planning.
"""
from datetime import date, timedelta

from pydantic import BaseModel, Field, model_validator

from core.errors import DomainError
from domain import eligibility, history, homes, intake, ranker

SEGMENT_CLAIMED = ("signing", "signed")


class RelayRequest(BaseModel):
    animal: str = Field(min_length=3, max_length=28)
    start_date: date
    end_date: date

    @model_validator(mode="after")
    def _ordered_range(self):
        if self.end_date < self.start_date:
            raise ValueError("end_date cannot precede start_date")
        return self


class RelayAvailability(BaseModel):
    home: str = Field(min_length=3, max_length=28)
    nights: list[date] = Field(min_length=1)


class SignOff(BaseModel):
    witness: str = Field(pattern=r"^[A-Z0-9-]{3,36}$")


def find(conn, relay_id, *, lock=False):
    sql = "SELECT * FROM relay_requests WHERE id=%s"
    row = conn.execute(sql + (" FOR UPDATE" if lock else ""), (relay_id,)).fetchone()
    if row is None:
        raise DomainError(404, "Relay request not found")
    return row


def find_segment(conn, segment_id, *, lock=False):
    sql = "SELECT * FROM relay_segments WHERE id=%s"
    row = conn.execute(sql + (" FOR UPDATE" if lock else ""), (segment_id,)).fetchone()
    if row is None:
        raise DomainError(404, "Relay segment not found")
    return row


def create(conn, request, coordinator):
    animal = intake.find(conn, request.animal, lock=True)
    if animal["status"] != "fostered":
        raise DomainError(409, "Relay cover requires an animal already in foster care")
    current = conn.execute(
        "SELECT home FROM placements WHERE animal=%s AND status='handed_over' ORDER BY id DESC LIMIT 1",
        (request.animal,),
    ).fetchone()
    if current is None:
        raise DomainError(409, "Relay cover requires an existing handoff receipt")
    overlap = conn.execute(
        "SELECT 1 FROM relay_requests WHERE animal=%s AND status IN ('planning','planned','active') "
        "AND start_date <= %s AND end_date >= %s LIMIT 1",
        (request.animal, request.end_date, request.start_date),
    ).fetchone()
    if overlap is not None:
        raise DomainError(409, "An overlapping relay request already exists")
    return conn.execute(
        "INSERT INTO relay_requests(animal,start_date,end_date,original_home,created_by) "
        "VALUES (%s,%s,%s,%s,%s) RETURNING *",
        (request.animal, request.start_date, request.end_date,
         current["home"], coordinator),
    ).fetchone()


def add_availability(conn, relay_id, entry):
    relay = find(conn, relay_id, lock=True)
    if relay["status"] not in ("planning", "gap"):
        raise DomainError(409, "Availability can only change while planning")
    animal = intake.find(conn, relay["animal"])
    home = homes.find(conn, entry.home, lock=True)
    bad = eligibility.incompatibilities(animal, home)
    if bad:
        raise DomainError(409, ", ".join(bad))
    nights = sorted(set(entry.nights))
    for night in nights:
        if not relay["start_date"] <= night <= relay["end_date"]:
            raise DomainError(422, "Availability night is outside the relay date range")
    conn.execute("DELETE FROM relay_nights WHERE relay=%s AND home=%s", (relay_id, entry.home))
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO relay_nights(relay,home,night_date) VALUES (%s,%s,%s)",
            [(relay_id, entry.home, night) for night in nights],
        )
    if relay["status"] == "gap":
        # New cover may close the reported gap; return the request to planning.
        conn.execute("UPDATE relay_requests SET status='planning' WHERE id=%s", (relay_id,))
    return {
        "relay": relay_id,
        "home": entry.home,
        "nights": [n.isoformat() for n in nights],
    }


def _night_list(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _availability_map(conn, relay_id):
    rows = conn.execute(
        "SELECT home, night_date FROM relay_nights WHERE relay=%s ORDER BY night_date, home",
        (relay_id,),
    ).fetchall()
    by_night: dict[date, list[str]] = {}
    for row in rows:
        by_night.setdefault(row["night_date"], []).append(row["home"])
    return by_night


def _completion_probabilities(conn, animal, home_codes):
    """Reuse the reproducible decision tree to score every volunteering home."""
    candidates = [homes.find(conn, code) for code in sorted(home_codes)]
    sample = history.training(conn, animal["species"])
    ranked, _depth = ranker.rank(animal, candidates, sample)
    return {row["home"]: row["completion_probability"] for row in ranked}


def _enumerate_plans(nights, by_night):
    """Depth-first tiling of the night range into contiguous home segments."""
    plans: list[list[dict]] = []

    def extend(cursor, segments):
        if cursor == len(nights):
            plans.append(segments)
            return
        for home in by_night.get(nights[cursor], ()):  # gap night -> no branch
            end = cursor
            while end + 1 < len(nights) and home in by_night.get(nights[end + 1], ()):
                end += 1
            for cut in range(cursor, end + 1):
                extend(cut + 1, segments + [{
                    "home": home,
                    "start_date": nights[cursor],
                    "end_date": nights[cut],
                }])

    extend(0, [])
    return plans


def _is_dominated(candidate, plans):
    moves, floor = candidate["moves"], candidate["min_probability"]
    for other in plans:
        if other is candidate:
            continue
        if (other["moves"] <= moves and other["min_probability"] >= floor
                and (other["moves"] < moves or other["min_probability"] > floor)):
            return True
    return False


def _compute_plan(conn, relay):
    """Pure read: build the Pareto options and gap report without changing state."""
    animal = intake.find(conn, relay["animal"])
    nights = _night_list(relay["start_date"], relay["end_date"])
    by_night = _availability_map(conn, relay["id"])
    gaps = [night.isoformat() for night in nights if not by_night.get(night)]

    home_codes = {home for covered in by_night.values() for home in covered}
    probabilities = _completion_probabilities(conn, animal, home_codes) if home_codes else {}

    candidates = []
    for segments in _enumerate_plans(nights, by_night):
        scored = []
        floor = 1.0
        for index, segment in enumerate(segments, start=1):
            probability = probabilities[segment["home"]]
            floor = min(floor, probability)
            scored.append({**segment, "sequence": index,
                           "completion_probability": probability})
        candidates.append({
            "segments": scored,
            "moves": len(segments) - 1,
            "min_probability": round(floor, 4),
        })
    pareto = [plan_row for plan_row in candidates if not _is_dominated(plan_row, candidates)]
    pareto.sort(key=lambda row: (row["moves"], -row["min_probability"],
                                 tuple(s["home"] for s in row["segments"])))

    coverage = [{
        "night": night.isoformat(),
        "homes": by_night.get(night, []),
    } for night in nights]
    if gaps:
        return {"relay": relay["id"], "status": "gap", "coverage": coverage, "gaps": gaps,
                "plans": [], "message": "At least one night has no eligible household bed"}
    if not pareto:
        return {"relay": relay["id"], "status": "gap", "coverage": coverage,
                "gaps": [night.isoformat() for night in nights], "plans": [],
                "message": "No contiguous relay arrangement covers the whole range"}
    return {"relay": relay["id"], "status": "planning", "coverage": coverage, "gaps": [],
            "plans": pareto}


def plan(conn, relay_id):
    relay = find(conn, relay_id, lock=True)
    if relay["status"] not in ("planning", "gap"):
        raise DomainError(409, "Relay plan already finalized")
    result = _compute_plan(conn, relay)
    if result["gaps"]:
        conn.execute("UPDATE relay_requests SET status='gap' WHERE id=%s", (relay_id,))
    elif relay["status"] == "gap":
        conn.execute("UPDATE relay_requests SET status='planning' WHERE id=%s", (relay_id,))
    return result


def choose(conn, relay_id, plan_index):
    relay = find(conn, relay_id, lock=True)
    if relay["status"] not in ("planning", "gap"):
        raise DomainError(409, "Relay plan already finalized")
    result = _compute_plan(conn, relay)
    if result["gaps"]:
        raise DomainError(409, "Cannot finalize while a night has no eligible bed")
    if not 0 <= plan_index < len(result["plans"]):
        raise DomainError(404, "Selected plan is not among the Pareto options")
    chosen = _serializable_plan(result["plans"][plan_index])
    conn.execute("UPDATE relay_requests SET status='planned', chosen_plan=%s WHERE id=%s",
                 (_jsonb(chosen), relay_id))
    for segment in chosen["segments"]:
        conn.execute(
            "INSERT INTO relay_segments(relay,home,start_date,end_date,sequence) "
            "VALUES (%s,%s,%s,%s,%s)",
            (relay_id, segment["home"], segment["start_date"],
             segment["end_date"], segment["sequence"]),
        )
    return {"relay": relay_id, "status": "planned", "chosen_plan": chosen}


def _jsonb(value):
    from psycopg.types.json import Jsonb

    return Jsonb(value)


def _serializable_plan(plan_row):
    return {
        "moves": plan_row["moves"],
        "min_probability": plan_row["min_probability"],
        "segments": [{
            "home": segment["home"],
            "start_date": segment["start_date"].isoformat(),
            "end_date": segment["end_date"].isoformat(),
            "sequence": segment["sequence"],
            "completion_probability": segment["completion_probability"],
        } for segment in plan_row["segments"]],
    }


def _home_bed_free(conn, home, start, end):
    """Capacity must already exist: the busiest night in the range must have a spare bed."""
    home_row = homes.find(conn, home)
    # One row per (segment, night) at THIS home; the widest nightly count is the
    # peak relay demand. placements.occupied already counts the resident animals.
    peak_claims = conn.execute(
        "SELECT coalesce(max(n), 0) AS peak FROM ("
        "SELECT night_date, count(*) AS n FROM relay_segment_nights "
        "WHERE home=%s AND night_date BETWEEN %s AND %s "
        "AND segment IN (SELECT id FROM relay_segments WHERE status = ANY(%s)) "
        "GROUP BY night_date) AS nightly",
        (home, start, end, list(SEGMENT_CLAIMED)),
    ).fetchone()["peak"]
    occupied = home_row["occupied"]
    peak = occupied + peak_claims
    return peak < home_row["capacity"], {
        "occupied": occupied, "peak_claimed_relay_nights": peak_claims,
        "capacity": home_row["capacity"],
    }


def sign_off(conn, segment_id, witness):
    segment = find_segment(conn, segment_id, lock=True)
    relay = find(conn, segment["relay"], lock=True)
    if relay["status"] not in ("planned", "active"):
        raise DomainError(409, "Segment sign-off requires a finalized relay plan")
    if segment["status"] in ("signing", "signed"):
        # Idempotent retry: the bed claim and witness stay untouched.
        return find_segment(conn, segment_id)
    # Lock the household row so two concurrent sign-offs serialize on the same
    # home's beds: the second transaction re-reads the claims the first committed.
    conn.execute("SELECT code FROM foster_homes WHERE code=%s FOR UPDATE", (segment["home"],))
    free, detail = _home_bed_free(conn, segment["home"], segment["start_date"], segment["end_date"])
    if not free:
        raise DomainError(409, f"No spare bed at {segment['home']} for these nights: {detail}")
    conn.execute("UPDATE relay_segments SET status='signing', home_confirmation=%s WHERE id=%s",
                 (witness, segment_id))
    nights = _night_list(segment["start_date"], segment["end_date"])
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO relay_segment_nights(segment,home,night_date) VALUES (%s,%s,%s)",
            [(segment_id, segment["home"], night) for night in nights],
        )
    conn.execute("UPDATE relay_segments SET status='signed', signed_at=now() WHERE id=%s",
                 (segment_id,))
    if relay["status"] == "planned":
        conn.execute("UPDATE relay_requests SET status='active' WHERE id=%s", (relay["id"],))
    return find_segment(conn, segment_id)


def release_segment(conn, segment_id):
    """The original household takes the bed back; releasing frees the relay bed once."""
    segment = find_segment(conn, segment_id, lock=True)
    if segment["status"] != "signed":
        raise DomainError(409, "Only a signed-off segment can be released")
    conn.execute("DELETE FROM relay_segment_nights WHERE segment=%s", (segment_id,))
    conn.execute(
        "UPDATE relay_segments SET status='released', released_at=now() WHERE id=%s",
        (segment_id,),
    )
    remaining = conn.execute(
        "SELECT count(*) AS n FROM relay_segments WHERE relay=%s AND status <> 'released'",
        (segment["relay"],),
    ).fetchone()["n"]
    if remaining == 0:
        conn.execute("UPDATE relay_requests SET status='completed' WHERE id=%s",
                     (segment["relay"],))
    return find_segment(conn, segment_id)


def detail(conn, relay_id):
    relay = find(conn, relay_id)
    nights = conn.execute(
        "SELECT home, night_date FROM relay_nights WHERE relay=%s ORDER BY night_date, home",
        (relay_id,),
    ).fetchall()
    segments = conn.execute(
        "SELECT * FROM relay_segments WHERE relay=%s ORDER BY sequence", (relay_id,),
    ).fetchall()
    return {"relay": relay, "availability": nights, "segments": segments}
