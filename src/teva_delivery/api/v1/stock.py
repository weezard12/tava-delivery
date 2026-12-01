"""The stock screen: the store's products and their stock, next to what open orders need.

Reading only: nothing here writes to the store, in any mode.
"""

from fastapi import APIRouter

from ...services.views import StockView
from ..dependencies import Actor, Admin, ServicesDep

router = APIRouter()


@router.get("/stock")
def stock(services: ServicesDep, actor: Actor) -> StockView:
    """Each product's stock as the store's catalog last gave it, what the open orders still
    need of it, and what is missing."""
    return services.stock.view()


@router.post("/stock/refresh")
def refresh_stock(services: ServicesDep, actor: Admin) -> StockView:
    """Read the next pages of the catalog now (admins), as many as the request budget
    allows; a large catalog takes a few readings."""
    services.stock.read()
    return services.stock.view()
