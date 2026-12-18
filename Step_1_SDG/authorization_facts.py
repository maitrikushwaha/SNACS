from slither.core.cfg.node import NodeType
from slither.core.declarations import Modifier, SolidityVariableComposed
from slither.core.variables.local_variable import LocalVariable
from slither.core.variables.state_variable import StateVariable
from slither.slithir.operations import (
    Assignment,
    Binary,
    BinaryType,
    Condition,
    HighLevelCall,
    Index,
    InternalCall,
    LibraryCall,
    LowLevelCall,
    Member,
    OperationWithLValue,
    Send,
    SolidityCall,
    Transfer,
    TypeConversion,
    Unary,
)
from slither.slithir.operations.unary import UnaryType
from slither.slithir.variables import Constant, ReferenceVariable

ORDERING = {BinaryType.LESS, BinaryType.GREATER, BinaryType.LESS_EQUAL, BinaryType.GREATER_EQUAL}
IDENTITY = {BinaryType.EQUAL, BinaryType.NOT_EQUAL}
CALLER_FUNCS = {"_msgSender", "msgSender", "_msgsender"}
KIND_RANK = {"auth": 4, "auth_weak": 3, "auth_bypassable": 2, "numeric": 1, "other": 0}
AUTH = {"auth", "auth_weak"}
MAX_DEPTH = 4

TOKEN_TRANSFER_FUNCS = {"transfer", "transferFrom", "safeTransfer", "safeTransferFrom",
                        "approve", "safeApprove", "safeIncreaseAllowance"}
TOKEN_ARGS = {"transfer": (0, 1), "transferFrom": (1, 2), "safeTransferFrom": (1, 2),
              "approve": (0, 1), "safeApprove": (0, 1)}
LIBRARY_TOKEN_ARGS = {"safeTransfer": (1, 2), "safeTransferFrom": (2, 3),
                      "safeApprove": (1, 2), "safeIncreaseAllowance": (1, 2)}


def is_limit_comparison(ir):
    """SlithIR semantics for features.has_limit_checks: an ordering comparison."""
    return isinstance(ir, Binary) and ir.type in ORDERING


def is_external_call(ir):
    """A call that leaves the contract. LibraryCall subclasses HighLevelCall in
    SlithIR but executes the library code in the caller's context."""
    return isinstance(ir, (HighLevelCall, LowLevelCall)) and not isinstance(ir, LibraryCall)


def _canon(v):
    return getattr(v, "canonical_name", None) or str(v)


def _hashable(v):
    try:
        hash(v)
        return True
    except TypeError:
        return False


def _callee(ir):
    return getattr(ir, "function", None)


def _fname(ir):
    return str(getattr(ir, "function_name", None) or getattr(_callee(ir), "name", None) or "")


def _is_check_call(ir):
    if not isinstance(ir, SolidityCall):
        return False
    name = getattr(ir.function, "name", "") or ""
    return name.startswith("require(") or name.startswith("assert(")


def _is_revert_call(ir):
    return isinstance(ir, SolidityCall) and (getattr(ir.function, "name", "") or "").startswith("revert")


def _reverts(node):
    """The branch starting at `node` immediately throws or reverts."""
    if node is None:
        return False
    if node.type == NodeType.THROW:
        return True
    return any(_is_revert_call(ir) for ir in node.irs or [])


def _returns(node):
    return node is not None and node.type == NodeType.RETURN


def _terminates(node):
    return node.type in (NodeType.THROW, NodeType.RETURN) or any(_is_revert_call(ir) for ir in node.irs or [])


