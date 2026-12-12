"""A small in-memory stock inventory."""


def _count(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("quantity must be an int of at least 1")
    return value


class Inventory:
    def __init__(self):
        self._items = {}  # name -> [quantity, unit_price]

    def add(self, name, quantity, unit_price):
        _count(quantity)
        if isinstance(unit_price, bool) or not isinstance(unit_price, (int, float)) or unit_price < 0:
            raise ValueError("unit_price must be a number of at least 0")
        item = self._items.setdefault(name, [0, unit_price])
        item[0] += quantity
        item[1] = unit_price

    def quantity(self, name):
        return self._items.get(name, [0])[0]

    def names(self):
        return sorted(self._items)

    def remove(self, name, quantity):
        _count(quantity)
        if self.quantity(name) < quantity:
            raise ValueError(f"not enough {name!r} in stock")
        self._items[name][0] -= quantity
        if self._items[name][0] == 0:
            del self._items[name]

    def total_value(self):
        return round(sum(q * p for q, p in self._items.values()), 2)

    def low_stock(self, threshold):
        return sorted(n for n, (q, _) in self._items.items() if q < threshold)

    def report(self):
        lines = [f"{n}: {self._items[n][0]} @ {self._items[n][1]:.2f}" for n in self.names()]
        lines.append(f"total: {self.total_value():.2f}")
        return "\n".join(lines)
