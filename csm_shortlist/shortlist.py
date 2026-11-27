"""Weekly CSM upsell shortlist.

Candidates come from HubSpot Service BIK / Service Manifest deals (owner = CSM) plus the CSM sheet.
MRR comes from the HubSpot deal amount; the sheet fills in when HubSpot has no amount. Accounts the
owning CSM already contacted this month in HubSpot, or that already sit in a CSM motion stage
(Outreach Sent, Solution pitched, ...), are dropped; churned or churn-notice accounts go to retention. Feature gaps come from the Manifest and BIK GSM
dashboards, so BIK-only, Manifest-only and BIK+Manifest accounts are all scored.
"""
import csv
import json
import math
import re
import sys
from pathlib import Path

from context import ContextBook
from hubspot import HubSpotDeals
from recommender import MONTH, FeatureCatalog, PeerStats, Recommender

CSMS = ("Luv Jain", "Nishant Kurivella", "Rahul Singh", "Prial Gupta")
BUCKET_WEIGHT = {"Enterprise + Key accounts": 1.0, "MM": 0.7, "SMB": 0.4}
RISK_PENALTY = 4
BUCKET_LABEL = {"Enterprise + Key accounts": "Enterprise/key account", "MM": "Mid-market account", "SMB": "SMB account"}

SIGNALS = {
    "ABANDONED_CART_FLOW": "Abandoned Checkout Recovery Nudge",
    "PRODUCT_ADD_TO_CART": "Add to Cart Popup Nudge",
    "PRODUCT_REMOVE_FROM_CART": "Removed from Cart Nudge",
    "CHECKOUT_COMPLETE_FLOW": "Post-Checkout Nudge",
    "AI_HOME_SPECIALIST": "Home Page Welcome Nudge",
    "AI_PRODUCT_SPECIALIST": "Product Page Welcome Nudge",
    "DISENGAGED_ON_THE_COLLECTION_PAGE": "Collection Page Welcome Nudge",
    "SEARCH_PAGE_RECOMMENDATIONS": "Search Results Nudge",
    "PRODUCT_HISTORY_RECOMMENDATION": "Browsing-History Recommendations",
    "AI_FLOATING_BAR": "AI Floating Bar",
    "ASK_AI_BAR": "Ask AI Bar",
    "AI_KNOWLEDGE_BUTTON": "Ask Me Anything Button",
    "AI_PRODUCT_ASSISTANT": "AI Product Assistant",
    "AI_SHOPPING_PAGE": "AI Shopping Page",
    "AGENTS": "AI Agents",
    "LEADS": "Lead Generation",
    "INTEGRATIONS": "Integrations",
}
# BIK dashboard signal -> (label, columns where any value > 0 means the feature is in use)
BIK_SIGNALS = {
    "WA_CAMPAIGNS": ("WhatsApp Campaigns", ["Campaign Metrics-numberOfWhatsappMarketingTemplatesSent", "Campaign Metrics-numberOfCampaigns"]),
    "WA_JOURNEYS": ("WhatsApp Journeys", ["Journey Metrics-activeWhatsappJourneys", "Journey Metrics-numberOfWhatsappTemplatesSent"]),
    "EMAIL": ("Email Campaigns/Journeys", ["Campaign Metrics-numberOfEmailsSent", "Journey Metrics-activeEmailJourneys"]),
    "INSTAGRAM": ("Instagram Automation", ["Journey Metrics-activeInstagramJourneys", "Ai metrics-aiDirectRevenueInstagram"]),
    "RCS": ("RCS Messaging", ["Overall Health-totalRCSMessages", "Campaign Metrics-numberOfRCSMessages"]),
    "SMS": ("SMS", ["Overall Health-totalSMSMessages"]),
    "WEBPUSH": ("Web Push", ["Campaign Metrics-numberOfWebpushMessages"]),
    "BIK_AI_AGENT": ("BIK AI Agent", ["Ai metrics-activeAIAgents"]),
    "WIDGETS": ("Lead/Offer Widgets", ["Widget Revenue-activeWidgets"]),
    "CRM": ("CRM / Helpdesk Inbox", ["crm metrics-activeAgents", "crm metrics-ticketsClosed", "crm metrics-crmMessageCount"]),
    "WA_CALLING": ("WhatsApp Calling", ["crm metrics-waTotalCalls"]),
}
TOTAL_SIGNALS = len(SIGNALS) + len(BIK_SIGNALS)


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def domain_key(url):
    host = re.sub(r"^https?://(www\.)?", "", (url or "").lower()).split("/")[0]
    return norm(host.rsplit(".", 1)[0] if "." in host else host)