def ir_sink_kinds(ir, transitive_internal=True, _seen=None):
    """Sensitive-operation kinds of one SlithIR operation.

    Library calls take the kinds of the library function's own operations (so
    SafeMath gives none and Address.sendValue gives eth_transfer); internal calls
    likewise when `transitive_internal` (the SDG feature uses False).
    """
    kinds = set()
    if isinstance(ir, (Transfer, Send)):
        kinds.add("eth_transfer")
    elif isinstance(ir, LowLevelCall):
        fn = _fname(ir)
        if fn in ("delegatecall", "callcode"):
            kinds |= {"external_call", "delegatecall"}
        elif fn != "staticcall":
            kinds.add("external_call")
            v = getattr(ir, "call_value", None)
            if v is not None and not (isinstance(v, Constant) and str(v.value) == "0"):
                kinds.add("eth_transfer")
    elif isinstance(ir, LibraryCall):
        kinds |= function_sink_kinds(ir.function, transitive_internal=True, _seen=_seen)
    elif isinstance(ir, HighLevelCall):
        callee = _callee(ir)
        if not (callee is not None and (getattr(callee, "view", False) or getattr(callee, "pure", False))):
            kinds.add("external_call")
            if _fname(ir) in TOKEN_TRANSFER_FUNCS:
                kinds.add("token_transfer")
    elif isinstance(ir, SolidityCall):
        name = getattr(ir.function, "name", "") or ""
        if name.startswith(("selfdestruct", "suicide")):
            kinds.add("selfdestruct")
    elif isinstance(ir, InternalCall) and transitive_internal and ir.function is not None \
            and not isinstance(ir.function, Modifier):
        kinds |= function_sink_kinds(ir.function, transitive_internal=True, _seen=_seen)
    return kinds


_SINK_CACHE = {}


def function_sink_kinds(fn, transitive_internal=True, _seen=None):
    if fn is None:
        return set()
    key = (id(fn), transitive_internal)
    if key in _SINK_CACHE:
        return _SINK_CACHE[key]
    _seen = _seen if _seen is not None else set()
    if id(fn) in _seen:
        return set()
    _seen.add(id(fn))
    kinds = set()
    for n in fn.nodes:
        for ir in n.irs or []:
            kinds |= ir_sink_kinds(ir, transitive_internal, _seen)
    _SINK_CACHE[key] = kinds
    return kinds


