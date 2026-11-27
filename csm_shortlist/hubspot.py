"""HubSpot Service BIK / Service Manifest deals: MRR, owning CSM and the CSM motion stage per company.

Input is the TSV that query_crm_data returns for
  SELECT COMPANY.name, pipeline, dealstage, hubspot_owner_id, amount_in_home_currency FROM DEAL
  WHERE hubspot_owner_id IN (<CSM owner ids>) AND pipeline IN (<Service BIK>, <Service Manifest>)
HubSpot is the source of truth for MRR; the CSM sheet fills in when a deal has no amount.
"""
import re

# Stages that mean a CSM motion is already running, so the account is not a fresh pick this week.
IN_FLIGHT_STAGES = ("Accounts for this week", "Outreach Sent", "Solution pitched", "Solutioning completed")
# Stages that mean the account needs retention, not an upsell.
RETENTION_STAGES = ("Churned", "Churn Notice")
# The CSM sheet tops out at $5,000/mo; larger HubSpot amounts were entered in INR, so they are not used.
MAX_USD_MRR = 5000
NAME_NOISE = re.compile(r"\b(bik|manifest|new deal|inc|llc|pvt|ltd|private|limited)\b")


def company_key(name):
    s = NAME_NOISE.sub(" ", (name or "").lower().split(" - ")[0])
    return re.sub(r"[^a-z0-9]", "", s)


class Deal:
    def __init__(self, row):
        self.pipeline = row["Pipeline [pipeline]"].split(" (")[0]
        self.stage = row["Deal Stage [dealstage]"].split(" (")[0]
        self.company = row["Company name [name]"].strip()
        self.owner = row["Deal owner [hubspot_owner_id]"].split(" (")[0].strip()
        self.id = row["Deal [hs_object_id]"].strip()
        self.shared = False
        raw = row["Amount in company currency [amount_in_home_currency]"].strip()
        self.amount = float(raw) if re.fullmatch(r"[0-9.]+", raw) else 0.0

    @property
    def churned(self):
        return self.stage.startswith(RETENTION_STAGES)

    @property
    def in_flight(self):
        return self.stage.startswith(IN_FLIGHT_STAGES)


class CompanyDeals:
    def __init__(self, name):
        self.name = name
        self.deals = []

    @property
    def mrr(self):
        """MRR: the largest usable live deal per pipeline, summed across Service BIK and Service Manifest.

        Taking the largest per pipeline (not the sum) stops duplicate or renewal deals double counting.
        A deal tied to several different companies (a group deal) or with an INR-sized amount is skipped,
        so the CSM sheet fills in instead.
        """
        best = {}
        for d in self.deals:
            if d.churned or d.shared or d.amount > MAX_USD_MRR:
                continue
            best[d.pipeline] = max(best.get(d.pipeline, 0.0), d.amount)
        return sum(best.values())

    @property
    def skipped_amounts(self):
        return [d for d in self.deals if not d.churned and (d.shared or d.amount > MAX_USD_MRR) and d.amount > 0]

    @property
    def owner(self):
        live = [d for d in self.deals if not d.churned] or self.deals
        return max(live, key=lambda d: d.amount).owner

    @property
    def all_churned(self):
        return all(d.churned for d in self.deals)

    @property
    def motion(self):
        """The in-flight or retention stage to report, if any."""
        for d in self.deals:
            if d.in_flight:
                return f"{d.pipeline}: {d.stage}"
        for d in self.deals:
            if d.churned:
                return f"{d.pipeline}: {d.stage}"
        return ""


class HubSpotDeals:
    def __init__(self, path=None):
        self.companies = {}
        if not path:
            return
        lines = open(path).read().split("\n")
        header = lines[0].split("\t")
        for line in lines[1:]:
            if "\t" not in line:
                continue
            d = Deal(dict(zip(header, line.split("\t"))))
            k = company_key(d.company)
            if d.company == "Unassigned" or len(k) < 3:
                continue
            company = self.companies.setdefault(k, CompanyDeals(d.company))
            if all(x.id != d.id for x in company.deals):
                company.deals.append(d)
        keys_by_deal = {}
        for k, c in self.companies.items():
            for d in c.deals:
                keys_by_deal.setdefault(d.id, set()).add(k)
        for c in self.companies.values():
            for d in c.deals:
                d.shared = len(keys_by_deal[d.id]) > 1

    def find(self, brand):
        b = company_key(brand)
        if len(b) < 3:
            return None
        if b in self.companies:
            return self.companies[b]
        hits = [c for k, c in self.companies.items() if len(min(k, b, key=len)) >= 6 and (k.startswith(b) or b.startswith(k))]
        return hits[0] if len(hits) == 1 else None