class OutreachLog:
    """Companies already touched this month (calls, meetings, notes, outbound email, active upsell deals)."""

    def __init__(self, path):
        self.rows = [r for r in csv.DictReader(open(path))]

    def hit(self, brand, csm):
        """Only the owning CSM's own activity (or an open upsell deal on the account) counts."""
        b = norm(brand)
        owner = csm.split()[0]
        for r in self.rows:
            if r["by"] not in (owner, "CSM"):
                continue
            k = r["key"]
            if b.startswith(k) or (len(k) >= 6 and k in b):
                return r
        return None


class Store:
    def __init__(self, raw):
        self.raw = raw
        self.name = (raw["Basic Metrics-storeName"] or "").strip()
        self.url_key = domain_key(raw["Basic Metrics-storeUrl"])

    def matches(self, b):
        n = norm(self.name)
        if n and (n.startswith(b) or b.startswith(n) or (len(b) >= 6 and b in n)):
            return True
        return len(b) >= 6 and self.url_key.startswith(b)


class ManifestStore(Store):
    def __init__(self, raw):
        super().__init__(raw)
        self.orders = raw["Revenue-totalOrders"] or 0
        self.gmv = raw["Revenue-totalOrderVolume"] or 0

    def used_signals(self):
        used = set()
        for key in SIGNALS:
            if key in ("AGENTS", "LEADS", "INTEGRATIONS"):
                continue
            if (self.raw.get(f"Interaction Rate-{key}-total-sessions") or 0) > 0:
                used.add(key)
        if (self.raw["Support Metrics-agentsCreated"] or 0) > 0:
            used.add("AGENTS")
        if (self.raw["Leads-leadsCollected"] or 0) > 0:
            used.add("LEADS")
        if str(self.raw["Leads-integrations"] or "").strip() not in ("", "None", "0"):
            used.add("INTEGRATIONS")
        return used


class BikStore(Store):
    def __init__(self, raw):
        super().__init__(raw)
        self.messages = raw.get("Overall Health-totalMessagesSent") or 0

    def used_signals(self):
        return {k for k, (_, cols) in BIK_SIGNALS.items()
                if any((self.raw.get(c) or 0) > 0 for c in cols)}


class DashboardIndex:
    def __init__(self, files, store_cls):
        seen, self.stores = set(), []
        for f in files:
            t = json.load(open(f))["table"]
            for r in t["rows"]:
                raw = dict(zip(t["columns"], r))
                if raw["storeId"] in seen:
                    continue
                seen.add(raw["storeId"])
                self.stores.append(store_cls(raw))

    def match(self, brand):
        b = norm(brand)
        if len(b) < 4:
            return []
        return [s for s in self.stores if self._eligible(s) and s.matches(b)]

    def _eligible(self, s):
        return True


class ManifestIndex(DashboardIndex):
    def __init__(self, files):
        super().__init__(files, ManifestStore)

    def _eligible(self, s):
        return s.orders > 0


class BikIndex(DashboardIndex):
    def __init__(self, files):
        super().__init__(files, BikStore)

    def _eligible(self, s):
        return not re.fullmatch(r"(my store|mein shop|my store \d+)", s.name.lower())


