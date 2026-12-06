"""Concrete service combining map, order and pipe-network operations."""

from .service_core import GardenServiceCore
from .service_map import MapMixin
from .service_network import NetworkMixin
from .service_orders import OrderMixin


class GardenService(NetworkMixin, MapMixin, OrderMixin, GardenServiceCore):
    """One service instance per HTTP process; holds the write serialization lock."""
