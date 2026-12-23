"""Fake HTTP for the tests: no network, no real waiting."""
import json as _json
import re

import requests


class FakeResp:
    def __init__(self, data=None, status=200, headers=None, text=None):
        self._data, self.status_code, self.headers = data, status, dict(headers or {})
        self.text = text if text is not None else (_json.dumps(data)[:200] if data is not None else "")

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


class FakeSession:
    """Routes requests to handlers: routes = [(regex on 'METHOD url', fn(method, url, kw) -> FakeResp)]."""
    headers: dict = {}

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def request(self, method, url, timeout=None, **kw):
        self.calls.append((method, url, kw))
        for pattern, fn in self.routes:
            if re.search(pattern, f"{method} {url}"):
                out = fn(method, url, kw)
                if isinstance(out, Exception):
                    raise out
                return out
        return FakeResp({}, 404)


def seq(*responses):
    """A handler that returns the given responses one after another (the last one repeats)."""
    items = list(responses)

    def handler(method, url, kw):
        return items.pop(0) if len(items) > 1 else items[0]
    return handler


DESC = ("We build data platforms for analytics. You will design and operate ETL data pipelines on Snowflake with "
        "Airflow and dbt, model data in our data warehouse, and improve data quality across teams. We are a collaborative "
        "group that values clear writing, careful testing, code review, and sharing what we learn with the wider company. ")


def desc(required="3+ years of experience building data pipelines", extra=""):
    return f"{DESC}\nRequirements\n• {required}\n{extra}"


class FakeWorkday:
    """A pretend Workday tenant: a newest-first (or shuffled) list, details, and optional failures."""

    def __init__(self, postings, *, facets=True, details=None, fail_list_at=None, fail_list_until=None, fail_detail=None, page=20, challenge=False):
        self.postings, self.page = postings, page
        self.facets = facets
        self.details = details or {}
        self.fail_list_at = fail_list_at          # call number (1-based) from which list calls answer 429
        self.challenge = challenge                # failures look like Cloudflare's HTML 'Security Check' page
        self.fail_list_until = fail_list_until    # list calls 1..N answer 429, later ones work (a site that cools down)
        self.fail_detail = fail_detail or (lambda path: None)
        self.list_calls = 0
        self.detail_calls = []
        self.offsets = []

    def routes(self):
        return [(r"POST .*/wday/cxs/.*/jobs$", self._list), (r"GET .*/wday/cxs/.*/job/", self._detail)]

    def _list(self, method, url, kw):
        self.list_calls += 1
        if (self.fail_list_at and self.list_calls >= self.fail_list_at) or \
                (self.fail_list_until and self.list_calls <= self.fail_list_until):
            if self.challenge:
                return FakeResp({}, 429, {"Server": "cloudflare", "Content-Type": "text/html"},
                                text="<html><title>Security Check</title>Enable JavaScript and cookies to continue</html>")
            return FakeResp({}, 429, {"Retry-After": "1"}, text="Too many requests")
        body = kw["json"]
        if body["limit"] == 1:
            f = [{"facetParameter": "locationMainGroup", "values": [{"facetParameter": "locationCountry", "values": [
                {"descriptor": "United States of America", "id": "US-ID"}]}]}] if self.facets else []
            return FakeResp({"total": len(self.postings), "facets": f, "jobPostings": []})
        self.offsets.append(body["offset"])
        chunk = self.postings[body["offset"]: body["offset"] + self.page]
        return FakeResp({"total": len(self.postings), "jobPostings": chunk})

    def _detail(self, method, url, kw):
        path = "/job/" + url.split("/job/", 1)[1]
        self.detail_calls.append(path)
        bad = self.fail_detail(path)
        if bad is not None:
            return bad
        info = self.details.get(path) or {"jobDescription": "<p>" + desc().replace("\n", "</p><p>") + "</p>"}
        base = {"location": "Austin, TX", "country": {"descriptor": "United States of America"},
                "timeType": "Full time", "startDate": "2026-12-20", "externalUrl": "https://wd.example" + path,
                "jobReqId": path.rsplit("_", 1)[-1]}
        return FakeResp({"jobPostingInfo": {**base, **info}})


def wd_posting(i, title="Data Engineer", posted="Posted Today", loc="Austin, TX"):
    return {"title": title, "externalPath": f"/job/Austin/{title.replace(' ', '-')}_R{1000 + i}",
            "locationsText": loc, "postedOn": posted, "bulletFields": [f"R{1000 + i}"]}
