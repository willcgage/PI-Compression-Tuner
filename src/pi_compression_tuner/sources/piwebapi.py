"""Read-only PI Web API client.

Only GET requests are made, plus POSTs that register stream-updates markers (which create
a server-side subscription but change no PI data or settings) and batch POSTs that carry
only GET requests. Nothing here edits points or writes values.
"""

from __future__ import annotations

import os
import time

import pandas as pd
import requests

from ..models import PointConfig, Series
from .base import MAX_SCAN, PointFilter, PointRef, join_series, text_matches, wait_unless_stopped

CONFIG_ATTRIBUTES = (
    "excdev", "excmin", "excmax", "compdev", "compmin", "compmax",
    "compressing", "step", "zero", "span", "pointtype", "descriptor", "engunits", "ptclassname", "pointsource",
)
UPDATES_CHUNK = 25       # markers per stream-updates request, so the URL stays a few KB long
MAX_FAILED_POLLS = 30    # polls in a row that may fail (network, timeouts) before a recording gives up
BATCH_CHUNK = 500        # point-source lookups per PI Web API batch request


class PIWebAPI:
    """Minimal PI Web API client. ``PointRef.web_id`` holds the point's WebId.

    ``auth`` is ``"kerberos"`` (Windows integrated / Negotiate), ``"basic"`` (reads
    ``PI_WEBAPI_USER`` and ``PI_WEBAPI_PASSWORD`` from the environment) or ``"anonymous"``.
    ``verify`` is passed to requests: True, False, or a CA bundle path. True checks against the
    operating system's trust store.
    """

    def __init__(self, base_url: str, auth: str = "kerberos", verify: bool | str = True, timeout: float = 60.0,
                 session: requests.Session | None = None):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.s = session or requests.Session()
        self.s.verify = verify
        if verify is True and session is None:
            _use_system_trust()
        self.s.headers.update({"Accept": "application/json", "X-Requested-With": "pi-compression-tuner"})
        if session is None:
            self.s.auth = _make_auth(auth)

    # -- low level -------------------------------------------------------
    def _get(self, endpoint: str, /, **params) -> dict:
        r = self.s.get(f"{self.base}/{endpoint.lstrip('/')}", params=params, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def check(self, server: str) -> None:
        """Raise if the Web API or the Data Archive can't be reached."""
        self.data_server_webid(server)

    # -- lookup ----------------------------------------------------------
    def data_server_webid(self, server: str) -> str:
        return self._get("dataservers", path=f"\\\\{server}")["WebId"]

    def find_points(self, server: str, name_filter: str = "*", max_count: int = 1000,
                    where: PointFilter = PointFilter()) -> list[PointRef]:
        """Points whose name matches ``name_filter`` and, if given, the point source, units and description in ``where``.

        The PI Web API filters on the name only, so the other filters are applied here, reading up to
        :data:`MAX_SCAN` names. Point source isn't in the point listing; it is read for each point that passes
        the other filters. ``last_search`` records how many names were read and whether the scan stopped early.
        """
        ds = self.data_server_webid(server)
        out: list[PointRef] = []
        start = scanned = 0
        page = 1000 if where else min(max_count, 1000)
        capped = False
        while len(out) < max_count:
            items = self._get(f"dataservers/{ds}/points", nameFilter=name_filter or "*", startIndex=start, maxCount=page,
                              selectedFields="Items.Name;Items.WebId;Items.Path;Items.Descriptor;Items.EngineeringUnits;"
                                             "Items.PointType;Items.PointClass").get("Items", [])
            scanned += len(items)
            kept = [ref for ref in (PointRef(i["Name"], i["WebId"], i.get("Path", ""), i.get("Descriptor") or "",
                                             i.get("EngineeringUnits") or "", str(i.get("PointType") or ""),
                                             i.get("PointClass") or "") for i in items) if where.keeps(ref)]
            if where.pointsource.strip():
                sources = self._point_sources(kept)
                kept = [ref for ref in kept if text_matches(where.pointsource, sources.get(ref.web_id, ""))]
            out.extend(kept[:max_count - len(out)])
            if len(items) < page:
                break
            if where and scanned >= MAX_SCAN:
                capped = True
                break
            start += page
        self.last_search = {"scanned": scanned, "capped": capped}
        return out[:max_count]

    def _point_sources(self, refs: list[PointRef]) -> dict[str, str]:
        """Point source by WebId, read through PI Web API batch requests (each holds only GETs)."""
        out = {}
        for i in range(0, len(refs), BATCH_CHUNK):
            part = refs[i:i + BATCH_CHUNK]
            batch = {str(k): {"Method": "GET", "Resource": f"{self.base}/points/{ref.web_id}/attributes/pointsource"}
                     for k, ref in enumerate(part)}
            r = self.s.post(f"{self.base}/batch", json=batch, timeout=self.timeout)
            r.raise_for_status()
            for k, res in r.json().items():
                content = res.get("Content")
                v = content.get("Value") if isinstance(content, dict) else None
                out[part[int(k)].web_id] = "" if v is None else str(v)
        return out

    def point(self, server: str, tag: str) -> PointRef:
        p = self._get("points", path=f"\\\\{server}\\{tag}", selectedFields="Name;WebId;Path")
        return PointRef(p["Name"], p["WebId"], p.get("Path", ""))

    # -- attributes ------------------------------------------------------
    def attributes(self, ref: PointRef) -> dict:
        items = self._get(f"points/{ref.web_id}/attributes").get("Items", [])
        return {i["Name"].lower(): i.get("Value") for i in items}

    # -- data ------------------------------------------------------------
    def recorded(self, ref: PointRef, start: str, end: str, page_size: int = 150000) -> Series:
        """Archived events between ``start`` and ``end`` (PI time strings such as ``*-7d``)."""
        frames = []
        cursor = start
        while True:
            items = self._get(f"streams/{ref.web_id}/recorded", startTime=cursor, endTime=end, maxCount=page_size,
                              boundaryType="Inside", selectedFields="Items.Timestamp;Items.Value;Items.Good").get("Items", [])
            if frames and items:
                items = items[1:]  # the first item repeats the previous page's last event
            frames.extend(items)
            if len(items) < page_size - 1:
                break
            cursor = items[-1]["Timestamp"]
        return series_from_items(frames)

    def event_count(self, ref: PointRef, start: str, end: str) -> int:
        items = self._get(f"streams/{ref.web_id}/summary", startTime=start, endTime=end, summaryType="Count",
                          calculationBasis="EventWeighted").get("Items", [])
        for i in items:
            if i.get("Type") == "Count":
                return int(i["Value"]["Value"])
        return 0

    def record_snapshots(self, refs: list[PointRef], duration_s: float, poll_s: float = 5.0,
                         on_poll=None, on_batch=None, stop=None) -> dict[str, Series]:
        """Record every snapshot event for the points over ``duration_s`` seconds.

        Uses PI Web API stream updates: one marker per point, registered and polled in groups of
        :data:`UPDATES_CHUNK` every ``poll_s``. A failed poll is retried at the next one; only
        :data:`MAX_FAILED_POLLS` failures in a row stop the recording.
        The snapshot stream is after exception and before compression, which is the
        signal compression should be tuned against. Nothing about the points is changed.
        Each poll's events go to ``on_batch`` so a caller can save them as they arrive;
        ``stop`` is checked between polls.
        """
        markers: dict[str, str] = {}
        for i in range(0, len(refs), UPDATES_CHUNK):
            part = refs[i:i + UPDATES_CHUNK]
            r = self.s.post(f"{self.base}/streamsets/updates", params={"webId": [ref.web_id for ref in part]},
                            timeout=self.timeout)
            r.raise_for_status()
            for ref, item in zip(part, r.json().get("Items", [])):  # items come back in request order
                if not item.get("LatestMarker"):
                    raise RuntimeError(f"PI Web API would not record {ref.name}: {item.get('Status') or item}")
                markers[ref.name] = item["LatestMarker"]
        names = list(markers)
        parts: dict[str, list[Series]] = {ref.name: [] for ref in refs}
        counts = {ref.name: 0 for ref in refs}
        deadline = time.monotonic() + duration_s
        bad_polls = 0
        try:
            while True:
                got, error = {}, None
                for i in range(0, len(names), UPDATES_CHUNK):
                    chunk = names[i:i + UPDATES_CHUNK]
                    try:
                        body = self._get("streamsets/updates", marker=[markers[n] for n in chunk])
                    except (requests.RequestException, ValueError) as e:
                        error = e  # these markers stay put, so the next poll picks up what this one missed
                        continue
                    for name, item in zip(chunk, body.get("Items", [])):
                        items = [e for e in item.get("Events", []) if e.get("Action", "Add") in ("Add", "Update")]
                        markers[name] = item.get("LatestMarker") or markers[name]
                        if items:
                            got[name] = series_from_items(items)
                            parts[name].append(got[name])
                            counts[name] += len(got[name])
                if on_batch and got:
                    on_batch(got)
                if on_poll:
                    on_poll(dict(counts))
                bad_polls = bad_polls + 1 if error else 0
                if bad_polls >= MAX_FAILED_POLLS:
                    raise RuntimeError(f"PI Web API failed {bad_polls} polls in a row; last error: {error}")
                if time.monotonic() >= deadline or wait_unless_stopped(min(poll_s, deadline - time.monotonic()), stop):
                    break
        except KeyboardInterrupt:
            pass  # stop early and keep what was recorded
        return {name: join_series(p) for name, p in parts.items()}


def _use_system_trust() -> None:
    """Check certificates against the operating system's trust store (on Windows, the one the
    browser uses) instead of only certifi's public list, so a site's internal CA is accepted."""
    try:
        import truststore
    except ImportError:
        return
    truststore.inject_into_ssl()


def _make_auth(kind: str):
    if kind == "anonymous":
        return None
    if kind == "basic":
        user, pw = os.environ.get("PI_WEBAPI_USER"), os.environ.get("PI_WEBAPI_PASSWORD")
        if not user or pw is None:
            raise RuntimeError("Basic auth needs PI_WEBAPI_USER and PI_WEBAPI_PASSWORD in the environment.")
        return (user, pw)
    if kind == "kerberos":
        try:
            from requests_negotiate_sspi import HttpNegotiateAuth  # Windows
            return HttpNegotiateAuth()
        except ImportError:
            pass
        try:
            from requests_kerberos import HTTPKerberosAuth, OPTIONAL
            return HTTPKerberosAuth(mutual_authentication=OPTIONAL)
        except ImportError:
            raise RuntimeError("Kerberos auth needs the optional dependency: pip install 'pi-compression-tuner[kerberos]'")
    raise ValueError(f"unknown auth kind: {kind}")


def series_from_items(items: list[dict]) -> Series:
    """Convert PI Web API value items to a Series. Bad-quality and digital-state values are dropped."""
    ts, vs = [], []
    for i in items:
        val = i.get("Value")
        if i.get("Good") is False or isinstance(val, dict) or isinstance(val, bool):
            continue
        try:
            vs.append(float(val))
        except (TypeError, ValueError):
            continue
        ts.append(i["Timestamp"])
    if not ts:
        return Series([], [])
    return Series.from_pandas(pd.Series(vs, index=pd.to_datetime(ts, utc=True, format="ISO8601")))


def config_from_attributes(attrs: dict) -> PointConfig:
    d = PointConfig()

    def f(name, default):
        v = attrs.get(name)
        try:
            return float(v) if v is not None else default
        except (TypeError, ValueError):
            return default

    return PointConfig(
        excdev=f("excdev", d.excdev), excmin=f("excmin", d.excmin), excmax=f("excmax", d.excmax),
        compdev=f("compdev", d.compdev), compmin=f("compmin", d.compmin), compmax=f("compmax", d.compmax),
        compressing=bool(f("compressing", 1)), step=bool(f("step", 0)),
        zero=f("zero", d.zero), span=f("span", d.span),
    )
