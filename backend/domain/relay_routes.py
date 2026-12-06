"""Relay desk: open a cover request, record household nights and run handovers."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import relay

router = APIRouter(tags=["Relay care"])
request_router = APIRouter(prefix="/relay-requests")
segment_router = APIRouter(prefix="/relay-segments")


@request_router.post("", status_code=201)
def open_request(body: relay.RelayRequest, actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return relay.create(conn, body, actor["username"])


@request_router.get("/{relay_id}")
def request_detail(relay_id: int, _actor=Depends(allow())):
    with transaction() as conn:
        return relay.detail(conn, relay_id)


@request_router.put("/{relay_id}/availability", status_code=201)
def availability(relay_id: int, body: relay.RelayAvailability,
                 _actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return relay.add_availability(conn, relay_id, body)


@request_router.post("/{relay_id}/plan")
def make_plan(relay_id: int, _actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return relay.plan(conn, relay_id)


@request_router.post("/{relay_id}/choose")
def choose(relay_id: int, plan_index: int, _actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return relay.choose(conn, relay_id, plan_index)


@segment_router.post("/{segment_id}/sign")
def sign(segment_id: int, body: relay.SignOff, _actor=Depends(allow("admin", "operator"))):
    # The domain locks the household row, so concurrent sign-offs serialize and
    # the loser receives a clean 409 instead of a database constraint error.
    with transaction() as conn:
        return relay.sign_off(conn, segment_id, body.witness)


@segment_router.post("/{segment_id}/release")
def release(segment_id: int, _actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return relay.release_segment(conn, segment_id)


router.include_router(request_router)
router.include_router(segment_router)