class FunctionFacts:
    """Def-use view of one function, enough to slice a checked condition."""

    def __init__(self, function):
        self.function = function
        self.params = set(function.parameters)
        self.defs = {}
        for n in function.nodes:
            for ir in n.irs or []:
                if isinstance(ir, OperationWithLValue) and ir.lvalue is not None:
                    self.defs.setdefault(ir.lvalue, []).append(ir)

    def origin(self, v, seen=None):
        """State variable a reference/local ultimately denotes, if any."""
        seen = seen or set()
        if isinstance(v, StateVariable):
            return v
        if not _hashable(v) or v in seen:
            return None
        seen.add(v)
        for ir in self.defs.get(v, []):
            if isinstance(ir, (Index, Member)):
                o = self.origin(ir.variable_left, seen)
                if o is not None:
                    return o
            if isinstance(v, LocalVariable) and isinstance(ir, Assignment):
                o = self.origin(ir.rvalue, seen)
                if o is not None and getattr(v, "is_storage", False):
                    return o
        return None

    def caller_kind(self, v, seen=None):
        """'caller' (msg.sender / _msgSender()), 'origin' (tx.origin) or None."""
        seen = seen or set()
        if isinstance(v, SolidityVariableComposed):
            return {"msg.sender": "caller", "tx.origin": "origin"}.get(v.name)
        if not _hashable(v) or v in seen:
            return None
        seen.add(v)
        for ir in self.defs.get(v, []):
            if isinstance(ir, (Assignment, TypeConversion)):
                src = ir.rvalue if isinstance(ir, Assignment) else ir.variable
                k = self.caller_kind(src, seen)
                if k:
                    return k
            if isinstance(ir, (InternalCall, HighLevelCall)):
                if _fname(ir) in CALLER_FUNCS:
                    return "caller"
        return None

    def param_derived(self, v, seen=None):
        seen = seen or set()
        if not _hashable(v):
            return any(self.param_derived(x, seen) for x in v)
        if v in self.params:
            return True
        if v in seen or isinstance(v, (StateVariable, Constant)):
            return False
        seen.add(v)
        for ir in self.defs.get(v, []):
            if any(self.param_derived(r, seen) for r in ir.read):
                return True
        return False

    def principal_like(self, v):
        """Operand an identity test may compare the caller against: stored or
        constant, not the caller itself, not attacker-chosen, not zero."""
        if self.caller_kind(v):
            return False
        if isinstance(v, Constant):
            return str(v.value) not in ("0", "False", "0x0000000000000000000000000000000000000000")
        if self._is_zero_address(v):
            return False
        return not self.param_derived(v)

    def _is_zero_address(self, v):
        for ir in self.defs.get(v, []):
            if isinstance(ir, TypeConversion) and isinstance(ir.variable, Constant) and str(ir.variable.value) == "0":
                return True
        return False

    def slice_irs(self, v, seen=None):
        """Backward slice (defining operations) of a value within the function."""
        seen = seen if seen is not None else set()
        out = []
        if not _hashable(v) or v in seen:
            return out
        seen.add(v)
        for ir in self.defs.get(v, []):
            out.append(ir)
            for r in ir.read:
                out.extend(self.slice_irs(r, seen))
        return out

    def classify(self, v, pos=True, depth=0, seen=None):
        """(flags, reads) of the requirement "condition v evaluates to `pos`".

        Polarity: an identity test or caller-keyed membership is an
        authorization only when execution requires it to HOLD
        (require(msg.sender == owner), require(admins[msg.sender]),
        if (msg.sender != owner) revert). Its negation (require(msg.sender != x),
        require(!blacklist[msg.sender])) excludes principals and is "other".
        A disjunction authorizes only if every disjunct does; otherwise it is
        "auth_bypassable" (attacker can satisfy the other disjunct).
        """
        seen = seen if seen is not None else set()
        if isinstance(v, StateVariable):
            return {"other"}, {_canon(v)}
        if isinstance(v, Constant):
            return {"other"}, set()
        if not _hashable(v) or (v, pos) in seen or depth > 40:
            return {"other"}, set()
        seen.add((v, pos))
        irs = self.defs.get(v, [])
        if not irs:
            return {"other"}, set()
        flags, reads = set(), set()
        for ir in irs:
            for r in ir.read:
                o = r if isinstance(r, StateVariable) else self.origin(r)
                if o is not None:
                    reads.add(_canon(o))
            f, rd = self._classify_ir(ir, pos, depth, seen)
            flags |= f
            reads |= rd
        return flags or {"other"}, reads

    def _reads_of(self, values, depth, seen):
        reads = set()
        for r in values:
            reads |= self.classify(r, True, depth + 1, seen)[1]
        return reads

    def _classify_ir(self, ir, pos, depth, seen):
        if isinstance(ir, Binary) and ir.type in ORDERING:
            return {"numeric"}, self._reads_of((ir.variable_left, ir.variable_right), depth, seen)

        if isinstance(ir, Binary) and ir.type in IDENTITY:
            a, b = ir.variable_left, ir.variable_right
            holds = pos == (ir.type == BinaryType.EQUAL)
            for x, y in ((a, b), (b, a)):
                if isinstance(y, Constant) and str(y.value) in ("True", "False"):
                    return self.classify(x, holds == (str(y.value) == "True"), depth + 1, seen)
            reads = self._reads_of((a, b), depth, seen)
            ka, kb = self.caller_kind(a), self.caller_kind(b)
            if (ka and self.principal_like(b)) or (kb and self.principal_like(a)):
                if holds:
                    return {"auth" if "caller" in (ka, kb) else "auth_weak"}, reads
                return {"other"}, reads
            return {"other"}, reads

        if isinstance(ir, Binary) and ir.type in (BinaryType.ANDAND, BinaryType.OROR):
            fa, ra = self.classify(ir.variable_left, pos, depth + 1, seen)
            fb, rb = self.classify(ir.variable_right, pos, depth + 1, seen)
            conjunction = (ir.type == BinaryType.ANDAND) == pos
            if conjunction or (fa & AUTH and fb & AUTH):
                return fa | fb, ra | rb
            if (fa | fb) & AUTH:
                return ((fa | fb) - AUTH) | {"auth_bypassable"}, ra | rb
            return fa | fb, ra | rb

        if isinstance(ir, Unary):
            negates = getattr(ir, "type", None) == UnaryType.BANG
            return self.classify(ir.rvalue, (not pos) if negates else pos, depth + 1, seen)

        if isinstance(ir, (TypeConversion, Assignment)):
            src = ir.rvalue if isinstance(ir, Assignment) else ir.variable
            return self.classify(src, pos, depth + 1, seen)

        if isinstance(ir, Index):
            reads = self.classify(ir.variable_left, True, depth + 1, seen)[1]
            k = self.caller_kind(ir.variable_right)
            if k:
                if pos:
                    return {"auth" if k == "caller" else "auth_weak"}, reads
                return {"other"}, reads
            return {"other"}, reads

        if isinstance(ir, Member):
            return self.classify(ir.variable_left, pos, depth + 1, seen)

        if isinstance(ir, (InternalCall, HighLevelCall)):
            callee = _callee(ir)
            args = list(getattr(ir, "arguments", []) or [])
            kinds = {self.caller_kind(a) for a in args} - {None}
            reads = set()
            if isinstance(ir, InternalCall) and callee is not None:
                reads |= {_canon(s) for s in callee.all_state_variables_read()}
            elif isinstance(ir, HighLevelCall) and isinstance(ir.destination, StateVariable):
                reads.add(_canon(ir.destination))
            if kinds:
                if pos:
                    return {"auth" if "caller" in kinds else "auth_weak"}, reads
                return {"other"}, reads
            if isinstance(ir, InternalCall) and callee is not None and depth < MAX_DEPTH:
                k, rd = returns_auth_predicate(callee, depth + 1)
                if k in AUTH and not pos:
                    k = "other"
                return {k}, reads | rd
            return {"other"}, reads

        return {"other"}, set()

    def caller_keyed_ledgers(self, irs):
        """State mappings indexed by the caller within the given operations."""
        out = set()
        for ir in irs:
            if isinstance(ir, Index) and self.caller_kind(ir.variable_right):
                o = self.origin(ir.variable_left)
                if o is not None:
                    out.add(o)
        return out


