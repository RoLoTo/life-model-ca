"""Contributor-side T2205 pool for a resident couple, across all designated plans."""

from decimal import Decimal

ZERO = Decimal(0)


class SpousalRRSPBook:
    def __init__(self, year, opening=None):
        self.premiums = dict(opening.premiums) if opening else {}
        if any(y < year - 2 or y > year for y in self.premiums):
            raise ValueError("Opening spousal premiums must be from the opening year or two preceding years")
        self.rrsp = {year: opening.rrsp_withdrawals} if opening and opening.rrsp_withdrawals else {}
        self.rrif = {year: opening.rrif_excess} if opening and opening.rrif_excess else {}

    def contribute(self, year, amount):
        self.premiums[year] = self.premiums.get(year, ZERO) + amount

    def withdraw(self, year, kind, excess):
        amounts = self.rrsp if kind == "RRSP" else self.rrif
        if excess:
            amounts[year] = amounts.get(year, ZERO) + excess

    def pool(self, year):
        available = {y: v for y, v in self.premiums.items() if y <= year}
        for prior in sorted(self.rrsp.keys() | self.rrif.keys()):
            if prior >= year:
                break
            used = self.rrsp.get(prior, ZERO) + self.rrif.get(prior, ZERO)
            for vintage in range(prior - 2, prior + 1):
                take = min(used, available.get(vintage, ZERO))
                if take:
                    available[vintage] -= take
                    used -= take
        return {y: v for y, v in available.items() if y >= year - 2 and v}

    def attributed(self, year, additional_rrsp=ZERO, additional_rrif=ZERO):
        if not self.premiums:
            return ZERO, ZERO
        available = sum(self.pool(year).values(), ZERO)
        rrsp = min(available, self.rrsp.get(year, ZERO) + additional_rrsp)
        return rrsp, min(available - rrsp, self.rrif.get(year, ZERO) + additional_rrif)

    def snapshot(self, year):
        from ..spec.schema import SpousalRRSPActivity

        premiums = self.pool(year)
        rrsp, rrif = self.rrsp.get(year, ZERO), self.rrif.get(year, ZERO)
        if premiums or rrsp or rrif:
            return SpousalRRSPActivity(premiums=premiums, rrsp_withdrawals=rrsp, rrif_excess=rrif)
        return None
