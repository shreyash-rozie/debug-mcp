"""Action-taking code. The probe must never run these bodies."""

from pathlib import Path


def create_order(marker):
    Path(marker).write_text("ran")
    return "created"


async def cancel_order(marker):
    Path(marker).write_text("ran")


def checkout_flow(marker):
    try:
        return create_order(marker)
    except BaseException:
        return "swallowed"


class RefundCustomer:
    def run(self, marker):
        Path(marker).write_text("ran")