def _kind(flags):
    return max(flags, key=lambda f: KIND_RANK[f]) if flags else "other"


_PRED_CACHE = {}


def returns_auth_predicate(fn, depth=0):
    """Kind of the boolean a callee returns (e.g. isOwner() { return msg.sender == owner; })."""
    key = (id(fn), "ret")
    if key in _PRED_CACHE:
        return _PRED_CACHE[key]
    _PRED_CACHE[key] = ("other", set())
    ff = FunctionFacts(fn)
    flags, reads = set(), set()
    for n in fn.nodes:
        for ir in n.irs or []:
            if type(ir).__name__ == "Return":
                for v in ir.values:
                    f, rd = ff.classify(v, True, depth)
                    flags |= f
                    reads |= rd
    out = (_kind(flags), reads)
    _PRED_CACHE[key] = out
    return out


_CHECK_CACHE = {}


def callee_checks(fn, depth=0):
    """Best (kind, reads) over the checks a modifier/internal function performs."""
    key = id(fn)
    if key in _CHECK_CACHE:
        return _CHECK_CACHE[key]
    _CHECK_CACHE[key] = None
    best = None
    for check in function_checks(fn, depth):
        if best is None or KIND_RANK[check["kind"]] > KIND_RANK[best[0]]:
            best = (check["kind"], set(check["reads"]))
        elif KIND_RANK[check["kind"]] == KIND_RANK[best[0]]:
            best[1].update(check["reads"])
    _CHECK_CACHE[key] = best
    return best