class Account:
    def __init__(self, row, m_stores, b_stores, recommender, context=None, deals=None):
        self.recommender = recommender
        self.context = context
        self.deals = deals
        self.brand = row["Brand name"].strip()
        sheet_jul = float(row.get("Subscription July") or 0)
        sheet_aug = float(row.get("Subscription August") or 0)
        hs_mrr = deals.mrr if deals else 0.0
        hs_owner = deals.owner if deals else ""
        self.csm = hs_owner if hs_owner in CSMS else row["CSM"].strip()
        if hs_mrr > 0:
            self.mrr, self.mrr_source, self.prev_mrr, self.prev_label = hs_mrr, "HubSpot", sheet_aug, "August sheet"
        else:
            self.mrr, self.mrr_source, self.prev_mrr, self.prev_label = sheet_aug, "CSM sheet", sheet_jul, "July"
            if deals and deals.skipped_amounts:
                self.mrr_source = "CSM sheet; HubSpot amount skipped as INR-sized or a group deal"
        self.sub_jul = self.prev_mrr
        self.bucket = (row.get("Revenue Bucket (Based on MRR)") or "").strip() or self._bucket_for(self.mrr)
        self.m_stores = m_stores
        self.b_stores = b_stores

    @staticmethod
    def _bucket_for(mrr):
        return "Enterprise + Key accounts" if mrr >= 500 else "MM" if mrr >= 200 else "SMB"

    @property
    def matched(self):
        return bool(self.m_stores or self.b_stores)

    @property
    def mix(self):
        if self.m_stores and self.b_stores:
            return "BIK + Manifest"
        if self.m_stores:
            return "Manifest only"
        if self.b_stores:
            return "BIK only"
        return "Not in either dashboard"

    def used_m(self):
        out = set()
        for s in self.m_stores:
            out |= s.used_signals()
        return out

    def used_b(self):
        out = set()
        for s in self.b_stores:
            out |= s.used_signals()
        return out

    def missing_m(self):
        return [k for k in SIGNALS if k not in self.used_m()]

    def missing_b(self):
        return [k for k in BIK_SIGNALS if k not in self.used_b()]

    @property
    def orders(self):
        return sum(s.orders for s in self.m_stores)

    @property
    def gmv(self):
        return sum(s.gmv for s in self.m_stores)

    @property
    def messages(self):
        return sum(s.messages for s in self.b_stores)

    def used_count(self):
        return len(self.used_m()) + len(self.used_b())

    def missing_count(self):
        return len(self.missing_m()) + len(self.missing_b())

    def missing_names(self):
        if not self.matched:
            return []
        out = []
        if self.m_stores:
            out += [f"Manifest: {SIGNALS[k]}" for k in self.missing_m()]
        else:
            out.append("Manifest product not adopted (all 17 modules)")
        if self.b_stores:
            out += [f"BIK: {BIK_SIGNALS[k][0]}" for k in self.missing_b()]
        else:
            out.append("BIK product not adopted (all 11 modules)")
        return out

    def momentum(self):
        return 1.0 if self.mrr > self.sub_jul * 1.1 > 0 else 0.0

    def engagement(self):
        return min(1.0, self.used_count() / 12) if self.matched else 0.0

    def brand_size(self):
        if self.m_stores:
            return min(1.0, math.log10(max(self.orders, 1)) / 5)
        if self.b_stores:
            return min(1.0, math.log10(self.messages + 1) / 6)
        return 0.4

    def score(self):
        size = min(1.0, math.log10(self.mrr + 1) / math.log10(2000))
        gap = self.missing_count() / TOTAL_SIGNALS if self.matched else 0.5
        base = 100 * (0.30 * size + 0.25 * self.recommender.strength(self) + 0.10 * self.engagement()
                      + 0.15 * self.brand_size() + 0.10 * BUCKET_WEIGHT.get(self.bucket, 0.4)
                      + 0.05 * gap + 0.05 * self.momentum())
        return round(base - (RISK_PENALTY if self.context and self.context.watch_flags else 0), 1)

    def picks(self):
        return self.recommender.pick(self)

    def also_consider(self):
        shown = {r.spec.key for r in self.picks()}
        return [r.spec.name for r in self.recommender.rank(self) if r.spec.key not in shown][:4]

    def play(self):
        if not self.matched:
            return "No usage on record in either dashboard: confirm what is live, then introduce the core features"
        total = (len(SIGNALS) if self.m_stores else 0) + (len(BIK_SIGNALS) if self.b_stores else 0)
        return f"{self.mix}: {self.used_count()} of {total} features live. Lead with {self.picks()[0].spec.name}." \
            if self.picks() else f"{self.mix}: every measurable feature is live. Discuss plan upgrade and new channels."

    def reasoning(self, news=""):
        parts = [f"{BUCKET_LABEL.get(self.bucket, self.bucket)} paying ${self.mrr:,.0f}/mo ({self.mrr_source})"]
        if self.mrr > self.sub_jul * 1.1 > 0:
            parts.append(f"spend grew from ${self.sub_jul:,.0f} ({self.prev_label}) to ${self.mrr:,.0f}, so there is appetite to buy more")
        if self.m_stores:
            parts.append(f"{self.orders:,} orders and ${self.gmv:,.0f} in sales through Manifest in {MONTH['label']}")
        if self.b_stores:
            parts.append(f"{self.messages:,.0f} BIK messages sent in {MONTH['label']}")
        if not self.matched:
            parts.append(f"not found in the Manifest or BIK dashboards for {MONTH['label']}, so feature gaps are unknown")
        if news:
            parts.append(news.split(" (")[0].rstrip("."))
        return "; ".join(parts) + "."


