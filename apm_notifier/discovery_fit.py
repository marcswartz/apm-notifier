"""Precision-first review of extra web discoveries, independent of direct feeds."""
from __future__ import annotations

from dataclasses import replace
import re

from . import eligibility
from .filtering import INTERNSHIP, NEGATIVE_SENIORITY, RoleFilter
from .models import Job


def _pattern(expression: str) -> re.Pattern:
    return re.compile(r"\b(?:" + expression + r")\b", re.I)


_PRODUCT = _pattern(
    r"APM|product (?:manager|management|owner|analyst|strategy|operations?|growth|specialist|rotation)"
    r"|deployment strategist"
)
_MARKET = _pattern(
    r"APMM|marketing|marketer|growth|go[ -]?to[ -]?market|GTM|creative strateg(?:y|ist)|"
    r"founder'?s? associate|brand strateg(?:y|ist)"
)
_EXCLUDED = _pattern(
    r"sales (?:development|representative|rep|associate|intern)|business development|[BS]DRs?|"
    r"account executive|sales development|field marketing|brand ambassador|door.to.door|promoter|event staff|"
    r"administrative|assistant|engineer(?:ing)?|design(?:er)?|recruiter|product support|"
    r"enterprise sales|II|III|IV|contractor|freelance|part[ -]time|apprentice(?:ship)?"
)
_SALES = _pattern(
    r"cold[ -]?(?:call(?:s|ing)?|email(?:s|ing)?|outreach)|door.to.door|outbound prospecting|"
    r"(?:sales|monthly|weekly|daily) quotas?|quota.carrying|commission[ -](?:only|based)|"
    r"book(?:ing)? (?:sales )?(?:meetings|demos)|canvass(?:ing)?|distribut(?:e|ing) flyers|"
    r"hand(?:ing)? out (?:flyers|samples)|street team"
)
_GRAD = _pattern(
    r"APM|APMM|associate product (?:manager|management|marketing manager)|"
    r"(?:new |recent |college |university )?grad(?:s|uates?)?|rotational|early[ -]career|"
    r"entry[ -]level|campus hire|university hire|product (?:manager|owner) I"
)
# Look for concrete work in the posting. A company blurb mentioning growth or AI
# alone says nothing about what the applicant would actually do.
_TECH = _pattern(
    r"AI|artificial intelligence|machine learning|LLMs?|generative AI|software|SaaS|fintech|"
    r"mobile apps?|web apps?|digital products?|digital platform|cloud (?:platform|computing)|"
    r"developer tools|API[s]?|payments platform|online marketplace|consumer tech|"
    r"e[ -]?commerce|cybersecurity|data platform|creator tools|product[ -]led|"
    r"product (?:designers?|engineers?)|engineering (?:teams?|and design)|startup"
)
_PRODUCT_WORK = _pattern(
    r"roadmaps?|product (?:requirements?|decisions?|metrics|strategy|development|vision|discovery|"
    r"analytics|launch(?:es)?|priorities)|customer feedback|user (?:research|interviews?|stories|"
    r"experience|insights|needs)|customer interviews?|backlog|prioriti[sz](?:e|ing) features|"
    r"(?:build|ship|launch|test)(?:ing)? (?:new )?(?:features?|products?)|experiments?|"
    r"prototyp(?:e|es|ing)|user workflows?|deploy(?:ing)? (?:our |the )?software"
)
_MARKET_WORK = _pattern(
    r"positioning|messaging|market (?:research|analysis|sizing|entry|segmentation)|"
    r"go[ -]to[ -]market (?:strategy|plans?|launch)|GTM (?:strategy|planning|analytics|operations)|"
    r"(?:product|campaign|feature) launches|customer (?:insights|research|segments?)|"
    r"competitive (?:intelligence|analysis|research)|audience (?:insights|research|segmentation)|"
    r"brand strategy|creative strategy|campaign (?:analytics|performance|strategy)|"
    r"growth (?:experiments?|strategy|marketing)|a/b test(?:ing|s)?|experimentation|"
    r"(?:user|customer) (?:acquisition|activation|retention|growth|engagement)|"
    r"conversion (?:rate|funnel|optimization)|lifecycle marketing|demand generation|"
    r"funnel analysis|pricing strategy|monetization"
)
_DUTIES = re.compile(
    r"(?im)^(?:your (?:impact|role|responsibilities)|responsibilities|what you(?:'ll| will) "
    r"(?:do|work on|own|build)|the role|about the role|what you'll be doing|key responsibilities)\b"
)
_END = re.compile(
    r"(?im)^(?:(?:minimum |basic |preferred |required )?qualifications?|requirements?|"
    r"what (?:we're looking for|you(?:'ll| will) need)|about you|who you are|benefits)\b"
)