def function_checks(fn, depth=0):
    """Checks in one function body: [{node, index, kind, reads, scope_from}].

    scope_from is "after" (the check's own node dominates its scope) or the CFG
    node of the branch on which execution continues (if-revert / if-return).
    """
    ff = FunctionFacts(fn)
    out = []
    for n in fn.nodes:
        irs = n.irs or []
        for i, ir in enumerate(irs):
            if _is_check_call(ir) and ir.arguments:
                out.append(_check(ff, n, i, ir.arguments[0], True, "after", depth))
            elif isinstance(ir, Condition) and n.type in (NodeType.IF, NodeType.IFLOOP):
                t, f = n.son_true, n.son_false
                if _reverts(t) and not _reverts(f):
                    out.append(_check(ff, n, i, ir.value, False, f, depth))
                elif _reverts(f) and not _reverts(t):
                    out.append(_check(ff, n, i, ir.value, True, t, depth))
                elif _returns(t) and not _returns(f) or _returns(f) and not _returns(t):
                    pos, cont = (False, f) if _returns(t) else (True, t)
                    c = _check(ff, n, i, ir.value, pos, cont, depth)
                    if c["kind"] in AUTH | {"auth_bypassable"}:
                        out.append(c)
                elif n.type == NodeType.IF:
                    for pos, cont in ((True, t), (False, f)):
                        c = _check(ff, n, i, ir.value, pos, cont, depth)
                        if cont is not None and c["kind"] in AUTH | {"auth_bypassable"}:
                            out.append(c)
                            break
            elif isinstance(ir, InternalCall) and depth < MAX_DEPTH and ir.function is not None \
                    and getattr(ir, "lvalue", None) is None:
                cc = callee_checks(ir.function, depth + 1)
                if cc is not None:
                    out.append({"node": n, "index": i, "kind": cc[0], "reads": sorted(cc[1]),
                                "scope_from": "after"})
    return out


def _check(ff, node, index, cond, pos, scope_from, depth):
    flags, reads = ff.classify(cond, pos, depth)
    return {"node": node, "index": index, "kind": _kind(flags), "reads": sorted(reads),
            "scope_from": scope_from}


def dominators(fn):
    """(dominator sets, predecessor lists) over the function CFG in which
    reverting, throwing and returning nodes have no successors.
    Unreachable nodes are absent."""
    entry = fn.entry_point
    if entry is None:
        return {}, {}
    succ = {n: ([] if _terminates(n) else [s for s in n.sons if s is not None]) for n in fn.nodes}
    reach, stack = [], [entry]
    seen = set()
    while stack:
        n = stack.pop()
        if n in seen or n not in succ:
            continue
        seen.add(n)
        reach.append(n)
        stack.extend(succ[n])
    preds = {n: [] for n in reach}
    for n in reach:
        for s in succ[n]:
            if s in preds:
                preds[s].append(n)
    dom = {n: set(reach) for n in reach}
    dom[entry] = {entry}
    changed = True
    while changed:
        changed = False
        for n in reach:
            if n is entry:
                continue
            new = set(reach)
            for p in preds[n]:
                new &= dom[p]
            new = new | {n} if preds[n] else {n}
            if new != dom[n]:
                dom[n] = new
                changed = True
    return dom, preds


def ir_state_writes(ir, ff):
    out = set()
    if isinstance(ir, OperationWithLValue) and ir.lvalue is not None and not isinstance(ir, (Index, Member)):
        o = ff.origin(ir.lvalue) if isinstance(ir.lvalue, (ReferenceVariable, LocalVariable)) else ir.lvalue
        if isinstance(o, StateVariable):
            out.add(_canon(o))
    if isinstance(ir, InternalCall) and ir.function is not None:
        out |= {_canon(s) for s in ir.function.all_state_variables_written()}
    if isinstance(ir, (InternalCall, LibraryCall)) and ir.function is not None \
            and not getattr(ir.function, "view", False) and not getattr(ir.function, "pure", False):
        params = list(ir.function.parameters)
        for a, p in zip(getattr(ir, "arguments", []) or [], params):
            if getattr(p, "is_storage", False):
                o = a if isinstance(a, StateVariable) else ff.origin(a)
                if isinstance(o, StateVariable):
                    out.add(_canon(o))
    return out


def ir_state_reads(ir, ff):
    out = set()
    for r in ir.read:
        o = r if isinstance(r, StateVariable) else ff.origin(r)
        if o is not None:
            out.add(_canon(o))
    if isinstance(ir, InternalCall) and ir.function is not None:
        out |= {_canon(s) for s in ir.function.all_state_variables_read()}
    return out