class Shortlister:
    def __init__(self, sheet, outreach, manifest, bik, contexts=None, deals=None):
        self.rows = list(csv.DictReader(open(sheet)))
        self.deals = deals or HubSpotDeals()
        self.outreach = outreach
        self.manifest = manifest
        self.bik = bik
        self.contexts = contexts or ContextBook()
        self.recommender = Recommender(FeatureCatalog(), PeerStats(FeatureCatalog(), manifest.stores, bik.stores),
                                       self.contexts)

    def accounts(self):
        best = {}
        for r in self.rows:
            if r["CSM"].strip() not in CSMS:
                continue
            k = norm(r["Brand name"])
            if k not in best or float(r["Subscription August"] or 0) > float(best[k]["Subscription August"] or 0):
                best[k] = r
        seen = {id(self.deals.find(r["Brand name"])) for r in best.values()}
        for c in self.deals.companies.values():
            if id(c) not in seen and c.owner in CSMS and not c.all_churned and c.mrr > 0:
                best[norm(c.name)] = {"Brand name": c.name, "CSM": c.owner}
        out = []
        for r in best.values():
            a = Account(r, self.manifest.match(r["Brand name"]), self.bik.match(r["Brand name"]), self.recommender,
                        self.contexts.get(r["Brand name"].strip()), self.deals.find(r["Brand name"]))
            if a.mrr > 0 and a.csm in CSMS:
                out.append(a)
        return out

    def run(self, per_csm=10):
        eligible, skipped, self.flagged = [], [], []
        for a in self.accounts():
            if (a.context and a.context.churning) or (a.deals and a.deals.all_churned):
                self.flagged.append(a)
                continue
            hit = self.outreach.hit(a.brand, a.csm)
            if not hit and a.deals and a.deals.motion:
                hit = {"by": "HubSpot deal", "channel": a.deals.motion}
            (skipped if hit else eligible).append((a, hit))
        top = {}
        for csm in CSMS:
            mine = sorted((a for a, _ in eligible if a.csm == csm), key=lambda a: -a.score())
            top[csm] = mine[:per_csm]
        return top, skipped, len(eligible)


