"""Schedule hot meal pickups and flats using shortest paths and real delivery windows."""
from heapq import heappop, heappush

from . import feeds, operations, planning, reliability


REQUIRED = ("pickups", "deliveries", "thermal_seconds", "minimum_served")
OPTIONAL = ("limit", "reliability_window_seconds", "correction_id")
SHIFT_FIELDS = ("id", "base", "capacity", "edges", "from_at", "until_at")


def normalize(row):
    feeds.fields(row, SHIFT_FIELDS, ("name",))
    first, last = feeds.interval(row, "from_at", "until_at")
    base = feeds.token(row["base"], "base")
    name = feeds.text(row["name"], "name", 40) if row.get("name") else None
    raw = row["edges"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 80:
        raise ValueError("Shift road network needs 1–80 directed edges")
    edges = []
    seen = set()
    for item in raw:
        feeds.fields(item, ("from", "to", "seconds"))
        a, b = (feeds.token(item[name], name) for name in ("from", "to"))
        if a == b or (a, b) in seen:
            raise ValueError("Network contains repeated edges or a self loop")
        seen.add((a, b))
        edges.append([a, b, feeds.number(item["seconds"], "seconds", 10, 12000)])
    if not any(a == base for a, _, _ in edges):
        raise ValueError("Shift must link the pickup hub to the road network")
    return {"id": feeds.token(row["id"], "id"), "name": name or feeds.token(row["id"], "id"),
            "base": base, "capacity": feeds.number(row["capacity"], "capacity", 1, 20),
            "edges": edges, "from_at": first, "until_at": last}


def fact(subject, state):
    feeds.fields(state, ("on_duty", "capacity"), reliability.FACT_LATE_FIELDS)
    result = {"on_duty": feeds.boolean(state["on_duty"], "on_duty"),
              "capacity": feeds.number(state["capacity"], "capacity", 0, 20)}
    raw_events = None
    for key in ("late_records", "late_events", "lates"):
        if key in state:
            raw_events = state[key]
            break
    if raw_events is not None:
        result["late_records"] = reliability.validate_events(raw_events)
    for key in ("late_count", "recent_late_count"):
        if key in state:
            result["late_count"] = feeds.number(state[key], key, 0, 100)
            break
    for key in ("late_minutes", "late_total_minutes"):
        if key in state:
            result["late_minutes"] = feeds.number(state[key], key, 0, 10000)
            break
    return result


def load_stops(values, fields, cap):
    if not isinstance(values, list) or not 1 <= len(values) <= cap:
        raise ValueError(f"Expected 1–{cap} route stops")
    parsed = {}
    for item in values:
        feeds.fields(item, ("code", "location", "start_at", "end_at", *fields))
        code = feeds.token(item["code"], "code")
        if code in parsed:
            raise ValueError("Stop code must be unique")
        first, last = feeds.interval(item)
        parsed[code] = {"code": code, "location": feeds.token(item["location"], "location"), "first": first, "last": last}
        parsed[code].update({key: item[key] for key in fields})
    return parsed


def query(data):
    pickups = load_stops(data["pickups"], (), 3)
    drops = load_stops(data["deliveries"], ("pickup", "priority", "building"), 5)
    if pickups.keys() & drops.keys():
        raise ValueError("Pickup and delivery stop codes must be distinct")
    for row in drops.values():
        row["pickup"] = feeds.token(row["pickup"], "pickup")
        if row["pickup"] not in pickups:
            raise ValueError("Every delivery needs a declared pickup")
        row["priority"] = feeds.number(row["priority"], "priority", 1, 6)
        row["building"] = feeds.token(row["building"], "building")
    minimum = feeds.number(data["minimum_served"], "minimum_served", 1, len(drops))
    return {"pickups": pickups, "deliveries": drops, "minimum_served": minimum,
            "thermal_seconds": feeds.number(data["thermal_seconds"], "thermal_seconds", 120, 10800),
            "limit": feeds.number(data.get("limit", 4), "limit", 1, 100)}


def distances(edges, origins):
    graph = {}
    for first, last, cost in edges:
        graph.setdefault(first, []).append((last, cost))
    matrix = {}
    for source in sorted(origins):
        settled = {}
        todo = [(0, source)]
        while todo:
            duration, node = heappop(todo)
            if node in settled:
                continue
            settled[node] = duration
            for destination, more in graph.get(node, ()):
                if destination not in settled:
                    heappush(todo, (duration + more, destination))
        matrix[source] = settled
    return matrix


def schedule(path, stops, delivery, matrix, base, first, last, thermal):
    """Solve earliest times with both forward travel and reverse heat-window constraints."""
    times = [stops[code]["first"] for code in path]
    caps = [min(last, stops[code]["last"]) for code in path]
    initial = matrix[base].get(stops[path[0]]["location"])
    if initial is None:
        return None
    times[0] = max(times[0], first + initial)
    lower_bounds = []
    indexes = {code: offset for offset, code in enumerate(path)}
    for i, code in enumerate(path):
        if i:
            previous = stops[path[i - 1]]["location"]
            travel = matrix[previous].get(stops[code]["location"])
            if travel is None:
                return None
            lower_bounds.append((i - 1, i, travel))
        if code in delivery:
            pickup = indexes[delivery[code]["pickup"]]
            lower_bounds.append((i, pickup, -thermal))
    for _ in range(len(path)):
        changed = False
        for source, target, delta in lower_bounds:
            required = times[source] + delta
            if required > times[target]:
                times[target] = required
                changed = True
        if any(at >= finish for at, finish in zip(times, caps, strict=True)):
            return None
        if not changed:
            return [{"code": name, "location": stops[name]["location"], "at": at}
                    for name, at in zip(path, times, strict=True)]
    return None  # A positive cycle would force an unlimited delay; the route is infeasible.


def find_route(crew, request, start, end):
    stops = request["pickups"] | request["deliveries"]
    delivery = request["deliveries"]
    matrix = distances(crew["edges"], {crew["base"], *(entry["location"] for entry in stops.values())})
    best = None

    def search(path, picked, delivered, trace):
        nonlocal best
        if len(delivered) >= request["minimum_served"] and path[-1] in delivery:
            importance = sum(delivery[key]["priority"] for key in delivered)
            buildings = len({delivery[key]["building"] for key in delivered})
            key = -importance, -len(delivered), -buildings, trace[-1]["at"], path
            if best is None or key < best[0]:
                best = key, trace, delivered
        for code in stops:
            if code in picked or code in delivered:
                continue
            new_path = (*path, code)
            if code in delivery:
                if delivery[code]["pickup"] not in picked:
                    continue
                next_picked, next_delivered = picked, delivered | {code}
            else:
                next_picked, next_delivered = picked | {code}, delivered
                reserved = sum(item["pickup"] in next_picked and target not in delivered for target, item in delivery.items())
                if reserved > crew["capacity"] or not any(item["pickup"] == code for item in delivery.values()):
                    continue
            adjusted = schedule(new_path, stops, delivery, matrix, crew["base"], start, end, request["thermal_seconds"])
            if adjusted:
                search(new_path, next_picked, next_delivered, adjusted)

    search((), set(), set(), [])
    return best


def affected_flag(crew_id, view, affected_subject, correction_id):
    """Whether this recommendation is changed by the new backfill record."""
    if correction_id is not None and crew_id == affected_subject:
        return True, [f"correction:{correction_id}"]
    if view["late_count"] > 0:
        return True, ["late_records"]
    return False, []


def propose(rows, request, states, start, end, booked, context=None):
    context = context or {}
    rel_index = context.get("reliability") or {}
    window = context.get("window_seconds", reliability.DEFAULT_WINDOW_SECONDS)
    affected_subject = context.get("affected_subject")
    correction_id = context.get("correction_id")
    found, omitted = [], {}
    for row in rows:
        change = states.get(row["id"])
        capacity = min(row["capacity"], change.state["capacity"]) if change else row["capacity"]
        if capacity == 0 or change and not change.state["on_duty"]:
            omitted[row["id"]] = "volunteer_unavailable"
            continue
        first, last = max(start, row["from_at"]), min(end, row["until_at"])
        if last <= first:
            omitted[row["id"]] = "shift_outside_delivery_window"
            continue
        match = find_route(row | {"capacity": capacity}, request, first, last)
        if match is None:
            omitted[row["id"]] = "minimum_coverage_unreachable"
            continue
        key, stops, delivered = match
        claims = [planning.claim(row["id"], first, key[3] + 1)]
        if planning.conflicts(claims, booked):
            omitted[row["id"]] = "shift_already_assigned"
            continue
        view = rel_index.get(row["id"]) or reliability.zero_view(window)
        affected, reasons = affected_flag(row["id"], view, affected_subject, correction_id)
        payload = {"stop_times": stops, "served": sorted(delivered), "unserved": sorted(request["deliveries"].keys() - delivered),
                   "buildings": -key[2], "completed_at": key[3], "thermal_limit_seconds": request["thermal_seconds"]}
        option = planning.option(row["id"], -key[0], claims, payload, operations.referenced(states, [row["id"]]),
                                 reliability=view, affected=affected, affected_reasons=reasons,
                                 crew_name=row.get("name", row["id"]))
        # Route quality first (-importance, -served, -buildings); reliability is
        # the decisive tie-breaker for otherwise equal plans, then earlier finish
        # and the deterministic route/id order keep the ranking stable.
        rank_key = (key[0], key[1], key[2], view["late_count"], view["late_minutes"], key[3], key[4])
        found.append((rank_key, option))
    found.sort(key=lambda item: (item[0], item[1]["id"]))
    return [option for _, option in found[:request["limit"]]], omitted


ACTIONS = {}
