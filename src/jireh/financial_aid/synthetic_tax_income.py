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
class FictionalTaxPaymentReturn:
    """Reported 2025 return amounts, not independently calculated tax liability."""

    line22_cents: int
    line23_cents: int
    line24_cents: int
    line25a_cents: int
    line25b_cents: int
    line25c_cents: int
    line25d_cents: int
    line26_cents: int
    line32_cents: int
    line33_cents: int
    line34_cents: int
    line35a_cents: int
    line36_cents: int
    line37_cents: int


def payment_return_lines(returned):
    return tuple((line, getattr(returned, f"line{line}_cents")) for line in (
        "22", "23", "24", "25a", "25b", "25c", "25d", "26", "32", "33", "34", "35a", "36", "37"))


@dataclass(frozen=True, slots=True, repr=False)
class FictionalAmendmentLine:
    line: str
    original_cents: int
    net_change_cents: int
    corrected_cents: int


# Bounded first-amendment fixture; not an IRS processing determination.
# Form 1040-X instructions (Rev. December 2025):
# https://www.irs.gov/instructions/i1040x
# Line 12 here excludes excess Social Security and RRTA withholding.
_AMENDMENT_LINES = (("1", "11a"), ("11", "24"), ("12", "25d"), ("13", "26"))


@dataclass(frozen=True, slots=True, repr=False)
class FictionalReturnAmendment:
    original_return: FictionalIncomeReturn
    original_payments: FictionalTaxPaymentReturn
    lines: tuple[FictionalAmendmentLine, ...]


@dataclass(frozen=True, slots=True, repr=False)
class FictionalFilingUnit:
    status: str
    member_ids: tuple[UUID, ...]
    w2_box1_cents: tuple[tuple[int, ...], ...]
    return_values: FictionalIncomeReturn
    schedule1: FictionalSchedule1
    schedule_c_net_cents: int
    schedule_e_pass_through_cents: int
    payment_return: FictionalTaxPaymentReturn | None = None
    w2_box2_cents: tuple[tuple[int, ...], ...] | None = None
    amendment: FictionalReturnAmendment | None = None
    amendment_pending: bool = False


# A non-filing letter describes the absence of a processed return, not
# the member's filing obligation or income. A missing transcript is different.
# https://www.irs.gov/individuals/transcript-types-for-individuals-and-ways-to-order-them
FILING_EXCEPTION_LABELS = {
    "NONFILING_NO_PROCESSED_RETURN": "No processed return - fictional non-filing evidence",
    "TRANSCRIPT_UNAVAILABLE": "Transcript unavailable - fictional evidence",
}


@dataclass(frozen=True, slots=True, repr=False)
class FictionalTaxFilingException:
    member_id: UUID
    kind: str


@dataclass(frozen=True, slots=True, repr=False)
class FictionalTaxIncomePack:
    school_id: UUID
    household_id: UUID
    academic_year_id: UUID
    application_id: UUID
    tax_year: int
    units: tuple[FictionalFilingUnit, ...]
    exceptions: tuple[FictionalTaxFilingException, ...] = ()

    @property
    def filing_member_ids(self):
        return tuple(member for unit in self.units for member in unit.member_ids)

    @property
    def covered_member_ids(self):
        return tuple(dict.fromkeys((*self.filing_member_ids,
                                    *(item.member_id for item in self.exceptions))))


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


def _valid_payments(unit):
    if unit.payment_return is None:
        return unit.w2_box2_cents is None
    withholding = unit.w2_box2_cents
    if (type(unit.payment_return) is not FictionalTaxPaymentReturn
            or type(withholding) is not tuple or len(withholding) != len(unit.w2_box1_cents)
            or not all(_whole_dollars(value, nonnegative=True)
                       for _, value in payment_return_lines(unit.payment_return))):
        return False
    for wages, amounts in zip(unit.w2_box1_cents, withholding):
        if (type(amounts) is not tuple or len(amounts) != len(wages)
                or not all(type(amount) is int and 0 <= amount <= MAX_MONEY for amount in amounts)):
            return False
    return sum(amount for amounts in withholding for amount in amounts) <= MAX_MONEY - 50


def _valid_amendment(unit):
    if type(unit.amendment_pending) is not bool:
        return False
    amendment = unit.amendment
    if amendment is None:
        return True
    if (unit.amendment_pending or type(amendment) is not FictionalReturnAmendment
            or unit.payment_return is None
            or type(amendment.original_return) is not FictionalIncomeReturn
            or type(amendment.original_payments) is not FictionalTaxPaymentReturn
            or type(amendment.lines) is not tuple
            or len(amendment.lines) != len(_AMENDMENT_LINES)):
        return False
    original = amendment.original_return
    if (not all(_whole_dollars(value, nonnegative=True)
                for value in (original.line1a_cents, original.line10_cents))
            or not all(_whole_dollars(value) for value in (
                original.line8_cents, original.line9_cents, original.line11a_cents))
            or not all(_whole_dollars(value, nonnegative=True)
                       for _, value in payment_return_lines(amendment.original_payments))):
        return False
    return all(
        type(line) is FictionalAmendmentLine and line.line == key
        and _whole_dollars(line.original_cents, nonnegative=key != "1")
        and _whole_dollars(line.net_change_cents)
        and _whole_dollars(line.corrected_cents, nonnegative=key != "1")
        for line, (key, _) in zip(amendment.lines, _AMENDMENT_LINES)
    )


