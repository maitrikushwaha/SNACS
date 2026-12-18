from collections import defaultdict
import math
import copy
import os


EDGE_WEIGHTS = {
    "dd": 1.0,
    "sd": float(os.environ.get("SD_EDGE_WEIGHT", 0.9)),
    "cf": 0.55,
    "seq": 0.30,
    "gd": 0.70,
    "contains": 0.10,
}


BASE_DECAY = 0.92
CONTROL_FLOW_DECAY = 0.75


SANITIZER_STRENGTH = 0.85
REENTRANCY_GUARD_STRENGTH = 0.90
LIMIT_CHECK_STRENGTH = 0.75

INITIAL_GUARD_CLEAN = 0.5
GUARDED_TAINT_RETAINED = 0.2


EXTERNAL_CALL_RISK = 1.30
DELEGATECALL_RISK = 1.50
ORACLE_RISK = 1.20
FINANCIAL_RISK = 1.25
PRIVILEGED_WRITE_RISK = 1.35


EPS = 1e-6


TAINT_ONLY = os.environ.get("TAINT_ONLY_TEACHER", "0") == "1"


class TaintState:
    def __init__(self, taint=0.0, clean=0.0, confidence=0.0, depth=0):
        self.taint = float(taint)
        self.clean = float(clean)

        self.confidence = float(confidence)

        self.depth = int(depth)

    def copy(self):
        return TaintState(taint=self.taint, clean=self.clean, confidence=self.confidence, depth=self.depth)

    def to_dict(self):
        return {
            "tainted": float(self.taint),
            "sanitized": float(self.clean),
            "confidence": float(self.confidence),
            "depth": int(self.depth),
        }