def transfer_operands(ir):
    """(recipient, amount) of a direct ETH or token transfer, else None."""
    if isinstance(ir, (Transfer, Send)):
        return ir.destination, ir.call_value
    if isinstance(ir, LowLevelCall) and _fname(ir) == "call" and getattr(ir, "call_value", None) is not None:
        return ir.destination, ir.call_value
    args = list(getattr(ir, "arguments", []) or [])
    table = LIBRARY_TOKEN_ARGS if isinstance(ir, LibraryCall) else (
        TOKEN_ARGS if isinstance(ir, HighLevelCall) else {})
    pos = table.get(_fname(ir))
    if pos and len(args) > max(pos):
        return args[pos[0]], args[pos[1]]
    return None


def caller_owned_transfer(ir, ff, function_writes, check_slices):
    """A transfer that pays the caller an amount tied to the caller's own entry
    of a state ledger that this function updates (e.g. withdraw():
    require(bal[msg.sender] >= a); bal[msg.sender] -= a; msg.sender.transfer(a)).
    Amounts read from, or checked against, the caller's entry qualify."""
    ops = transfer_operands(ir)
    if ops is None:
        return False
    recipient, amount = ops
    if ff.caller_kind(recipient) != "caller":
        return False
    amount_irs = ff.slice_irs(amount)
    ledgers = ff.caller_keyed_ledgers(amount_irs)
    amount_vars = _slice_vars(amount_irs) | ({amount} if _hashable(amount) else set())
    for cond_slice, cond_vars in check_slices:
        if cond_vars & amount_vars:
            ledgers |= ff.caller_keyed_ledgers(cond_slice)
    return any(_canon(m) in function_writes for m in ledgers)


def _slice_vars(irs):
    out = set()
    for ir in irs:
        for v in list(ir.read) + [getattr(ir, "lvalue", None)]:
            if v is not None and _hashable(v) and not isinstance(v, Constant):
                out.add(v)
    return out


def annotate_function(function, cfgnode_to_ids, nodes_by_id):
    """Writes the teacher-only facts for one function into the SDG nodes."""
    ff = FunctionFacts(function)
    function_writes = set()
    for cfg_node, ids in cfgnode_to_ids.items():
        for ir, nid in zip(cfg_node.irs or [], ids):
            meta = nodes_by_id[nid]["meta"]
            w, r = ir_state_writes(ir, ff), ir_state_reads(ir, ff)
            function_writes |= w
            if w:
                meta["state_writes"] = sorted(w)
            if r:
                meta["state_reads"] = sorted(r)

    checks = function_checks(function)

    check_slices = []
    for n in function.nodes:
        for ir in n.irs or []:
            if _is_check_call(ir) and ir.arguments:
                sl = ff.slice_irs(ir.arguments[0])
                check_slices.append((sl, _slice_vars(sl)))

    for cfg_node, ids in cfgnode_to_ids.items():
        for ir, nid in zip(cfg_node.irs or [], ids):
            kinds = ir_sink_kinds(ir)
            if kinds:
                meta = nodes_by_id[nid]["meta"]
                meta["sink_kinds"] = sorted(kinds)
                if kinds & {"eth_transfer", "token_transfer"} and \
                        caller_owned_transfer(ir, ff, function_writes, check_slices):
                    meta["caller_owned"] = True

    dom, preds = dominators(function)
    for check in checks:
        ids = cfgnode_to_ids.get(check["node"], [])
        if check["index"] >= len(ids):
            continue
        cid = ids[check["index"]]
        meta = nodes_by_id[cid]["meta"]
        meta["check_kind"] = check["kind"]
        meta["check_reads"] = check["reads"]
        if check["scope_from"] == "after":
            head, covered = check["node"], list(ids[check["index"] + 1:])
        else:
            head, covered = check["scope_from"], []
            if head is not None and [p for p in preds.get(head, [])] != [check["node"]]:
                continue
        if head is None or head not in dom:
            continue
        for m, ds in dom.items():
            if head in ds and m is not check["node"]:
                covered.extend(cfgnode_to_ids.get(m, []))
        for nid in covered:
            g = nodes_by_id[nid]["meta"].setdefault("guarded_by", [])
            if cid not in g:
                g.append(cid)


def reset_caches():
    _PRED_CACHE.clear()
    _CHECK_CACHE.clear()
    _SINK_CACHE.clear()
