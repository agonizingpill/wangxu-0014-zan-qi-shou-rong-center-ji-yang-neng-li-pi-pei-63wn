"""Animal intake, household roster, suitability reviews, placement and relay desks."""
from fastapi import APIRouter

from domain import home_routes, intake_routes, placement_routes, relay_routes, review_routes

router = APIRouter()
for group in (intake_routes, home_routes, review_routes, placement_routes, relay_routes):
    router.include_router(group.router)
