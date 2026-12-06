# Geographic assessment evidence and decision register

Issue [#46](https://github.com/Arete0920/Jirehfinancialaid/issues/46) governs
acceptance. Issue [#48](https://github.com/Arete0920/Jirehfinancialaid/issues/48)
governs deployment certification.

## FY2027 housing dataset

| Field | Evidence |
| --- | --- |
| Publisher and source | U.S. Department of Housing and Urban Development, [official Small Area FMR release page](https://www.huduser.gov/portal/datasets/fmr/smallarea/index.html) and [FY27_safmrs.xlsx](https://www.huduser.gov/portal/datasets/fmr/fmr2027/FY27_safmrs.xlsx) |
| Release and period | September 1, 2026 notice, FY2027 from October 1, 2026 through September 30, 2027, subject to a HUD revision or geographic reevaluation. [Federal Register notice](https://www.federalregister.gov/d/2026-17891) |
| Dataset and schema | `hud-fy2027-safmr`, normalized schema `hud-fy2027-safmr-zip-area-cents-v1` |
| Original SHA-256 | `532d862a0a95ebb6ef7ff35a9a12924d2451a5fc985ca57a83fc334f229f0a8a` |
| Full normalized SHA-256 | `b624f5ec7601890b26e5c3fcc4357b77b216ff56be49f1705ab0eef563a492ac` |
| Validation | One SAFMR worksheet, 51,871 populated rows, 38,601 distinct ZIPs, 2,600 HUD areas, 10,093 ZIPs with multiple HUD-area rows and no duplicate ZIP/area pairs. One empty trailing record is omitted. Populated rows require every selected column. |
| Units and coverage | Published monthly gross rents for zero through four bedrooms, in integer cents. Columns for 90% and 110% payment standards are excluded. Gross rent includes major utilities and excludes telephone, television service and internet. [HUD gross rent overview](https://www.huduser.gov/portal/sites/default/files/pdf/fmr-overviewFY25.pdf) |
| Geographic resolution | Select a unique ZIP5 match or require a separately established HUD area when the ZIP maps to multiple rows. Outside coverage return unavailable. A HUD row establishes table coverage only. The workbook supplies no street address, residence verification, county or municipal tax jurisdiction. |
| Use disposition | Local validation of the publicly published source and an attributed, single-row factual extract for fictional rehearsal. Full-workbook and full-derived-table redistribution remain subject to approval of applicable terms. |

Worksheet row 19156 is the sole match for ZIP **15146**, area
`METRO38300M38300`, Pittsburgh, PA HUD Metro FMR Area. Its published gross
monthly rents from studio through four bedrooms are **$1,180, $1,250, $1,520,
$1,940 and $2,110**. The two-bedroom amount annualizes to $18,240.
The bounded reference extract uses an explicit December 2, 2026 as-of date.
The historic area-wide $1,389 monthly engineering fixture retains its own
version and behavior.

Run the importer against the original workbook to reproduce the row and full
normalized digest. It writes a new local file and validates that the 15146
extract matches the workbook before writing.

```sh
PYTHONPATH=src python scripts/normalize_hud_fy2027_safmr.py FY27_safmrs.xlsx fy2027-safmr.json
```

## Calculation and evidence boundary

The existing fictional detailed application saves an optional ZIP5 inside the
encrypted profile for its exact school, household, year and application. The
scoped director rehearsal displays the published housing reference for ZIP
15146 after the existing contributor-hold check. A reported ZIP leaves the
geographic need calculation unavailable under legacy policies. The reference
displays all bedroom levels because bedroom eligibility remains a policy
decision. The full workbook stays outside the runtime.

Regional calculation version `fictional-regional-need-v3` accepts an explicit,
versioned marginal schedule. The first lower bound is zero. Each following
lower bound equals the preceding upper bound and the final upper bound is open.
For available income `D`, each bracket uses the nonnegative intersection of its
interval with `[0, D]`. The exact numerator for that slice is its cents times
its rate in basis points. The calculator adds income and asset numerators and
rounds once using the explicit policy rule. Need floors at zero after
subtracting contribution from net eligible tuition. Current published policy
schemas continue to use their existing flat formulas. The marginal rates in
regression tests are synthetic.

A future school/year policy revision must pin the exact residence evidence,
datasets, income and deduction treatments, budget and tuition context. The
proposed calculation is `D=max(0,I-T-L-E)`, where eligible income `I` is
reduced by admitted taxes and mandatory deductions `T`, nonoverlapping normal
living allowances `L` and verified exceptions `E`. The income schedule and
eligible net asset contribution produce the expected household contribution.
The existing tuition, allocation, five-category eligibility and award
authorization controls govern subsequent steps. An approved immutable policy
and snapshot format remain prerequisites for those steps.

## Candidate nonhousing sources

| Source | Intended evaluation and limits |
| --- | --- |
| BLS Consumer Expenditure Surveys, 2025 | Retrieved the before-tax-income, consumer-unit-size, composition and one-year regional XLSX tables. Evaluate apparel, basic household supplies and essential transportation categories against household-size and region samples. Estimates are population means. Exclude discretionary spending and categories assigned to food, housing, taxes, healthcare or childcare. Treat suppressed estimates and the 2025 missing collection months explicitly. [BLS tables](https://www.bls.gov/cex/tables.htm), [2025 release](https://www.bls.gov/cex/notices/2026/annual-data-release-2025.htm) |
| USDA food plans, October 2026 | Retrieved the Thrifty and Low-Cost/Moderate-Cost/Liberal monthly PDFs issued in November. Sum published individual monthly amounts by eligible age category, apply the household-size factor, then annualize. Evaluate the published adult age and sex groupings for a privacy-minimized mapping. The plans price meals prepared at home and distinguish the contiguous United States from separately published materials for Alaska and Hawaii. Exclude food from any BLS category used alongside USDA. [USDA food plans](https://www.fna.usda.gov/research/cnpp/usda-food-plans/cost-food-monthly-reports) |
| AHRQ MEPS | Retrieved Research Findings #54, with MEPS Insurance Component estimates through 2024. Use employee-paid premiums and Household Component out-of-pocket estimates as separate benchmarks. Employer-paid amounts and deductions already counted elsewhere are excluded. Choose reporting periods and verify treatment of extraordinary costs before ingestion. [MEPS premiums](https://meps.ahrq.gov/data_files/publications/rf54/rf54.shtml), [MEPS Household Component](https://meps.ahrq.gov/mepsweb/survey_comp/household.jsp) |
| U.S. Department of Labor NDCP | Retrieved the 2008–2022 county XLSX. Compare year, provider type and child age, including school-age coverage, to eligible care actually required. The updated state-level series is a separate geography and release. A part-time contributor does not imply a full-time care requirement. [NDCP](https://www.dol.gov/agencies/wb/topics/featured-childcare) |
| Tax authorities | Prefer verified liability for the policy year and verified applicable payroll amounts. The fictional household lacks final liability evidence, filing and credit assumptions and verified municipal residence. Leave taxes unresolved for the fixture. A ZIP is insufficient to assign a Pennsylvania political subdivision. [IRS federal adjustments](https://www.irs.gov/newsroom/inflation-adjusted-tax-items-by-tax-year), [IRS payroll rates](https://www.irs.gov/taxtopics/tc751), [Pennsylvania income tax](https://www.pa.gov/agencies/revenue/resources/tax-types-and-information/personal-income-tax), [Pennsylvania local tax](https://dced.pa.gov/local-government/local-income-tax-information/) |
| Living Wage Institute / MIT | Use the Allegheny County estimates for independent reasonableness checks. The published full-time scenarios do not represent the Monroeville fixture’s full-time/part-time employment mix without further work. Commercial embedding or redistribution requires a rights determination. [Allegheny County](https://livingwage.mit.edu/counties/42003), [Usage FAQ](https://livingwage.mit.edu/pages/faqs) |

Original candidate file SHA-256 values recorded at retrieval follow. The
BLS workbook names are relative to its
[calendar-year mean and standard-error table directory](https://www.bls.gov/cex/tables.htm).

| Original file | SHA-256 |
| --- | --- |
| BLS `cu-composition-2025.xlsx` | `e4f09fa5778596435643182c12783d1f0db01f95b2a14146878133abad32125b` |
| BLS `cu-size-2025.xlsx` | `0680c2eae573523746d51b66cb6b961a2d6725e793e7855ddb1a72acf7939626` |
| BLS `cu-income-before-taxes-2025.xlsx` | `31e4bab8b4edc87763d55edcc3d5303d961bfbfcb168b2df04b6decd942e1c94` |
| BLS `cu-region-1-year-average-2025.xlsx` | `eeb656ae3c1d4b55be518c4896f4e02d763091703c752b1bf48eadff96441766` |
| USDA `CostofFoodOct2026Thrifty.pdf` | `b4c20d33aae988b6aadfff441e1f0f4e26d5ab4f6a850305a334c98affcfd02d` |
| USDA `CostofFoodOct2026LowModLib.pdf` | `3953ce67c9a1f47adc5d7fe18cf18fff04534cb3f00ba348b0cc08a4b804aff9` |
| Department of Labor `NDCP2022.xlsx` | `6722a36474118c1ef3ec0313e610a476c57a880a35f380cb8599841a8d4cce62` |
| AHRQ `rf54.pdf` | `2c398537d9a4bf37f76b914a0da236685e7255366254a22117057ae87cd25493` |

None of the candidate nonhousing inputs has an approved normalization or
commercial treatment. Preserve original and normalized checksums, effective
period, coverage, suppression rules and documented use rights when approving
each input.

## Public methodology comparison

- FACTS describes allocated household costs, reported capped core expenses,
  separately evaluated discretionary costs, income and adjustable liquid-asset
  contributions. Its published bands are 18.5%, 25%, 35% and 50%. The graphic
  depicts income after core expenses multiplied by a contribution factor,
  consistent with applying a selected rate to the whole balance. The PDF has
  no bracket-by-bracket worked example to establish its implementation.
  [Published assessment formula](https://resources.finalsite.net/images/v1753736384/whitefieldacademyorg/fpr8nscb9k5uidolbi7z/FGAA_Assessment_Formula_2.pdf)
- FAST currently advertises school-configurable parameters. ISM's public
  guidance describes the influence of local living costs and school philosophy
  on allowances. Its historical product description explicitly references
  local cost of living. Public material leaves current exact geographic
  granularity, household-size rule and arithmetic undisclosed.
  [FAST](https://isminc.com/edtech-solutions/fast),
  [ISM methodology guidance](https://www.isminc.com/index.php/consulting/publications/communitycorner/breaking-down-financial-aid-formula-private-schools)
- Clarity's published hypothetical adjusts after-tax net income. Dividing
  $97,723 by a 1.20 COLA yields about $81,436, as shown in the example.
  Clarity also describes configurable asset and expense treatment, verified
  tax data, conditional mobile intake and tuition-paying dependents.
  [COLA example](https://www.clarityschools.com/blog/making-fa-pop-why-cost-of-living-matters),
  [Application and policy controls](https://www.clarityschools.com/blog/clarity-resolves-financial-aid-pain-points-for-schools),
  [Tuition-paying children](https://www.clarityschools.com/blog/trust-but-verify-or-clarify)
- The historical SSS methodology describes family-size income protection,
  progressive assessment, student-owned asset contribution and multiple
  tuition-paying children. Its 2026–27 guide confirms a multi-child,
  multi-school application and a contribution estimate sent to schools.
  Current rate tables and exact historical parity are unverified.
  [Historical methodology](https://resources.finalsite.net/images/v1566562683/maorg/gu3kvlbydcefasxxjd2f/SSSMethodologyOverview.pdf),
  [2026–27 guide](https://www.solutionsbysss.com/wp-content/uploads/2025/08/WF-Applying-for-Financial-Aid-2026-27-1.pdf)

## Decisions for approval under Issue #46

These recommendations are pending. Product and affected school policy owners
approve methodology and numeric choices. Finance, privacy, legal or data
reviewers sign off where listed.

| Decision | Recommended starting option and evidence | Alternative and impact | Required approval |
| --- | --- | --- | --- |
| Food plan | Model USDA Low-Cost using published age groups and size adjustment. Quantify the distribution before selection. | Thrifty lowers allowances and generally raises contribution. Moderate-Cost has the opposite effect. Both use the same versioned interface. | Product, school and privacy review of demographics |
| Bedroom rule | Model a household composition schedule with documented accommodation exceptions. Report all HUD bedroom levels today. | Fixed two-bedroom rules are simple but misrepresent larger and smaller households. Adopt a documented mapping and test composition boundaries. | Product, school and fairness review |
| Housing treatment | Model standardized HUD gross rent. Handle verified exceptional housing separately with disjoint coverage. | Verified actual gross housing capped at HUD can lower allowances for households paying less and needs stronger evidence and review. | Product and school |
| Nonhousing allowances | Use disjoint food, basic apparel and supplies, transportation, healthcare and eligible care modules. Examine BLS means as benchmarks. | One bundled schedule reduces complexity and makes geographic and overlap explanations harder. | Product, school and dataset reviewers |
| Taxes and deductions | Use verified liability and separately attributed mandatory payroll deductions. Hold unresolved material items. | Pinned tax estimates can reduce review workload with error risk by filing status, credits and locality. Estimates need year-specific fixtures. | Product, finance and school |
| Rates and thresholds | Choose nonnegative marginal percentages through sensitivity and differential-impact analysis. Use cents throughout and round once. | A flat rate is easier to explain but shifts contribution across incomes. A whole-balance step can introduce cliffs. | Product, school and finance |
| Liquid asset protections and rates | Model a household-size protection amount and a separate explicit rate. Disallow use of unsecured debt against unrelated assets. | A uniform exemption is simpler. No exemption increases assessed contribution for cash-constrained households. | Product, school and finance |
| Home equity and retirement | Model capped or excluded primary-residence equity and protection for qualified retirement balances. Keep other property and distributions separately attributed. | Counting full restricted balances can raise contribution without increasing funds available for current tuition. | Product, school and fairness review |
| Business assets and income | Use documented household share, matched liabilities and explicit treatment of losses or transfers. Preserve distinct personal and business sources. | A summary-only basis reduces intake and makes overlap and liquidity harder to validate. | Product, finance and school |
| Exceptional expenses | Admit documented exceptional medical, disability or care costs outside standardized coverage, with fixed authority and recorded reason. | Broader or uncapped deductions increase calculated need and review variability. | Product, school and authorized reviewer |
| Multiple-school tuition | Require evidence of eligible net costs and allocate by net eligible cost with an exact cent reconciliation rule. | Equal allocation is simpler and may shift responsibility toward lower-cost students. | Product, school and finance |
| Missing, disputed and changed evidence | Mark review required. Reassess on explicit authorization and retain prior versions. | Narrow explicit non-applicability can reduce reviews for genuinely irrelevant fields. Contributor holds still apply. | Product, school and privacy |
| Geographic fallback | Hold unresolved or unsupported ZIPs. Model a separately approved area-level fallback with a provenance label and independent resolution. | An automatic fallback increases coverage at the cost of misclassification and can systematically shift need. | Product, school and dataset reviewers |
| Refresh and licensing | Pin full manifests by school/year. Review annual HUD/BLS releases and USDA updates on a documented cadence. Confirm rights before distribution. | More frequent publication improves currency but requires more validation and policies. Already-bound decisions remain reproducible. | Product, school, legal and data review |
| Scope of school configuration | Allow settings within approved ranges, require fairness review and publish immutable revisions. Keep verified eligibility for each category and separate award authority. | Broader defaults reduce onboarding effort while allowing more unexplained cross-school variation. | Product, school, legal and privacy |

## Encrypted submitted geographic context

The existing detailed household roster accepts optional adult employment
categories and broad dependent age groups. Employment is an applicant
declaration. It does not attribute verified income or establish care
eligibility. Age groups avoid collecting dates of birth. USDA source bands
differ from these groups, and policy approval is required before either a
more precise input or a mapping is adopted.

A detailed case with a reported residential ZIP or new roster facts includes
`synthetic-geographic-source-v1` in the review digest and the existing encrypted
submission and correction evidence. It binds the original financial questionnaire
revision, the effective submission version, the pinned school-year policy
identity and calculation version, resident household composition, and the
selected tuition applicants. The applicant's ZIP is labeled applicant-reported.
A matching row attaches the complete gross-rent row, geography, date and source
checksums. The source record remains available where the bounded extract has
no corresponding row. Corrections retain the geographic hold even when
inputs have been cleared.

Re-reading a historical record validates the frozen rent row against the
stored extract digest without consulting today's source files. Accepted
corrections become effective at a new source version. Existing decisions and
prior sources remain independently readable. Geographic evidence requires a
successor assessment policy before a legacy case can record a new assessment.

The scoped acceptance portal lets a family attach an exact server-generated
Monroeville residence PDF alongside its fictional tax document. The PDF
declares ZIP 15146 and a synthetic effective date of December 2, 2026. It
contains no address or household identifiers. A director with explicit
assessment permission can download the exact frozen PDF before confirming
it on the submitted case. Jireh checks the encrypted copy against the frozen document manifest,
the review digest, the source version, and current school authority. Active
contributor holds prevent the review.

The append-only review records the director's grant, evidence method, effective
date, document and source identities, and their SHA-256 digests. The application
authenticates the binding with its evidence key after checking the decrypted
source. The database enforces scoped relationships and immutability. Migration
rollback refuses to discard a populated review journal. The existing
encrypted application preserves the reported facts. A new effective version
requires a fresh review even when the ZIP is unchanged. Staff can read the
earlier review against its original or corrected source. The current
director status labels this as supported by a fictional document. Commercial
residence evidence methods, dataset selection and successor policy approval
remain pending. The legacy assessment hold continues to apply.

## Normalized USDA source for policy evaluation

The November 2026 issue of the October 2026 U.S. average food-at-home report
is available as an offline, deterministic normalized source for review.
`scripts/normalize_usda_food_costs.py` verifies the original PDF checksum and
all 15 published age-and-sex groups in each report. It stores monthly amounts
as integer cents and preserves the official household-size adjustments. The
Low-Cost, Moderate-Cost and Liberal output retains its normalized SHA-256
`7ea7f390f5946ccac8f8af119ca26df848706c244c24b62b417d028e2c8cc13a`.
The separate Thrifty output is
`d79ffd0c4dfacf10d92bebcff9e030a350ef3ee1e04fa46ece2fc238d07d620d`.

For illustration, consider one adult in each published female and male group,
both ages 20–50, and one child in each of the 6–8 and 9–11 groups. Thrifty
uses its 20–50 group. The other plans use their 19–50 group. No size adjustment
applies to four people. The Thrifty comparison matches USDA's published
reference family total.

| October 2026 source plan | Monthly | Annual |
| --- | ---: | ---: |
| Thrifty | $1,024.60 | $12,295.20 |
| Low-Cost | $1,129.00 | $13,548.00 |
| Moderate-Cost | $1,392.70 | $16,712.40 |
| Liberal | $1,684.60 | $20,215.20 |

The Low-Cost plan prices food $1,252.80 higher per year than Thrifty.
Moderate-Cost is a further $3,164.40 higher. The allowance difference flows to
available income before brackets and floors. Product and privacy approval of
the food plan and demographic mapping remains pending. These sources cover
food prepared at home, so any allowance based on them excludes the same BLS
food expenses. Food away from home and household supplies are separate.
[USDA Thrifty report](https://www.fns.usda.gov/sites/default/files/resource-files/CostofFoodOct2026Thrifty.pdf),
[USDA Low-Cost, Moderate-Cost and Liberal report](https://www.fns.usda.gov/sites/default/files/resource-files/CostofFoodOct2026LowModLib.pdf)

The ZIP 15146 two-bedroom housing allowance is $3,240 higher annually than
the one-bedroom reference and $5,040 lower than the three-bedroom reference.
Bedroom eligibility materially affects available income before any marginal
contribution is applied. For the Bennett checking and savings balances of
$3,700, each percentage point of asset contribution would be $37 annually
before a protection allowance and result rounding. The bedroom rule, asset
protection and contribution rate remain separate policy decisions.

The authenticated Bennett regression uses the two fictional school names,
two Bennett students, $86,000 aggregate annual wages, reported $2,150 rent
and the directly representable balances and expenses. Its tuition setup uses
two $12,500 grade-band charges to represent the approved $25,000 gross
tuition, a fictional June 30 balance date and a 6–11 age band for each
dependent. Combined utilities and combined vehicle payments await a source
representation that preserves their coverage. The fictional street address
and individual wage attribution also await suitable evidence fields.
The regression verifies submission and authorized readback with geographic
need held under the legacy collection policy.

## Normalized BLS expenditure benchmarks

`scripts/normalize_bls_ce_benchmarks.py` checks the four original workbook
hashes above and writes deterministic local JSON for nine expenditure items.
The 2025 tables were released October 29, 2026. They provide 288 observations
across 32 separately published consumer-unit groups. Each observation retains
its source column and item row, annual mean and standard error in exact cents,
and relative standard error in basis points. Blanks and suppressed values stay
unavailable. BLS cautions against treating estimates with a relative standard
error of 25% or more as precise. BLS adjusted survey weights for missed
collection in October and November 2025.

| Published group | Housekeeping supplies mean (RSE) | Apparel and services mean (RSE) |
| --- | ---: | ---: |
| Northeast, all consumer units | $924 (8.04%) | $2,320 (8.02%) |
| United States, four people | $1,026 (6.69%) | $2,816 (11.29%) |

These figures describe separate populations. They cannot be combined to derive
an estimate for a four-person household in the Northeast or for a specific ZIP.
Reported means include choices beyond basic needs. Apparel and housekeeping
means may inform an allowable basket once its coverage is defined. Public and
other transportation needs a policy definition of eligible travel. Insurance
and medical services require review against verified premiums and covered
expenses. The food-at-home item is available for comparison with USDA.
It must be excluded from any allowance that already uses USDA food costs.
HUD-covered utilities are outside this extract. No benchmarks are loaded by the
assessment runtime. Any policy use requires product and school approval.

BLS identifies its published tabular data as public-domain material and requests
source attribution. The normalized schema is `bls-ce-expenditure-benchmarks-v1`.
Its SHA-256 is `ad4b158bf7995a348a52e2808415d07b6740a67f8814dbf66771a0922238dd9f`,
verified by repeat ingestion of the four original workbooks.
[BLS tables](https://www.bls.gov/cex/tables.htm),
[2025 release](https://www.bls.gov/cex/notices/2026/annual-data-release-2025.htm),
[Annual news release](https://www.bls.gov/news.release/cesan.nr0.htm),
[BLS use and attribution](https://www.bls.gov/opub/copyright-information.htm)

```sh
python scripts/normalize_bls_ce_benchmarks.py workbook-directory bls-ce-benchmarks.json
```

## Geographic arithmetic and policy terms

The geographic candidate uses the existing marginal regional calculator.
It requires independently pinned, JSON-serializable school-year policy terms
with an effective date interval, the regional table digest, and the component
table digest. Component rows distinguish region and resident household size.
Every component carries a dataset version, digest, amount, and declared
expense categories. A selected component total must reconcile to the
independently pinned aggregate amount for the same household and region.

The calculation uses integer cents bounded to the persisted signed 64-bit
cent range. It subtracts permitted tax and additional
deductions once, floors available income at zero, and applies asset protection
to eligible net balances after admitted liabilities. A duplicate deduction
source item or expense category fails validation across the deductions and
standard allowance, including where the housing line covers basic utilities.
Income and asset contributions share the existing total rounding rule. The
in-scope income contribution is rounded under that rule and the asset line
receives the rounding remainder so both lines reconcile to the total.

### Successor school-year policy admission

The existing policy journal can record a V4 revision in the disposable
acceptance profile with explicit publication permission and the geographic
policy flag. The revision pins the calculation terms, independent aggregate
allowance data, normalized component allowances and the FY2027 HUD workbook
and extract. The aggregate and component amounts must reconcile for each
household basis. The initial extract admits its one published HUD area and
requires the housing component to match the policy bedroom count and include
basic utilities.

New V4 applications carry the exact collection revision into their encrypted
submission and corrections. The assessment workflow checks that revision,
the tuition plan, effective period, matching authenticated residence review
and household allowance row before showing the admitted amounts to a director.
A later publication leaves the stored policy attached to the historical
record. Older V3 geographic records stay on their existing hold until an
explicit reassessment path is available.

The Bennett regression uses the published $18,240 annual two-bedroom housing
amount and a synthetic $12,000 food component. The food amount, rates, and
asset assumptions exercise policy validation. The submitted assessment
stays on hold for authorized monetary evidence. The restricted deployment
journal keeps its existing policy admission rules. Commercial policy approval
and deployment certification remain under issues #46 and #48.


### Bounded reference-year federal tax treatment

The immutable geographic terms version
`fictional-geographic-reference-tax-2025-line22-v1` explicitly opts into a
2025 reference-year amount for the 2026 financial reporting profile. It
permits only the federal income-tax category and no additional-expense
categories. It uses the sum of the reported 2025 Form 1040 line 22 amounts
for complete, disjoint, currently reviewed filing units (one amount per
return, never per spouse). It does not use total tax on line 24, other taxes
on line 23, withholding, estimated payments, refunds or amounts owed.
[IRS 2025 Form 1040](https://www.irs.gov/pub/irs-pdf/f1040.pdf), page 2,
distinguishes these quantities.

This is an explicit reference-year assessment convention for disposable
fictional acceptance, not a claim of actual 2026 liability or independently
verified IRS data. Current income, assets and liabilities continue to come
from the separately reviewed, exact frozen financial profile. Existing
changed-income and incomplete-source holds remain. Unadmitted tax and
expense categories require a separate evidence contract and policy. A
different reporting/reference year requires another reviewed version.

The encrypted monetary review binds the complete typed-document inventory,
current receipt identity and digest, reviewer time, each current return's
exact document/line identity and member coverage, and the explicit
reference-year deduction. New preview, assessment and award reliance
re-derives and authenticates that basis; historical replay does not require
an active fixture or change prior records. Legacy generic sample policies
cannot substitute for typed tax review. Existing independent school
authority, budget and restricted-runtime holds remain unchanged.


#### Signed director assessment action

For the exact reference-year policy, the existing school case workspace offers
the assessment form only when the current authorized reviewer has a complete
authenticated tax receipt and a ready, matching registered assessment fixture.
The form binds the displayed receipt, review digest and fixture revision.
The server independently rebuilds the monetary basis from the frozen profile
and authenticated evidence; arbitrary client monetary values are not admitted.
Missing, disabled, stale or mismatched evidence continues to hold the action.
The reported reference-year amount is distinguished from current-year tax
liability in the confirmation. The family projection never carries private
receipt identifiers. Existing geographic award checks remain independent of
assessment availability. Restricted-runtime geographic writes remain held.