class ReportWriter:
    def __init__(self, week, outdir):
        self.week = week
        self.outdir = Path(outdir)

    def write(self, top, skipped, news, flagged=()):
        self.outdir.mkdir(parents=True, exist_ok=True)
        self._write_csv(top, news)
        self._write_excluded(skipped, flagged)
        self._write_markdown(top, news)

    def _write_csv(self, top, news):
        header = ["csm", "rank", "account", "bucket", "score", "mrr", "mrr_source", "product_mix",
                  "manifest_modules_used_of_17", "bik_modules_used_of_11", "manifest_orders_month", "play", "reasoning"]
        for n in range(1, 4):
            header += [f"rec{n}_feature", f"rec{n}_pitch", f"rec{n}_evidence", f"rec{n}_peers", f"rec{n}_heard", f"rec{n}_ask"]
        header += ["also_consider", "heard_pains", "open_items", "risk_flags", "last_call", "news"]
        with open(self.outdir / "shortlist.csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(header)
            for csm, accts in top.items():
                for i, a in enumerate(accts, 1):
                    row = [csm, i, a.brand, a.bucket, a.score(), round(a.mrr, 2), a.mrr_source, a.mix,
                           len(a.used_m()) if a.m_stores else "n/a", len(a.used_b()) if a.b_stores else "n/a",
                           a.orders or "", a.play(), a.reasoning(news.get(a.brand, ""))]
                    picks = a.picks()
                    for n in range(3):
                        rec = picks[n] if n < len(picks) else None
                        row += ([rec.spec.name, rec.spec.benefit, rec.evidence, rec.peer_note,
                                 rec.said.text if rec.said else "", rec.spec.ask] if rec else [""] * 6)
                    ctx = a.context
                    row += ["; ".join(a.also_consider()),
                            "; ".join(p.text for p in ctx.pains) if ctx else "",
                            "; ".join(o.text for o in ctx.open_items) if ctx else "",
                            "; ".join(ctx.watch_flags) if ctx else "",
                            ctx.last_meeting if ctx and ctx.meetings else "",
                            news.get(a.brand, "")]
                    w.writerow(row)

    def _write_excluded(self, skipped, flagged):
        with open(self.outdir / "excluded_outreach_mtd.csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["csm", "account", "mrr", "touched_by", "channel"])
            for a, h in sorted(skipped, key=lambda x: (x[0].csm, -x[0].mrr)):
                w.writerow([a.csm, a.brand, a.mrr, h["by"], h["channel"]])
        with open(self.outdir / "retention_first.csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["csm", "account", "mrr", "risk_flags", "last_meeting", "hubspot_stage"])
            for a in sorted(flagged, key=lambda x: (x.csm, -x.mrr)):
                ctx = a.context
                w.writerow([a.csm, a.brand, a.mrr, "; ".join(ctx.risk_flags) if ctx else "",
                            ctx.last_meeting if ctx else "", a.deals.motion if a.deals else ""])

    def _write_markdown(self, top, news):
        lines = [f"# CSM upsell shortlist, {self.week}", ""]
        for csm, accts in top.items():
            lines += [f"## {csm}", ""]
            for i, a in enumerate(accts, 1):
                lines += self._account_block(i, a, news.get(a.brand, ""))
        (self.outdir / "shortlist.md").write_text("\n".join(lines))

    @staticmethod
    def _heard_lines(a):
        ctx = a.context
        if not ctx or not ctx.meetings:
            return ["- **Call history:** no customer calls found in Fireflies, so recommendations rest on usage data only."]
        lines = [f"- **Call history:** {len(ctx.meetings)} call(s), latest {ctx.last_meeting}"
                 + (f". {ctx.business}" if ctx.business else "")]
        if ctx.pains:
            lines.append("- **Pain points they raised:** " + "; ".join(p.text for p in ctx.pains[:3]))
        if ctx.open_items:
            lines.append("- **Close first (open items):** " + "; ".join(o.text for o in ctx.open_items[:3]))
        if ctx.watch_flags:
            lines.append("- **Handle with care:** " + "; ".join(ctx.watch_flags))
        return lines

    def _account_block(self, rank, a, news):
        lines = [f"### {rank}. {a.brand} ({a.mix}, priority {a.score()})",
                 f"- **Why now:** {a.reasoning(news)}",
                 f"- **Where they stand:** {a.play()}"]
        lines += self._heard_lines(a)
        picks = a.picks()
        if not picks:
            lines.append("- **Lead with:** nothing measurable is missing; discuss plan upgrade and new channels.")
        for n, rec in enumerate(picks, 1):
            lines.append(f"- **Lead with #{n}, {rec.spec.name}:** {rec.spec.benefit}")
            if rec.said:
                lines.append(f"  - They told us ({rec.said.last_meeting or 'earlier call'}): {rec.said.text}")
            lines.append(f"  - Evidence: {rec.evidence}." + (f" {rec.peer_note.capitalize()}." if rec.peer_note else ""))
            lines.append(f"  - Open with: \"{rec.spec.ask}\"")
        if a.also_consider():
            lines.append(f"- **Also on the table:** {', '.join(a.also_consider())}")
        if news:
            lines.append(f"- **News:** {news}")
        lines.append("")
        return lines


class CsmResolver:
    """Maps a typed name ('luv', 'Rahul S') to the sheet's CSM label."""

    @staticmethod
    def resolve(typed):
        if not typed or typed.strip().lower() == "all":
            return list(CSMS)
        t = norm(typed)
        hits = [c for c in CSMS if t in norm(c)]
        if len(hits) != 1:
            raise SystemExit(f"CSM '{typed}' is not one of: {', '.join(CSMS)}")
        return hits


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Weekly CSM upsell shortlist")
    ap.add_argument("--csm", default="all", help="CSM name (Luv, Nishant, Rahul, Prial) or 'all'")
    ap.add_argument("--manifest", required=True, help="comma-separated Manifest GSM json files")
    ap.add_argument("--bik", required=True, help="comma-separated BIK GSM json files")
    ap.add_argument("--sheet", default=str(Path(__file__).resolve().parent / "assets" / "csm_accounts.csv"))
    ap.add_argument("--outreach", default="data/outreach_mtd.csv")
    ap.add_argument("--news", default="data/news.json")
    ap.add_argument("--context", default="data/context_*.json", help="comma-separated call-context files or glob")
    ap.add_argument("--risk-overrides", default="data/risk_overrides.json")
    ap.add_argument("--hubspot-deals", default=None, help="TSV of Service BIK/Manifest deals from HubSpot")
    ap.add_argument("--month-label", default="Sep", help="short name of the dashboard month, e.g. Oct")
    ap.add_argument("--week", default="2026-W43")
    ap.add_argument("--out", default=None)
    ap.add_argument("--per-csm", type=int, default=10)
    args = ap.parse_args()

    MONTH["label"] = args.month_label
    chosen = CsmResolver.resolve(args.csm)
    context_files = [str(f) for pat in args.context.split(",") for f in sorted(Path().glob(pat))]
    sl = Shortlister(args.sheet, OutreachLog(args.outreach), ManifestIndex(args.manifest.split(",")),
                     BikIndex(args.bik.split(",")), ContextBook(context_files, args.risk_overrides),
                     HubSpotDeals(args.hubspot_deals))
    news = json.load(open(args.news)) if Path(args.news).exists() else {}
    top, skipped, n = sl.run(args.per_csm)
    top = {c: v for c, v in top.items() if c in chosen}
    skipped = [(a, h) for a, h in skipped if a.csm in chosen]
    out = args.out or f"reports/{args.week}" + ("" if len(chosen) > 1 else "/" + chosen[0].split()[0].lower())
    ReportWriter(args.week, out).write(top, skipped, news, [a for a in sl.flagged if a.csm in chosen])
    print(out, {c: len(v) for c, v in top.items()}, "excluded", len(skipped))