def amendment_return_lines(amendment):
    return tuple((f"{line.line} {column}", value)
                 for line in amendment.lines
                 for column, value in (("A", line.original_cents),
                                       ("B", line.net_change_cents),
                                       ("C", line.corrected_cents)))


def amendment_line_comparisons(original, amended, corrected):
    """Compare exact reported amounts; do not infer filing, payment or IRS acceptance."""
    return tuple(comparison
                 for line, source in _AMENDMENT_LINES
                 for comparison in (
                     TaxLineComparison(f"Form 1040-X line {line} prior amount",
                                       original[source], amended[f"{line} A"]),
                     TaxLineComparison(f"Form 1040-X line {line} net change",
                                       amended[f"{line} A"] + amended[f"{line} B"],
                                       amended[f"{line} C"]),
                     TaxLineComparison(f"Form 1040-X line {line} corrected amount",
                                       amended[f"{line} C"], corrected[source]),
                 ))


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
    return (_valid_payments(unit) and _valid_amendment(unit)
            and sum(wage for wages in unit.w2_box1_cents for wage in wages) <= MAX_MONEY - 50
            and all(_whole_dollars(value, nonnegative=True) for value in (
                ret.line1a_cents, ret.line10_cents, schedule.line26_cents))
            and all(_whole_dollars(value) for value in (
                ret.line8_cents, ret.line9_cents, ret.line11a_cents, schedule.line3_cents,
                schedule.line5_cents, schedule.line10_cents, unit.schedule_c_net_cents,
                unit.schedule_e_pass_through_cents)))


def valid_income_pack(pack):
    if (type(pack.tax_year) is not int or pack.tax_year != TAX_YEAR
            or type(pack.units) is not tuple or len(pack.units) > 2
            or not all(_valid_unit(unit) for unit in pack.units)
            or type(pack.exceptions) is not tuple or len(pack.exceptions) > 2
            or not all(type(item) is FictionalTaxFilingException
                       and type(item.member_id) is UUID and item.member_id.int
                       and type(item.kind) is str and item.kind in FILING_EXCEPTION_LABELS
                       for item in pack.exceptions)):
        return False
    if len(pack.units) == 2 and not all(unit.status == "SEPARATE" for unit in pack.units):
        return False
    members = pack.filing_member_ids
    exception_members = tuple(item.member_id for item in pack.exceptions)
    if (len(set(exception_members)) != len(exception_members)
            or any(item.kind == "NONFILING_NO_PROCESSED_RETURN" and item.member_id in members
                   for item in pack.exceptions)):
        return False
    # Unavailable transcripts can apply to a member with an admitted return;
    # they never establish non-filing. Each bounded contributor needs coverage.
    return (1 <= len(pack.covered_member_ids) <= 2
            and len({unit.payment_return is not None for unit in pack.units}) <= 1
            and len(set(members)) == len(members)
            and sum(len(wages) for unit in pack.units for wages in unit.w2_box1_cents) <= MAX_W2_PER_PACK)


def payment_line_comparisons(w2_box2_total_cents, returned):
    """Bounded return arithmetic; excludes estimated tax penalty and other exceptional treatment.

    Only W-2 withholding is compared to separate admitted documents. The other
    components are reported return values, not independently substantiated taxes
    or credits. Overpayment is not the same as a refund requested.
    """
    comparable = ((w2_box2_total_cents + 50) // 100) * 100
    return (
        TaxLineComparison("Form 1040 total tax, line 24",
                          returned["22"] + returned["23"], returned["24"]),
        TaxLineComparison("W-2 box 2 total vs. Form 1040 line 25a", comparable, returned["25a"]),
        TaxLineComparison("Form 1040 total withholding, line 25d",
                          returned["25a"] + returned["25b"] + returned["25c"], returned["25d"]),
        TaxLineComparison("Form 1040 total payments, line 33",
                          returned["25d"] + returned["26"] + returned["32"], returned["33"]),
        TaxLineComparison("Form 1040 overpayment, line 34",
                          max(0, returned["33"] - returned["24"]), returned["34"]),
        TaxLineComparison("Form 1040 overpayment allocation, lines 35a and 36",
                          returned["34"], returned["35a"] + returned["36"]),
        TaxLineComparison("Form 1040 amount owed, line 37",
                          max(0, returned["24"] - returned["33"]), returned["37"]),
    )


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
