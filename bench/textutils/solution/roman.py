VALUES = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
          (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]


def to_roman(number):
    if isinstance(number, bool) or not isinstance(number, int):
        raise TypeError("number must be an int")
    if not 1 <= number <= 3999:
        raise ValueError("number must be between 1 and 3999")
    parts = []
    for value, symbol in VALUES:
        count, number = divmod(number, value)
        parts.append(symbol * count)
    return "".join(parts)


def from_roman(text):
    if not isinstance(text, str) or not text:
        raise ValueError("not a roman numeral")
    total, i = 0, 0
    for value, symbol in VALUES:
        while text.startswith(symbol, i):
            total += value
            i += len(symbol)
    if i != len(text) or not 1 <= total <= 3999 or to_roman(total) != text:
        raise ValueError(f"not a canonical roman numeral: {text!r}")
    return total
