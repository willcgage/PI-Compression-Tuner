from pi_compression_tuner.sources.piwebapi import PIWebAPI, PointRef, config_from_attributes, series_from_items


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self.body


class FakeSession:
    """Answers GETs from a dict of path -> body (or callable(params) -> body). Refuses writes."""

    def __init__(self, routes):
        self.routes = routes
        self.headers = {}
        self.verify = True
        self.calls = []
        self.post_routes = {}

    def get(self, url, params=None, timeout=None):
        path = url.split("/piwebapi/", 1)[1]
        self.calls.append((path, params))
        body = self.routes[path]
        return FakeResponse(body(params) if callable(body) else body)

    def post(self, url, params=None, json=None, timeout=None):
        """Batch requests (GETs only) are answered from the GET routes; other POSTs come from ``post_routes``."""
        path = url.split("/piwebapi/", 1)[1]
        if path == "batch":
            self.calls.append(("POST batch", None))
            assert all(r["Method"] == "GET" for r in json.values())
            return FakeResponse({k: {"Status": 200, "Content": self.get(r["Resource"]).json()} for k, r in json.items()})
        self.calls.append(("POST " + path, params))
        return FakeResponse(self.post_routes[path](params))

    def put(self, *a, **k):
        raise AssertionError("writes are not allowed")

    patch = delete = put


def _api(routes):
    return PIWebAPI("https://pi/piwebapi", session=FakeSession(routes))


def test_attributes_to_config():
    api = _api({"points/W1/attributes": {"Items": [
        {"Name": "compdev", "Value": 0.5}, {"Name": "excdev", "Value": 0.25}, {"Name": "compressing", "Value": 0},
        {"Name": "span", "Value": 200}, {"Name": "step", "Value": 1}]}})
    c = config_from_attributes(api.attributes(PointRef("A", "W1", "")))
    assert (c.compdev, c.excdev, c.compressing, c.span, c.step) == (0.5, 0.25, False, 200.0, True)


def test_recorded_pages_until_short_page():
    ts = [f"2026-01-01T00:00:{i:02d}Z" for i in range(10)]

    def recorded(params):
        start = params["startTime"]
        i0 = 0 if start == "*-1d" else ts.index(start)
        items = [{"Timestamp": t, "Value": float(i0 + k), "Good": True} for k, t in enumerate(ts[i0:i0 + params["maxCount"]])]
        return {"Items": items}

    api = _api({"streams/W1/recorded": recorded})
    s = api.recorded(PointRef("A", "W1", ""), "*-1d", "*", page_size=4)
    assert len(s) == 10
    assert s.v.tolist() == [float(i) for i in range(10)]


def test_series_drops_bad_and_digital_values():
    s = series_from_items([
        {"Timestamp": "2026-01-01T00:00:00Z", "Value": 1.0, "Good": True},
        {"Timestamp": "2026-01-01T00:00:01Z", "Value": {"Name": "Shutdown", "Value": 254}, "Good": False},
        {"Timestamp": "2026-01-01T00:00:02Z", "Value": 2.0, "Good": False},
        {"Timestamp": "2026-01-01T00:00:03.5Z", "Value": 3, "Good": True},
    ])
    assert s.v.tolist() == [1.0, 3.0]


def test_missing_attributes_use_defaults():
    c = config_from_attributes({"compdev": None})
    assert c.compmax == 28800.0 and c.compressing


def test_lookups_by_path():
    api = _api({"dataservers": lambda p: {"WebId": "DS1"} if p == {"path": "\\\\SRV"} else {},
                "points": lambda p: {"Name": "A", "WebId": "W1", "Path": p["path"]}})
    api.check("SRV")
    ref = api.point("SRV", "A")
    assert (ref.name, ref.web_id, ref.path) == ("A", "W1", "\\\\SRV\\A")


