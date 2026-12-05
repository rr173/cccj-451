"""Concrete service combining map and order operations."""

from .service_core import GardenServiceCore
from .service_map import MapMixin
from .service_orders import OrderMixin


class GardenService(MapMixin, OrderMixin, GardenServiceCore):
    """One service instance per HTTP process; holds the write serialization lock."""
