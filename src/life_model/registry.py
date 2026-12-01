# Copyright 2025 Spencer Williams
#
# Use of this source code is governed by an MIT license:
# https://github.com/sw23/life-model/blob/main/LICENSE

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # Registry item types, referenced only as string type arguments in the registry bases below
    # (ruff does not count those as uses; mypy needs them resolved).
    from .account.bank import BankAccount  # noqa: F401
    from .account.brokerage import BrokerageAccount  # noqa: F401
    from .account.fixed_income import FixedIncomeHolding  # noqa: F401
    from .account.hsa import HealthSavingsAccount  # noqa: F401
    from .account.job401k import Job401kAccount  # noqa: F401
    from .account.pension import Pension  # noqa: F401
    from .account.roth_IRA import RothIRA  # noqa: F401
    from .account.traditional_IRA import TraditionalIRA  # noqa: F401
    from .asset import Asset  # noqa: F401
    from .charity.daf import DonorAdvisedFund  # noqa: F401
    from .charity.donation import Donation  # noqa: F401
    from .debt.car_loan import CarLoan  # noqa: F401
    from .debt.credit_card import RevolvingDebt  # noqa: F401
    from .debt.heloc import HomeEquityLine  # noqa: F401
    from .debt.student_loan import StudentLoan  # noqa: F401
    from .dependents.child import Child  # noqa: F401
    from .dependents.dependent import Dependent  # noqa: F401
    from .dependents.plan529 import Plan529  # noqa: F401
    from .estate.trust import Trust  # noqa: F401
    from .healthcare.long_term_care import LongTermCare  # noqa: F401
    from .healthcare.medical_costs import MedicalCosts  # noqa: F401
    from .healthcare.medicare import Medicare  # noqa: F401
    from .housing.apartment import Apartment  # noqa: F401
    from .housing.home import Mortgage  # noqa: F401
    from .insurance.annuity import Annuity  # noqa: F401
    from .insurance.general_insurance import Insurance  # noqa: F401
    from .insurance.life_insurance import LifeInsurance  # noqa: F401
    from .people.person import Person
    from .work.job import Job  # noqa: F401


class Registry[T](ABC):
    """Abstract base class for registries that manage relationships between entities"""

    def __init__(self):
        self._items: dict[str, list[T]] = {}

    @abstractmethod
    def _get_key(self, owner: "Person") -> str:
        """Get the unique key for an owner"""

    def register(self, owner: "Person", item: T) -> None:
        """Register an item for an owner"""
        key = self._get_key(owner)
        if key not in self._items:
            self._items[key] = []
        self._items[key].append(item)

    def unregister(self, owner: "Person", item: T) -> bool:
        """Unregister an item for an owner. Returns True if item was found and removed"""
        key = self._get_key(owner)
        if key in self._items and item in self._items[key]:
            self._items[key].remove(item)
            if not self._items[key]:
                del self._items[key]
            return True
        return False

    def get_items(self, owner: "Person") -> list[T]:
        """Get all items for an owner"""
        key = self._get_key(owner)
        return self._items.get(key, [])

    def clear(self, owner: "Person") -> None:
        """Clear all items for an owner"""
        key = self._get_key(owner)
        if key in self._items:
            del self._items[key]

    def get_all_items(self) -> list[T]:
        """Get all items across all owners"""
        all_items = []
        for items in self._items.values():
            all_items.extend(items)
        return all_items


class PersonRegistry[T](Registry[T]):
    """Registry that uses Person's unique_id as the key"""

    def _get_key(self, owner: "Person") -> str:
        return str(owner.unique_id)


class BankAccountRegistry(PersonRegistry["BankAccount"]):
    """Registry for managing BankAccount relationships"""


class BrokerageAccountRegistry(PersonRegistry["BrokerageAccount"]):
    """Registry for managing BrokerageAccount relationships"""


class HSARegistry(PersonRegistry["HealthSavingsAccount"]):
    """Registry for managing Health Savings Account relationships"""


class RothIRARegistry(PersonRegistry["RothIRA"]):
    """Registry for managing Roth IRA relationships"""


class TraditionalIRARegistry(PersonRegistry["TraditionalIRA"]):
    """Registry for managing Traditional IRA relationships"""


class Job401kRegistry(PersonRegistry["Job401kAccount"]):
    """Registry for managing 401k account relationships"""


class JobRegistry(PersonRegistry["Job"]):
    """Registry for managing Job relationships"""


class AssetRegistry(PersonRegistry["Asset"]):
    """Registry for managing owned assets"""


class ApartmentRegistry(PersonRegistry["Apartment"]):
    """Registry for managing Apartment relationships"""


class LifeInsuranceRegistry(PersonRegistry["LifeInsurance"]):
    """Registry for managing LifeInsurance policy relationships"""


class GeneralInsuranceRegistry(PersonRegistry["Insurance"]):
    """Registry for managing general Insurance policy relationships"""


class AnnuityRegistry(PersonRegistry["Annuity"]):
    """Registry for managing Annuity relationships"""


class Plan529Registry(PersonRegistry["Plan529"]):
    """Registry for managing 529 Plan relationships"""


class DonationRegistry(PersonRegistry["Donation"]):
    """Registry for managing Donation relationships"""


class DonorAdvisedFundRegistry(PersonRegistry["DonorAdvisedFund"]):
    """Registry for managing DonorAdvisedFund relationships"""


class CarLoanRegistry(PersonRegistry["CarLoan"]):
    """Registry for managing CarLoan relationships"""


class CreditCardRegistry(PersonRegistry["RevolvingDebt"]):
    """Registry for managing credit-card / revolving-debt relationships"""


class StudentLoanRegistry(PersonRegistry["StudentLoan"]):
    """Registry for managing StudentLoan relationships"""