def test_find_points_filters_units_description_and_point_source():
    from pi_compression_tuner.sources.base import PointFilter
    items = [{"Name": f"T{i}", "WebId": f"W{i}", "Descriptor": d, "EngineeringUnits": u}
             for i, (d, u) in enumerate([("Feed flow", "gpm"), ("Header pressure", "psig"),
                                         ("Steam flow", "klb/h"), ("Return flow", "GPM")])]
    sources = {"W0": "OPC", "W1": "OPC", "W2": "OPC", "W3": "R"}
    routes = {"dataservers": {"WebId": "DS1"},
              "dataservers/DS1/points": lambda p: {"Items": items[p["startIndex"]:p["startIndex"] + p["maxCount"]]}}
    routes |= {f"points/{w}/attributes/pointsource": {"Value": v} for w, v in sources.items()}
    api = _api(routes)
    got = api.find_points("SRV", "*", 10, where=PointFilter(engunits="gpm", descriptor="FLOW"))
    assert [r.name for r in got] == ["T0", "T3"]
    got = api.find_points("SRV", "*", 10, where=PointFilter(engunits="gpm", pointsource="opc"))
    assert [r.name for r in got] == ["T0"]
    looked_up = [c[0] for c in api.s.calls if c[0].endswith("pointsource")]
    assert looked_up == ["points/W0/attributes/pointsource", "points/W3/attributes/pointsource"]  # only unit matches
    assert [c[0] for c in api.s.calls].count("POST batch") == 1  # one batch POST for the page, not one per point
    assert api.find_points("SRV", "*", 1, where=PointFilter(descriptor="*flow"))[0].name == "T0"
    assert api.last_search == {"scanned": 4, "capped": False}


def test_record_polls_markers_together_and_rides_out_a_failed_poll():
    import requests
    from pi_compression_tuner.sources import piwebapi
    refs = [PointRef(f"T{i}", f"W{i}") for i in range(30)]  # two chunks of markers
    polls = {"n": 0}

    def updates(params):
        polls["n"] += 1
        if polls["n"] == 3:  # the second poll's first request times out
            raise requests.ConnectTimeout("blip")
        ev = lambda m: [{"Timestamp": f"2026-01-01T00:00:{int(m[1:].split('.')[1]):02d}Z", "Value": 1.0, "Action": "Add"}]
        return {"Items": [{"Events": ev(m), "LatestMarker": f"{m.split('.')[0]}.{int(m.split('.')[1]) + 1}"}
                          for m in params["marker"]]}

    api = _api({})
    api.s.post_routes["streamsets/updates"] = lambda p: {"Items": [{"LatestMarker": f"m{w[1:]}.0"} for w in p["webId"]]}
    real_get = api.s.get

    def get(url, params=None, timeout=None):
        if url.endswith("streamsets/updates"):
            api.s.calls.append(("streamsets/updates", params))
            return FakeResponse(updates(params))
        return real_get(url, params, timeout)
    api.s.get = get
    batches = []
    stop = iter([False, False, True])
    out = api.record_snapshots(refs, duration_s=60, poll_s=0, on_batch=batches.append, stop=lambda: next(stop))
    assert [c[0] for c in api.s.calls] == ["POST streamsets/updates"] * 2 + ["streamsets/updates"] * 6
    assert len(batches[1]) == 5  # the first chunk of 25 failed in poll 2 and is picked up in poll 3
    # The failed request's markers were asked again, so the fake's per-marker events follow on without a gap.
    secs = {r.name: (out[r.name].t - out[r.name].t[0]).tolist() for r in refs}
    assert all(secs[f"T{i}"] == [0, 1] for i in range(25)) and all(secs[f"T{i}"] == [0, 1, 2] for i in range(25, 30))

    def always_down(url, params=None, timeout=None):
        raise requests.ConnectionError("down")
    api.s.get = always_down
    import pytest
    with pytest.raises(RuntimeError, match="30 polls in a row"):
        api.record_snapshots(refs[:1], duration_s=3600, poll_s=0)
    assert piwebapi.MAX_FAILED_POLLS == 30
