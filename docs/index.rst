=================
Life Model Canada
=================

**See how one money decision changes the rest of an Ontario household’s plan.**

Life Model Canada projects an Ontario household's cash flow, balances and
personal tax one month at a time. You describe the household in a YAML or JSON
file, run it, then change one decision and see how it affects cash, taxes,
mortgage debt and net worth. Every dollar the model moves goes
into a ledger you can inspect. Strict checks confirm that no money appears or
disappears along the way.

Questions you can put to it
===========================

- Can RRIF withdrawals cover C$2,000 a month, and what's left after the tax
  bill? Start with the :doc:`retirement quickstart <ontario-quickstart>`.
- Move in spring or autumn? Take a 20- or 25-year repayment period? Draw on the
  TFSA or the RRSP first? Which plan still works if the mortgage rate is 6%?
  See the :doc:`joint search <ontario-optimization>`.
- Will cash cover the mortgage at maturity, or do I need the bridge line? What
  does Toronto's land transfer tax add at closing? What changes if the house
  becomes a rental? See :doc:`property, mortgages and debt <ontario-housing>`.
- How do CPP, OAS and RRIF income land on one return, including OAS recovery?
  See :doc:`retirement income and tax <ontario-retirement-tax>`.
- Can dividends from my own corporation cover household shortfalls before I
  touch the RRSP? See :doc:`working income and CCPCs <ontario-working-income>`.

Every example uses a synthetic household. Run any of them yourself and compare
your results with the guides.

Can a retiree spend C$2,000 a month?
====================================

A fictional Ontario resident, age 71, starts 2026 with C$1,000 in the bank and
C$600,000 in a RRIF. They spend C$24,000 a year. After you
:doc:`install the fork <install>`, run the example from the repository root and
then try a C$2,500 monthly budget.

.. code-block:: bash

    spec=examples/canada/ontario-retirement-2026.json
    life-model run "$spec" --seed 1 --checks strict --out "$(mktemp -d)"
    life-model compare "$spec" --seed 1 --checks strict \
      --set 'people[synthetic].spending.amount_annual=30000'

.. list-table:: End of 2027, nominal Canadian dollars
   :header-rows: 1

   * - Result
     - C$2,000 a month
     - C$2,500 a month
   * - Bank balance
     - C$14,041
     - C$2,041
   * - Net worth
     - C$550,581
     - C$538,581
   * - Years with bills carried as debt
     - 0
     - 0

Both budgets work for the two years modeled. In both runs, the 2027 return
still has C$1,089.89 due in 2028, so the higher budget leaves a thin cushion.
The :doc:`quickstart <ontario-quickstart>` shows where to find that balance.

Stress-test decisions that interact
===================================

The :doc:`joint search <ontario-optimization>` tries all eight combinations of
move date, repayment period and withdrawal order for a synthetic retiree who
sells one home and buys another in 2027. Each plan must still fund at least
C$105,990 of spending if the mortgage rate rises from 2% to 6%. Two plans pass.
The winner, an April move with a 20-year repayment period that draws on the
TFSA before the RRSP, funds C$107,334 at 2% and C$105,992 at 6%. It clears
the bar by C$2. If you raise the minimum by C$10, no plan qualifies.

What it covers
==============

The Canadian path applies federal and Ontario rules to the income it models.
It covers RRSP, RRIF and TFSA accounts, CPP and OAS, and home purchases,
mortgages, bridge lines and rental conversions. It also handles employee
options, USD cash and a wholly owned CCPC. Other provinces, cross-border
returns and GIS are outside its scope. Built-in tax tables cover 2026 and
2027. You supply benefit amounts, growth rates and settlement dates, and the
model projects the resulting cash flows and taxes. The
:doc:`household guide <ontario-households>` lists supported configurations.

.. toctree::
   :maxdepth: 1
   :caption: Get started

   install
   ontario-quickstart

.. toctree::
   :maxdepth: 1
   :caption: Ontario task guides

   ontario-households
   ontario-working-income
   registered-accounts
   ontario-retirement-tax
   ontario-housing
   ontario-optimization
   ontario-integrated-example

.. toctree::
   :maxdepth: 1
   :caption: Reference

   cli
   household-spec
   units-and-conventions
   outputs
   apidoc
   constructor-cheatsheet
   reconciliation
   configuration
   design
   license

.. toctree::
   :maxdepth: 1
   :caption: Inherited U.S. compatibility

   inherited
   Modeling a U.S. household <modeling-a-household>
   backtest-2020-2025
   Household modeling agent skill <agent-skills/model-household/SKILL>

The fork's `README <https://github.com/RoLoTo/life-model-ca#readme>`_ and
`AGENTS.md <https://github.com/RoLoTo/life-model-ca/blob/main/AGENTS.md>`_
cover repository navigation and contributor workflows. Spencer Williams created
the original Life Model project, which is distributed under the :doc:`license`.

Indices and tables
==================

* :ref:`genindex`
* :ref:`modindex`
* :ref:`search`
