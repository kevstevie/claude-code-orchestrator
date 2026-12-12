"""A small in-memory stock inventory."""


class Inventory:
    def __init__(self):
        self._items = {}  # name -> [quantity, unit_price]