def possible(title: str) -> bool:
    return bool((_PRODUCT.search(title) or _MARKET.search(title))
                and not (NEGATIVE_SENIORITY.search(title) or _EXCLUDED.search(title)))


def review(job: Job, roles: RoleFilter) -> Job | None:
    title = job.title.replace("’", "'")
    if (not possible(title) or not roles.matches_location(job.location)
            or not roles.allows_bachelors("", title)
            or re.search(r"\b(?:lead generation|product sales|retail sales|sales associate|promotional marketing)\b", title, re.I)):
        return None
    strategist = "deployment strategist" in title.casefold()
    if strategist and job.company.casefold() not in {"palantir", "palantir technologies"}:
        return None
    if not roles.matches(title, include_adjacent_marketing=True, scan_unlabeled=True,
                         include_deployment_strategist=strategist) and not re.search(
        r"\b(?:creative strateg(?:ist|y)|founder'?s? associate|brand strategy)\b", title, re.I
    ):
        return None
    text = eligibility.plain(job.requirements)
    if len(text) < 250 or not eligibility.eligible(roles, title, text):
        return None
    for line in re.split(r"[.\n;]", text):
        if re.search(r"\b(?:minimum of |at least |must have |require[sd]? )?(?:[1-9]\d*|one|two|three)"
                     r"\+? (?:years?|yrs?) (?:of )?(?:prior |relevant |full[ -]time |professional )*experience\b",
                     line, re.I) and not re.search(
            r"\b(?:preferred|optional|a plus|internships? (?:will )?count|0\s*[-–]|zero to|up to|less than)", line, re.I
        ):
            return None
    intern = INTERNSHIP.search(title)
    if intern:
        # Graduation in summer alone is not evidence of a summer work term.
        term = re.sub(r"\b(?:graduat(?:e|ing|ion(?: date)?)|class of)\s*(?:in |of |by )?summer 20\d\d",
                      "", title + "\n" + text, flags=re.I)
        if not re.search(rf"\bsummer[ ,/-]*{roles.target_year}\b|\b{roles.target_year} summer\b|"
                         rf"\b(?:may|june)\b.{{0,24}}\b(?:august|september) {roles.target_year}\b", term, re.I):
            return None
    elif not (_GRAD.search(title) or eligibility._EARLY.search(text)):
        return None
    work = _DUTIES.split(text, maxsplit=1)[-1]
    work = _END.split(work, maxsplit=1)[0]
    if _SALES.search(text) or not (_TECH.search(text) or strategist):
        return None
    if _PRODUCT.search(title) and not _MARKET.search(title):
        if not _PRODUCT_WORK.search(work):
            return None
    elif len({m[0].casefold() for m in _MARKET_WORK.finditer(work)}) < 2:
        if not (_PRODUCT.search(title) and _PRODUCT_WORK.search(work)):
            return None
    if intern and eligibility.requires_later_enrolment(text, roles.target_year):
        return replace(job, enrollment_note="Check return-to-school or graduation date requirement.")
    return job