class MortgageRegistry(PersonRegistry["Mortgage"]):
    """Registry for managing Mortgage relationships"""


class HomeEquityLineRegistry(PersonRegistry["HomeEquityLine"]):
    """Registry for home equity lines of credit"""


class MedicalCostsRegistry(PersonRegistry["MedicalCosts"]):
    """Registry for managing per-person MedicalCosts agents"""


class MedicareRegistry(PersonRegistry["Medicare"]):
    """Registry for managing per-person Medicare agents"""


class LongTermCareRegistry(PersonRegistry["LongTermCare"]):
    """Registry for managing per-person LongTermCare agents"""


class ChildRegistry(PersonRegistry["Child"]):
    """Registry for managing Child (dependent) relationships"""


class QualifyingRelativeRegistry(PersonRegistry["Dependent"]):
    """Registry for qualifying relatives (dependents other than children, e.g. a parent)"""


class PensionRegistry(PersonRegistry["Pension"]):
    """Registry for managing Pension (defined-benefit) relationships"""


class FixedIncomeRegistry(PersonRegistry["FixedIncomeHolding"]):
    """Registry for managing fixed-income holdings (CDs, Treasuries, I bonds, bond funds)"""


class TrustRegistry(PersonRegistry["Trust"]):
    """Registry for managing Trust relationships (keyed by the grantor)"""


class ModelRegistries:
    """Container for all registries in a model"""

    def __init__(self):
        self.bank_accounts = BankAccountRegistry()
        self.brokerage_accounts = BrokerageAccountRegistry()
        self.hsa_accounts = HSARegistry()
        self.roth_iras = RothIRARegistry()
        self.traditional_iras = TraditionalIRARegistry()
        self.canadian_deferred = PersonRegistry()
        self.tfsas = PersonRegistry()
        self.job_401k_accounts = Job401kRegistry()
        self.jobs = JobRegistry()
        self.assets = AssetRegistry()
        self.apartments = ApartmentRegistry()
        self.life_insurance_policies = LifeInsuranceRegistry()
        self.general_insurance_policies = GeneralInsuranceRegistry()
        self.annuities = AnnuityRegistry()
        self.plan_529s = Plan529Registry()
        self.donations = DonationRegistry()
        self.donor_advised_funds = DonorAdvisedFundRegistry()
        self.car_loans = CarLoanRegistry()
        self.credit_cards = CreditCardRegistry()
        self.student_loans = StudentLoanRegistry()
        self.mortgages = MortgageRegistry()
        self.home_equity_lines = HomeEquityLineRegistry()
        self.medical_costs = MedicalCostsRegistry()
        self.medicare = MedicareRegistry()
        self.long_term_care = LongTermCareRegistry()
        self.children = ChildRegistry()
        self.qualifying_relatives = QualifyingRelativeRegistry()
        self.pensions = PensionRegistry()
        self.fixed_income = FixedIncomeRegistry()
        # Trusts are keyed by their grantor. They are deliberately kept out of iter_registries so
        # the generic estate reassignment does not move them; death handling for trusts is explicit
        # (revocable trusts pay out, irrevocable trusts survive) — see Person.die.
        self.trusts = TrustRegistry()

    def clear_all(self, owner: "Person") -> None:
        """Clear all registries for a specific owner"""
        self.bank_accounts.clear(owner)
        self.brokerage_accounts.clear(owner)
        self.hsa_accounts.clear(owner)
        self.roth_iras.clear(owner)
        self.traditional_iras.clear(owner)
        self.canadian_deferred.clear(owner)
        self.tfsas.clear(owner)
        self.job_401k_accounts.clear(owner)
        self.jobs.clear(owner)
        self.homes.clear(owner)
        self.apartments.clear(owner)
        self.life_insurance_policies.clear(owner)
        self.general_insurance_policies.clear(owner)
        self.annuities.clear(owner)
        self.plan_529s.clear(owner)
        self.donations.clear(owner)
        self.donor_advised_funds.clear(owner)
        self.car_loans.clear(owner)
        self.credit_cards.clear(owner)
        self.student_loans.clear(owner)
        self.mortgages.clear(owner)
        self.home_equity_lines.clear(owner)
        self.medical_costs.clear(owner)
        self.medicare.clear(owner)
        self.long_term_care.clear(owner)
        self.children.clear(owner)
        self.qualifying_relatives.clear(owner)
        self.pensions.clear(owner)
        self.fixed_income.clear(owner)
        self.trusts.clear(owner)

    def iter_registries(self) -> list[Registry]:
        """All registries in the container, for owner-agnostic bulk operations."""
        return [
            self.bank_accounts,
            self.brokerage_accounts,
            self.hsa_accounts,
            self.roth_iras,
            self.traditional_iras,
            self.canadian_deferred,
            self.tfsas,
            self.job_401k_accounts,
            self.jobs,
            self.assets,
            self.apartments,
            self.life_insurance_policies,
            self.general_insurance_policies,
            self.annuities,
            self.plan_529s,
            self.donations,
            self.donor_advised_funds,
            self.car_loans,
            self.credit_cards,
            self.student_loans,
            self.mortgages,
            self.home_equity_lines,
            self.medical_costs,
            self.medicare,
            self.long_term_care,
            self.children,
            self.qualifying_relatives,
            self.pensions,
            self.fixed_income,
        ]

    def transfer_owner(self, old_owner: "Person", new_owner: "Person") -> None:
        """Move every registered item from ``old_owner`` to ``new_owner``.

        Only the registry bookkeeping is updated here; callers are responsible for updating each
        item's own owner reference (``item.person`` / ``item.owner``).
        """
        for reg in self.iter_registries():
            for item in list(reg.get_items(old_owner)):
                reg.unregister(old_owner, item)
                reg.register(new_owner, item)