class SDGTaintEngine:
    def __init__(self, graph_json, update="synchronous"):
        assert update in ("synchronous", "sequential"), update

        self.graph_json = graph_json

        self.update = update

        self.nodes = {n["id"]: n for n in graph_json["nodes"]}

        self.edges = graph_json["edges"]

        self.out_edges = defaultdict(list)
        self.in_edges = defaultdict(list)

        for edge in self.edges:
            self.out_edges[edge["from"]].append(edge)
            self.in_edges[edge["to"]].append(edge)

        self.state = {nid: TaintState() for nid in self.nodes}

        self.analyse_authorization()

    def features(self, node):
        return node.get("features", {})

    def semantic(self, node):
        return node.get("semantic", {})

    def is_source(self, node):
        f = self.features(node)

        reads_entry_param = (node.get("meta") or {}).get("reads_entry_param", False)

        return any(
            [
                f.get("uses_tx_origin", False),
                f.get("uses_msg_sender", False),
                f.get("tainted_by_oracle", False),
                f.get("call_target_user_controlled", False),
                f.get("reads_block_info", False),
                reads_entry_param,
            ]
        )

    def meta(self, node):
        return node.get("meta") or {}

    def analyse_authorization(self):
        meta = {nid: self.meta(n) for nid, n in self.nodes.items()}

        self.auth_checks = {nid for nid, m in meta.items() if m.get("check_kind") == "auth"}

        self.auth_slots = set()

        for q in self.auth_checks:
            self.auth_slots.update(meta[q].get("check_reads", []))

        writers = [
            (nid, set(m["state_writes"]))
            for nid, m in meta.items()
            if m.get("state_writes")
            and self.features(self.nodes[nid]).get("function_is_entry_point", False)
            and not m.get("is_constructor", False)
        ]

        effective = set(self.auth_checks)

        while True:
            writable = set()

            for nid, slots in writers:
                if not effective.intersection(meta[nid].get("guarded_by", [])):
                    writable |= slots

            still = {q for q in effective if not writable.intersection(meta[q].get("check_reads", []))}

            if still == effective:
                break

            effective = still

        self.effective_auth = effective
        self.attacker_writable = writable

        self.protection = {}

        for nid, m in meta.items():
            covering = [q for q in m.get("guarded_by", []) if q in effective]

            if covering:
                self.protection[nid] = max(self.sanitizer_strength(self.nodes[q]) for q in covering)

    def writes_authorization_state(self, node):
        if self.meta(node).get("is_constructor", False):
            return False

        return bool(self.auth_slots.intersection(self.meta(node).get("state_writes", [])))

    def sink_kinds(self, node):
        return set(self.meta(node).get("sink_kinds", []))

    def is_sink(self, node):
        m = self.meta(node)

        if m.get("is_constructor", False) or not m.get("function"):
            return False

        if not self.features(node).get("function_is_entry_point", False):
            return False

        if self.sink_kinds(node) and not m.get("caller_owned", False):
            return True

        return self.writes_authorization_state(node)

    def is_privileged(self, node):
        return "selfdestruct" in self.sink_kinds(node) or self.writes_authorization_state(node)

    def is_sanitizer(self, node):
        f = self.features(node)
        s = self.semantic(node)

        kind = self.meta(node).get("check_kind")

        if kind == "auth_weak" or (kind == "auth" and node["id"] not in self.effective_auth):
            return False

        guard_kind = s.get("guard_kind")

        checks = [
            kind is not None,
            f.get("is_require", False),
            f.get("reentrancy_guard_present", False),
            f.get("is_assert", False),
            guard_kind in ["auth", "ownership", "role", "reentrancy"],
        ]
        return any(checks)

    def sanitizer_strength(self, node):
        f = self.features(node)

        if f.get("reentrancy_guard_present", False):
            return REENTRANCY_GUARD_STRENGTH

        if self.meta(node).get("check_kind") == "numeric":
            return LIMIT_CHECK_STRENGTH

        return SANITIZER_STRENGTH

    def risk_multiplier(self, node):
        f = self.features(node)

        kinds = self.sink_kinds(node)

        risk = 1.0

        if "external_call" in kinds:
            risk *= EXTERNAL_CALL_RISK

        if "delegatecall" in kinds:
            risk *= DELEGATECALL_RISK

        if f.get("tainted_by_oracle", False):
            risk *= ORACLE_RISK

        if "token_transfer" in kinds:
            risk *= FINANCIAL_RISK

        if "selfdestruct" in kinds or self.writes_authorization_state(node):
            risk *= PRIVILEGED_WRITE_RISK

        return risk

    def initialize(self):
        for nid, node in self.nodes.items():
            state = TaintState()

            protection = 0.0 if TAINT_ONLY else self.protection.get(nid, 0.0)

            if self.is_source(node) or (self.is_sink(node) and self.is_privileged(node)):
                state.taint = 1.0 - protection
                state.confidence = 1.0

            if not TAINT_ONLY:
                if nid in self.effective_auth:
                    state.clean = INITIAL_GUARD_CLEAN

                state.clean = max(state.clean, self.protection.get(nid, 0.0))

            self.state[nid] = state

    def contribution(self, edge, src_state):
        etype = edge["type"]

        src_node = self.nodes[edge["from"]]
        dst_id = edge["to"]

        weight = EDGE_WEIGHTS[etype]

        decay = BASE_DECAY

        if etype == "cf":
            decay *= CONTROL_FLOW_DECAY

        propagated_taint = src_state.taint * weight * decay

        propagated_clean = min(src_state.clean * weight * decay, self.protection.get(dst_id, 0.0))

        propagated_taint *= 1.0 / (1.0 + 0.05 * src_state.depth)

        if self.is_sanitizer(src_node) and not TAINT_ONLY:
            propagated_taint *= 1.0 - self.sanitizer_strength(src_node)

        if dst_id in self.protection and not TAINT_ONLY:
            propagated_taint *= GUARDED_TAINT_RETAINED

        propagated_taint *= self.risk_multiplier(self.nodes[dst_id])

        return min(propagated_taint, 1.0), min(propagated_clean, 1.0), src_state.confidence * weight

    def step(self):
        if self.update == "sequential":
            return self.step_sequential()

        new_state = {nid: self.state[nid].copy() for nid in self.nodes}

        best = {}

        for edge in self.edges:
            if edge["type"] not in EDGE_WEIGHTS:
                continue

            old = self.state[edge["to"]]

            taint, clean, confidence = self.contribution(edge, self.state[edge["from"]])

            if taint > old.taint + EPS or clean > old.clean + EPS:
                b = best.setdefault(edge["to"], [old.taint, old.clean, old.confidence])

                b[0] = max(b[0], taint)
                b[1] = max(b[1], clean)
                b[2] = max(b[2], confidence)

        for dst_id, (taint, clean, confidence) in best.items():
            s = new_state[dst_id]

            s.taint, s.clean, s.confidence = taint, clean, confidence

            s.depth = min(s.depth + 1, 100)

        self.state = new_state

        return bool(best)

    def step_sequential(self):
        new_state = {nid: self.state[nid].copy() for nid in self.nodes}

        changed = False

        for edge in self.edges:
            if edge["type"] not in EDGE_WEIGHTS:
                continue

            dst_state = new_state[edge["to"]]

            taint, clean, confidence = self.contribution(edge, self.state[edge["from"]])

            updated_taint = max(dst_state.taint, taint)

            updated_clean = max(dst_state.clean, clean)

            if abs(updated_taint - dst_state.taint) > EPS or abs(updated_clean - dst_state.clean) > EPS:
                dst_state.taint = updated_taint
                dst_state.clean = updated_clean

                dst_state.confidence = max(dst_state.confidence, confidence)

                dst_state.depth = min(dst_state.depth + 1, 100)

                changed = True

        self.state = new_state

        return changed

    def snapshot(self):
        return {nid: self.state[nid].to_dict() for nid in self.nodes}

    def compute_edge_labels(self):
        labels = []

        for edge in self.edges:
            src = edge["from"]
            dst = edge["to"]

            etype = edge["type"]

            weight = EDGE_WEIGHTS.get(etype, 0.0)

            src_state = self.state[src]

            contribution = src_state.taint * weight * src_state.confidence

            labels.append(
                {
                    "from": src,
                    "to": dst,
                    "type": etype,
                    "label": float(min(contribution, 1.0)),
                    "active": bool(contribution > 0.1),
                }
            )

        return labels

    def compute_graph_label(self):
        max_risk = 0.0

        for nid, node in self.nodes.items():
            if not self.is_sink(node):
                continue

            state = self.state[nid]

            clean_factor = 1.0 if TAINT_ONLY else (1.0 - state.clean)

            risk = state.taint * clean_factor * self.risk_multiplier(node)

            max_risk = max(max_risk, risk)

        return float(min(max_risk, 1.0))

    def extract_paths(self):
        paths = []

        for nid, node in self.nodes.items():
            if not self.is_sink(node):
                continue

            state = self.state[nid]

            if state.taint < 0.10:
                continue

            path = self.backtrack_path(nid)

            if len(path) == 0:
                continue

            paths.append({"sink": nid, "risk": float(state.taint * (1.0 - state.clean)), "path": path})

        return paths

    def backtrack_path(self, target):
        path = [target]

        current = target

        visited = set()

        while True:
            if current in visited:
                break

            visited.add(current)

            best_prev = None
            best_score = 0.0

            for edge in self.in_edges[current]:
                etype = edge["type"]

                if etype not in EDGE_WEIGHTS:
                    continue

                src = edge["from"]

                score = self.state[src].taint * EDGE_WEIGHTS[etype]

                if score > best_score:
                    best_score = score
                    best_prev = src

            if best_prev is None:
                break

            path.append(best_prev)

            current = best_prev

            if self.is_source(self.nodes[current]):
                break

        return list(reversed(path))

    def run(self, max_iters=10):
        self.initialize()

        history = []
        edge_history = []

        for _ in range(max_iters):
            history.append(copy.deepcopy(self.snapshot()))

            edge_history.append(copy.deepcopy(self.compute_edge_labels()))

            changed = self.step()

            if not changed:
                break

        y_node = {
            nid: {
                "tainted": float(self.state[nid].taint),
                "sanitized": float(self.state[nid].clean),
                "confidence": float(self.state[nid].confidence),
            }
            for nid in self.nodes
        }

        y_graph = self.compute_graph_label()

        y_edge = self.compute_edge_labels()

        paths = self.extract_paths()

        return {
            "history": history,
            "edge_history": edge_history,
            "y_node": y_node,
            "y_edge": y_edge,
            "y_graph": y_graph,
            "paths": paths,
        }

