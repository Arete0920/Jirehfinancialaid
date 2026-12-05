"""Values and line checks for the case-owned 2025 tax fixtures."""
from dataclasses import dataclass, field
from uuid import UUID


TAX_YEAR = 2025
MAX_W2_PER_PACK = 8
MAX_MONEY = 2**63 - 1
FILING_LABELS = {
    "SINGLE": "Single",
    "JOINT": "Married filing jointly",
    "SEPARATE": "Married filing separately",
}


@dataclass(frozen=True, slots=True, repr=False)
class FictionalIncomeReturn:
    line1a_cents: int
    line8_cents: int
    line9_cents: int
    line10_cents: int
    line11a_cents: int


@dataclass(frozen=True, slots=True, repr=False)
class FictionalSchedule1:
    line3_cents: int
    line5_cents: int
    line10_cents: int
    line26_cents: int


@dataclass(frozen=True, slots=True, repr=False)
class FictionalFilingUnit:
    status: str
    member_ids: tuple[UUID, ...]
    w2_box1_cents: tuple[tuple[int, ...], ...]
    return_values: FictionalIncomeReturn
    schedule1: FictionalSchedule1
    schedule_c_net_cents: int
    schedule_e_pass_through_cents: int


@dataclass(frozen=True, slots=True, repr=False)
class FictionalTaxIncomePack:
    school_id: UUID
    household_id: UUID
    academic_year_id: UUID
    application_id: UUID
    tax_year: int
    units: tuple[FictionalFilingUnit, ...]

    @property
    def filing_member_ids(self):
        return tuple(member for unit in self.units for member in unit.member_ids)


@dataclass(frozen=True, slots=True, repr=False)
class TaxLineComparison:
    label: str
    evidence_cents: int
    reported_cents: int

    @property
    def matches(self):
        return self.evidence_cents == self.reported_cents


@dataclass(frozen=True, slots=True, repr=False)
class FilingUnitComparison:
    filing_status: str
    w2_box1_total_cents: int
    lines: tuple[TaxLineComparison, ...]


@dataclass(frozen=True, slots=True, repr=False)
class TaxIncomeComparison:
    status: str
    filing_units: tuple[FilingUnitComparison, ...]
    authorizes_assessment: bool = field(default=False, init=False)


def _whole_dollars(value, *, nonnegative=False):
    minimum = 0 if nonnegative else -MAX_MONEY
    return type(value) is int and minimum <= value <= MAX_MONEY and value % 100 == 0


def _valid_unit(unit):
    if (type(unit) is not FictionalFilingUnit or type(unit.status) is not str
            or unit.status not in FILING_LABELS or type(unit.member_ids) is not tuple
            or len(unit.member_ids) != (2 if unit.status == "JOINT" else 1)
            or not all(type(member) is UUID and member.int for member in unit.member_ids)
            or type(unit.w2_box1_cents) is not tuple
            or len(unit.w2_box1_cents) != len(unit.member_ids)
            or type(unit.return_values) is not FictionalIncomeReturn
            or type(unit.schedule1) is not FictionalSchedule1):
        return False
    for wages in unit.w2_box1_cents:
        if (type(wages) is not tuple or len(wages) > MAX_W2_PER_PACK
                or not all(type(wage) is int and 0 <= wage <= MAX_MONEY for wage in wages)):
            return False
    ret, schedule = unit.return_values, unit.schedule1
    return (sum(wage for wages in unit.w2_box1_cents for wage in wages) <= MAX_MONEY - 50
            and all(_whole_dollars(value, nonnegative=True) for value in (
                ret.line1a_cents, ret.line10_cents, schedule.line26_cents))
            and all(_whole_dollars(value) for value in (
                ret.line8_cents, ret.line9_cents, ret.line11a_cents, schedule.line3_cents,
                schedule.line5_cents, schedule.line10_cents, unit.schedule_c_net_cents,
                unit.schedule_e_pass_through_cents)))


def valid_income_pack(pack):
    if (type(pack.tax_year) is not int or pack.tax_year != TAX_YEAR
            or type(pack.units) is not tuple or not 1 <= len(pack.units) <= 2
            or not all(_valid_unit(unit) for unit in pack.units)):
        return False
    if len(pack.units) == 2 and not all(unit.status == "SEPARATE" for unit in pack.units):
        return False
    members = pack.filing_member_ids
    return (len(set(members)) == len(members)
            and sum(len(wages) for unit in pack.units for wages in unit.w2_box1_cents) <= MAX_W2_PER_PACK)


def income_line_comparisons(wages, returned, schedule, schedule_c, schedule_e):
    """The fixture explicitly limits other income to Schedule C and pass-through income."""
    return (
        TaxLineComparison("W-2 box 1 total vs. Form 1040 line 1a",
                          wages.comparable_w2_cents, returned["1a"]),
        TaxLineComparison("Schedule C line 31 vs. Schedule 1 line 3",
                          schedule_c, schedule["3"]),
        TaxLineComparison("Schedule E line 41 vs. Schedule 1 line 5",
                          schedule_e, schedule["5"]),
        TaxLineComparison("Schedule 1 additional income, line 10",
                          schedule["3"] + schedule["5"], schedule["10"]),
        TaxLineComparison("Schedule 1 additional income vs. Form 1040 line 8",
                          schedule["10"], returned["8"]),
        TaxLineComparison("Form 1040 total income, line 9",
                          returned["1a"] + returned["8"], returned["9"]),
        TaxLineComparison("Schedule 1 adjustments vs. Form 1040 line 10",
                          schedule["26"], returned["10"]),
        TaxLineComparison("Form 1040 adjusted gross income, line 11a",
                          returned["9"] - returned["10"], returned["11a"]),
    )
