"""Deterministic personalized ranking; separate eligibility constraints from ranking."""
from __future__ import annotations
import re

ROLE_PATTERNS = [
    ("AI Data Engineering", r"\b(?:ai|ml|machine learning)\s+data\b|\bdata\s+engineer\b.*\b(?:ai|ml)\b"),
    ("Data Engineering", r"\bdata\s+(?:engineer|engineering|developer|architect|pipeline|integration|warehouse|lakehouse)\w*\b|\b(?:etl|elt|big data)\b|\bdatabase\s+(?:engineer|developer)\b"),
    ("Data Platform Engineering", r"\bdata\s+(?:platform|infrastructure|systems|reliability)\b|\bdata\s*ops\b|\bsoftware\s+engineer\b.*\bdata\b"),
    ("Cloud Platform Engineering", r"\b(?:cloud|platform|infrastructure|devops|site reliability)\s+(?:engineer|engineering|architect)\b|\bsre\b"),
    ("Machine Learning Engineering", r"\b(?:machine learning|ml|ai|mlops|llm)\s+(?:engineer|engineering|platform)\b|\bmlops\b"),
    ("Data Governance Engineering", r"\b(?:data\s+)?(?:governance|steward\w*|metadata|meta data|data quality|data catalog|data lineage)\b"),
    ("Analytics Engineering", r"\banalytics\s+engineer\w*\b|\bdata\s+model(?:er|ler|ing)\b"),
    ("Data Analyst / BI", r"\bdata\s+analyst\b|\b(?:bi|business intelligence)\s+(?:analyst|developer|engineer)\b"),
    ("Data Science", r"\bdata\s+scientist\b"),
]

ROLE_VALUE = {"AI Data Engineering": 1, "Data Engineering": 1, "Data Platform Engineering": 1,
              "Cloud Platform Engineering": 1, "Machine Learning Engineering": .9,
              "Data Governance Engineering": .9, "Analytics Engineering": .75, "Data Analyst / BI": .45,
              "Data Science": .45, "Related engineering": .6}


def classify_role(title: str, rules) -> str:
    if any(rx.search(title) for rx in rules.excluded_role_patterns):
        return "Excluded"
    for family, pattern in ROLE_PATTERNS:
        if re.search(pattern, title, re.I):
            return family
    return "Related engineering"


def location_fit(locations, country_hint, profile):
    text = "; ".join(locations)
    if any(re.search(r"\b" + re.escape(x) + r"\b", text, re.I) for x in profile.get("preferred_locations", [])):
        return "Arizona preference", 1.0
    if re.search(r"remote", text, re.I) and (country_hint == "US" or re.search(r"\bUS\b|USA|United States", text, re.I)):
        return "Remote US", 1.0
    if not text or re.search(r"remote|north america|location requires review", text, re.I):
        return "Location review", .45
    from .locations import classify
    if any(classify(x) == "us" for x in locations) or country_hint == "US":
        return "Other US", .65
    return "Location review", .45


def rank(job, family, exp, sp, locations, company, rules):
    p = rules.profile or {}
    default_weights = {"role":30,"skills":30,"experience":15,"industry":10,"sponsorship":10,"location":5}
    weights = p.get("weights") or default_weights
    skills = [k for k in p.get("technical_skills", []) if re.search(r"(?<!\w)" + re.escape(k) + r"(?!\w)", job.title+"\n"+(job.description or ""), re.I)]
    # Coverage of a typical posting's concrete tools, not all tools on a resume.
    skill_value = min(len(skills) / 6, 1.0) if p.get("technical_skills") else .5
    location, loc_value = location_fit(locations, job.country_hint, p)
    industry_value = 1 if company and company.industry in p.get("preferred_industries", []) else .5
    experience_value = {"Strong fit":1, "Stretch opportunity":.65, "Conditional fit":.65, "Unknown":.5}.get(exp.fit, 0)
    sponsor_value = {"H-1B transfer mentioned":1, "Sponsorship available":.9, "Not mentioned":.45, "Eligibility review":.3, "Description unavailable":.1}.get(sp.label, 0)
    vals = {"role":ROLE_VALUE.get(family,.5), "skills":skill_value, "experience":experience_value,
            "industry":industry_value, "sponsorship":sponsor_value, "location":loc_value}
    return round(sum(weights[k]*v for k,v in vals.items())), ", ".join(skills), location
