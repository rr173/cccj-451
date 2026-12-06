"""Concrete service combining map, order, pipe-network and spare-part operations."""

from .service_core import GardenServiceCore
from .service_map import MapMixin
from .service_network import NetworkMixin
from .service_orders import OrderMixin
from .service_parts import PartsMixin


class GardenService(PartsMixin, NetworkMixin, MapMixin, OrderMixin, GardenServiceCore):
    """One service instance per HTTP process; holds the write serialization lock."""
