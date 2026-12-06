# Ontario property, mortgages and debt

Use one home ID through purchase, financing, rental conversion and sale.
Run the synthetic closing from the checkout.

```sh
life-model run examples/canada/cash-funded-closing.json --checks strict --out "$(mktemp -d)"
```

See the [household spec](household-spec.md) for opening positions and event fields.

## Mortgage payoff at maturity

Add `pay_mortgage_at_maturity` with the home id, a full calendar date,
and the interest due on that date. The event uses the loan’s current
principal and settled bank cash. Optionally set `cash_floor` for a
minimum cash balance after the payoff. A share sale already awaiting
settlement makes its proceeds available on the settlement date.

Successful payoffs post principal and interest separately to the
ledger. If the payoff is underfunded, the CLI returns
`mortgage_payoff_shortfall` with the date, required payoff, available
bank cash and shortfall. The scenario stops before any partial payment.

## Approved bridge credit

Declare a `bridge_line` for an owned home with its approved limit and
annual rate. Reference its id as `bridge` on a mortgage maturity event.
The model draws only the amount needed to pay the mortgage and
preserve the stated cash floor. A limit below that required amount
leaves both debts as they were and reports the residual funding gap.

Use a dated `repay_bridge` event to pay from settled bank cash. A sale of
the securing home can also discharge the line from its proceeds. The default simple interest mode uses actual elapsed calendar days divided
by 365 and settles accrued interest with principal. Choose
`interest_mode: compound_monthly` to capitalize interest at month end or
`interest_mode: monthly_interest` to bill it monthly. Use the approved terms of the
particular facility when setting the credit limit and rate.

## Ontario and Toronto closing costs

For a cash-funded purchase, set `cash_funding.land_transfer_tax` to
`ontario` or `toronto` and enter the other closing fees in
`cash_funding.closing_costs`. The purchase price is the consideration.
Toronto adds the municipal charge to the provincial charge. The total
flows into the down payment and mortgage funding calculation on the
purchase date. Leave the tax option unset to supply an all-in closing
cost from a statement or quote.

The calculation covers ordinary resale purchases of one or two
single-family residences, without rebates or non-resident taxes. It
supports the 2017 Ontario schedule and the Toronto schedule effective
April 1, 2026. Future scenario dates carry those rates forward.

For a sale, enter the commission including applicable tax in
`selling_cost_pct` and fixed fees in `selling_cost_fixed`. The sale
price determines the commission, and both costs reduce settled proceeds.

- [Ontario land transfer tax](https://www.ontario.ca/document/land-transfer-tax/calculating-land-transfer-tax)
- [Toronto municipal land transfer tax](https://www.toronto.ca/services-payments/property-taxes-utilities/municipal-land-transfer-tax-mltt/municipal-land-transfer-tax-mltt-rates-and-fees/)

## Month-end mortgage prepayments

Add the mortgaged home's id as a `cash_allocation` target for recurring prepayment.
The policy's `cash_floor`, dated reserves and `reserve_ontario_tax` protect cash before
the monthly allocation. For a one-off payment, use `prepay_mortgage` with an `amount`
and the last day of the month.

For a capped mortgage, put `prepayment_privilege` on the mortgage or on
the purchase's `cash_funding`. Supply the first eligible `anniversary`
date, the `annual_limit_pct` of original principal, and any `used`
amount for the opening contract period. Unused privilege expires at
each anniversary. An event with no cap assumes penalty-free prepayments
on its scheduled dates. The lender's terms determine the permissible
dates and amounts. A dated rate renewal can replace the cap using the
new contract terms.

Prepayments reduce principal in the native housing ledger without
changing the regular payment. The next month's interest uses the lower
balance. The `mortgage_prepayment` event records the available cash,
tax buffer, requested amount and remaining privilege.

[FCAC mortgage prepayment guidance](https://www.canada.ca/en/financial-consumer-agency/services/mortgages/reduce-prepayment-penalties.html)

## Mortgage quotes and renewals

On a mortgage or a purchase's `cash_funding`, use
`rate_compounding: semiannual` for a quote compounded twice yearly.
Enter the annual interest rate shown in the contract. The monthly
payment and balance use the equivalent monthly rate.

Schedule `renew_mortgage` on the first day of the month when the rate
changes. The first regular payment of that month uses the replacement
rate and the outstanding principal. Omit `amortization_months` to keep
the scheduled months remaining. Enter the new contract's
`prepayment_privilege`, or `uncapped` when there is no agreed limit. A
privilege can name a `basis_amount` if the lender uses a different
amount from the balance at renewal.

This event models the regular monthly payment on the remaining loan.
It covers rate renewals with zero fees and zero additional borrowing.
Schedule any later renewals explicitly. Midmonth repricing, changes to
payment frequency, and renewal fees require separate modelling.

[FCAC quoted fixed-rate example](https://www.canada.ca/en/financial-consumer-agency/services/industry/bulletins/information-box-examples/credit-agreement-fixed-mortgage.html)
[FCAC renewal guidance](https://www.canada.ca/en/financial-consumer-agency/services/mortgages/renew-mortgage.html)

## Surplus to taxable savings

Set a `cash_allocation` target with `timing: year_end` to sweep into an owned
interest-bearing bank. Set `source_bank` to hold the floor in the checking account.
Use the target's `start` and `end` dates to limit the sweep. The destination stays
spendable and its credited interest flows into the Ontario return.

[CRA interest and other investment income](https://www.canada.ca/en/revenue-agency/services/tax/individuals/topics/about-your-tax-return/tax-return/completing-a-tax-return/personal-income/line-12100-interest-other-investment-income.html)


## Convert a home to a rental

Supply `convert_home_to_ontario_rental` with an owned home id, the first day
of the lease month, the conversion fair market value, effective monthly rent
(after vacancy), operating costs, and the eligible share of mortgage
interest. Specify the full pre-conversion principal-residence exemption
explicitly. The engine retains the existing debt and begins rental income
that month. Use `canadian_rental_sale` for the eventual taxable sale. Any
cash-out refinance has to be a separately authorized scenario event.

## Sale of an eligible principal residence

Schedule a separate `sell_home` event with
`canadian_principal_residence: true` for a fully exempt gain. Supply that
designation only after establishing eligibility. The ordinary housing
ledger pays the selling costs and secured debt and moves the proceeds
to the owner's cash. The Ontario policy applies the full exemption.
The projection accepts the designation as an input. It covers a fully
exempt disposition and leaves preparation of Schedule 3 and Form
T2091(IND) to the taxpayer.
[CRA principal residence guidance](https://www.canada.ca/en/revenue-agency/services/tax/individuals/topics/about-your-tax-return/tax-return/completing-a-tax-return/personal-income/line-12700-capital-gains/principal-residence-other-real-estate.html)
