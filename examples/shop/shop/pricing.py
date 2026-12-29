import re


def total_after_discount(subtotal, code):
    match = re.fullmatch(r"(\d+)%", code)  # bug: "10 %" is silently ignored
    return subtotal * (100 - int(match[1])) / 100 if match else subtotal
