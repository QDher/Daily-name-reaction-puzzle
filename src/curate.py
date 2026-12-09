"""Curation tool: atom hints and difficulty score for each problem in problems.json.

For each problem, the mechanism path is substrate -> intermediates (first form of each,
in order) -> product. Consecutive structures are aligned by maximum common substructure
(elements must match; repeated on the unmatched remainder, so a rearrangement that
splits the common substructure is still aligned). Three settings are tried for the first
fragment (any bond order; ring bonds only to ring bonds; exact bond order) and the
alignment with the fewest bond changes is kept (minimum chemical distance). Every atom keeps an
identity along the path:
  ("S", i)     atom i of the substrate SMILES (same index as in RDKit.js)
  ("R", k, j)  atom j of the k-th reagent that has a SMILES
  ("X", t, n)  heavy atom entering at transition t from a species without SMILES (e.g. water)
A bond is "made/broken" when a heavy-atom bond appears or disappears between two identities
(sigma change); a change of bond order between the same atoms is a pi change. H atoms are
not tracked. A reagent's own bonds count as pre-existing; a bond between two atoms that
both leave (e.g. inside Ph3PO) is not counted as broken.

Hints (up to 5 per question): atoms with a sigma bond made or broken between the substrate (with the
reagents) and the product, in the order in which the mechanism first changes them, substrate atoms
first; an evenly spread subset when there are more. Two atoms joined by a double or triple bond are
never both hinted (only the C or the O of a carbonyl, one C of an alkene or alkyne). Only when
fewer than the minimum (2) exist are atoms changed in single mechanistic steps added.

Intermediate hints ("hint" of each intermediate, shown on the page for a found intermediate, +1 to the score each):
atom indices of the intermediate's first form with a sigma bond made or broken in the next transition (to the next
intermediate or the product); pi changes only when there is none; atoms with most changes first, never both atoms of
a double or triple bond, at most 3. No "hint" when the next transition changes no heavy-atom bond of the intermediate.

Layouts ("layouts" of a problem: {SMILES: [[x, y], ...]}, used by the page to draw the structure): written only for a
structure (substrate, product, first form of an intermediate, reagent) whose default RDKit 2D layout has crossing bonds
or two non-bonded atoms closer than 0.4 bond length; among CoordGen and the default and CoordGen layouts of 80 renumberings
of the atoms, the layout without atoms closer than 0.3 bond length if any, then with the fewest crossings, then the
largest gap (gaps above 0.6 bond length count as equal), in the atom order of the SMILES.

Difficulty score = 2 x (steps - 1) + intermediates + 0.5 x sigma bond events.

Usage: python3 curate.py [problems.json] [--write]
"""
import json
import sys
from rdkit import Chem, RDLogger
from rdkit.Chem import rdFMCS
from rdkit.Chem import rdDepictor
import itertools
import math
import random

RDLogger.DisableLog("rdApp.*")



def mol(smi):
    m = Chem.MolFromSmiles(smi)
    if m is None:
        raise ValueError("bad SMILES " + smi)
    return m


def bond_table(m, labels):
    """{frozenset(labelA, labelB): bond order} for heavy-atom bonds."""
    t = {}
    for b in m.GetBonds():
        a, c = b.GetBeginAtomIdx(), b.GetEndAtomIdx()
        t[frozenset((labels[a], labels[c]))] = b.GetBondTypeAsDouble()
    return t


def mcs_maps(a, b, bond_any=True, ring_only=False, timeout=20):
    """All atom maps a->b for one maximum common substructure."""
    p = rdFMCS.MCSParameters()
    p.AtomTyper = rdFMCS.AtomCompare.CompareElements
    p.BondTyper = rdFMCS.BondCompare.CompareAny if bond_any else rdFMCS.BondCompare.CompareOrder
    p.BondCompareParameters.RingMatchesRingOnly = ring_only
    p.BondCompareParameters.CompleteRingsOnly = False
    p.AtomCompareParameters.MatchValences = False
    p.AtomCompareParameters.RingMatchesRingOnly = ring_only
    p.Timeout = timeout
    r = rdFMCS.FindMCS([a, b], p)
    if not r.smartsString:
        return []
    q = Chem.MolFromSmarts(r.smartsString)
    mas = a.GetSubstructMatches(q, uniquify=False, maxMatches=300, useChirality=False)
    mbs = b.GetSubstructMatches(q, uniquify=False, maxMatches=300, useChirality=False)
    seen, out = set(), []
    for ma in mas:  # both sides: the query can embed in more than one way in either molecule
        for mb in mbs:
            key = frozenset(zip(ma, mb))
            if key not in seen:
                seen.add(key)
                out.append(dict(zip(ma, mb)))
    return out


def fragment(m, atoms):
    """Sub-molecule made of the given atoms; returns (mol, new -> old index map)."""
    rw = Chem.RWMol(m)
    keep = sorted(atoms)
    for i in sorted(set(range(m.GetNumAtoms())) - set(keep), reverse=True):
        rw.RemoveAtom(i)
    f = rw.GetMol()
    f.UpdatePropertyCache(strict=False)
    return f, {n: o for n, o in enumerate(keep)}


def bond_cost(curr, lab, prev_t):
    """2 x sigma changes + pi changes between curr (atoms labelled in lab) and prev_t.
    Bonds from a placed atom to an atom not placed count as made/broken."""
    cost, seen = 0, set()
    for b in curr.GetBonds():
        x, y = b.GetBeginAtomIdx(), b.GetEndAtomIdx()
        if x in lab and y in lab:
            k = frozenset((lab[x], lab[y]))
            seen.add(k)
            if k not in prev_t:
                cost += 2
            elif prev_t[k] != b.GetBondTypeAsDouble():
                cost += 1
        elif x in lab or y in lab:
            cost += 2
    placed = set(lab.values())
    for k in prev_t:
        if k not in seen and k & placed:
            cost += 2
    return cost


def map_cost(curr, lab, prev_t, prev_h):
    """Cost of a mapping, lower is better: (bond changes as in bond_cost, atoms with a bond changed,
    hydrogens moved). The second and third terms only break ties: in a symmetric ring two mappings can
    have the same bond changes (e.g. cyclohexene -> ozonide: the C=C may be mapped onto the carbons that
    gain the O bonds, or onto two other carbons); the mapping that changes fewer atoms and moves fewer
    hydrogens is the chemical one."""
    changed = set()
    for b in curr.GetBonds():
        x, y = b.GetBeginAtomIdx(), b.GetEndAtomIdx()
        if x in lab and y in lab:
            k = frozenset((lab[x], lab[y]))
            if k not in prev_t or prev_t[k] != b.GetBondTypeAsDouble():
                changed |= k
        elif x in lab or y in lab:
            changed.add(lab[x] if x in lab else lab[y])
    placed = set(lab.values())
    seen = {frozenset((lab[b.GetBeginAtomIdx()], lab[b.GetEndAtomIdx()])) for b in curr.GetBonds()
            if b.GetBeginAtomIdx() in lab and b.GetEndAtomIdx() in lab}
    for k in prev_t:
        if k not in seen and k & placed:
            changed |= k & placed
    moved_h = sum(abs(curr.GetAtomWithIdx(j).GetTotalNumHs() - prev_h.get(l, 0)) for j, l in lab.items())
    return bond_cost(curr, lab, prev_t), len(changed), moved_h


def h_by_label(m, labels):
    return {labels[a.GetIdx()]: a.GetTotalNumHs() for a in m.GetAtoms()}


FIRST_PASS = [dict(bond_any=True, ring_only=False),
              dict(bond_any=True, ring_only=True),
              dict(bond_any=False, ring_only=False)]


def map_pieces(prev, prev_labels, curr, prev_t, first, min_size=2):
    """Greedy multi-fragment MCS: curr atom index -> label carried over from prev."""
    lab = {}
    prev_h = h_by_label(prev, prev_labels)
    left_p = set(range(prev.GetNumAtoms()))
    left_c = set(range(curr.GetNumAtoms()))
    opts = first
    while left_p and left_c:
        fp, back_p = fragment(prev, left_p)
        fc, back_c = fragment(curr, left_c)
        best, best_cost = None, None
        for mp in mcs_maps(fp, fc, **opts):
            if len(mp) < min_size:
                break
            trial = dict(lab)
            trial.update({back_c[j]: prev_labels[back_p[i]] for i, j in mp.items()})
            c = map_cost(curr, trial, prev_t, prev_h)
            if best_cost is None or c < best_cost:
                best, best_cost = mp, c
        opts = FIRST_PASS[0]
        if not best:
            if lab:
                break
            continue
        for i, j in best.items():
            lab[back_c[j]] = prev_labels[back_p[i]]
            left_p.discard(back_p[i])
            left_c.discard(back_c[j])
    return lab


def best_pieces(prev, prev_labels, curr, prev_t):
    """Mapping with the fewest bond changes over several first-pass MCS settings."""
    best, best_cost = {}, None
    prev_h = h_by_label(prev, prev_labels)
    for first in FIRST_PASS:
        lab = map_pieces(prev, prev_labels, curr, prev_t, first)
        c = map_cost(curr, lab, prev_t, prev_h)
        if best_cost is None or c < best_cost:
            best, best_cost = lab, c
    return best


def label_structures(problem):
    sub = mol(problem["substrate"]["smiles"])
    reagents = []
    for st in problem["steps"]:
        for r in st["reagents"]:
            if r.get("smiles"):
                reagents.append((len(reagents), st["n"], r["text"], mol(r["smiles"])))
    path = [("substrate", sub, 0)]
    for st in problem["steps"]:
        for k, it in enumerate(st["intermediates"]):
            path.append((f"step {st['n']} int {k + 1}", mol(it["forms"][0]), st["n"]))
    path.append(("product", mol(problem["product"]["smiles"]), problem["steps"][-1]["n"]))

    labels = [[("S", i) for i in range(sub.GetNumAtoms())]]
    for t in range(1, len(path)):
        prev, curr, step_n = path[t - 1][1], path[t][1], path[t][2]
        prev_t = bond_table(prev, labels[t - 1])
        lab = best_pieces(prev, labels[t - 1], curr, prev_t)
        # atoms new in this structure: reagents of steps up to this one, largest overlap first;
        # on a tie, a reagent with no atom in this structure, then one not seen earlier in the
        # path (a second equivalent, or a reagent that resembles one already incorporated)
        pool = [r for r in reagents if r[1] <= step_n]
        seen_r = {l[1] for labs in labels for l in labs if l[0] == "R"}
        while True:
            free = [j for j in range(curr.GetNumAtoms()) if j not in lab]
            if not free:
                break
            frag, back = fragment(curr, free)
            present_r = {l[1] for l in lab.values() if l[0] == "R"}
            best, best_key = None, None
            for ri, _, _, rm in pool:
                for m2 in mcs_maps(rm, frag)[:1]:
                    ok = len(m2) >= 2 or rm.GetNumAtoms() == 1
                    key = (len(m2), ri not in present_r, ri not in seen_r)
                    if ok and (best is None or key > best_key):
                        best, best_key = (ri, m2), key
            if not best:
                break
            ri, m2 = best
            for rj, fj in m2.items():
                lab[back[fj]] = ("R", ri, rj)
        free = [j for j in range(curr.GetNumAtoms()) if j not in lab]
        for n, j in enumerate(free):
            lab[j] = ("X", t, n)
        labels.append([lab[j] for j in range(curr.GetNumAtoms())])
    return sub, reagents, path, labels


def transitions(path, labels, reagents):
    out = []
    seen = set(labels[0])
    for t in range(1, len(path)):
        a = bond_table(path[t - 1][1], labels[t - 1])
        b = bond_table(path[t][1], labels[t])
        present = set(labels[t])
        entering = present - seen
        for ri, _, _, rm in reagents:  # a reagent's own bonds exist before it enters
            for bd in rm.GetBonds():
                k = frozenset((("R", ri, bd.GetBeginAtomIdx()), ("R", ri, bd.GetEndAtomIdx())))
                if k not in a and k & entering:
                    a[k] = bd.GetBondTypeAsDouble()
        seen |= present
        made = [k for k in b if k not in a]
        broken = [k for k in a if k not in b and k & present]
        order = [k for k in b if k in a and a[k] != b[k]]
        sigma, pi = {}, {}
        for k in made + broken:
            for l in k:
                sigma[l] = sigma.get(l, 0) + 1
        for k in order:
            for l in k:
                pi[l] = pi.get(l, 0) + 1
        out.append({"name": path[t][0], "made": made, "broken": broken, "order": order,
                    "sigma": sigma, "pi": pi})
    return out


N_HINTS = 5


def overall_sigma_atoms(path, labels, reagents):
    """Atoms with a bond made or broken between the substrate (plus the reagents, whose own bonds
    count as pre-existing) and the product. Intermediates are ignored: an atom that is bonded to a
    fragment and released again before the product is not included."""
    a = bond_table(path[0][1], labels[0])
    for ri, _, _, rm in reagents:
        for bd in rm.GetBonds():
            a.setdefault(frozenset((("R", ri, bd.GetBeginAtomIdx()), ("R", ri, bd.GetEndAtomIdx()))),
                         bd.GetBondTypeAsDouble())
    b = bond_table(path[-1][1], labels[-1])
    present = set(labels[-1])
    out = set()
    for k in [k for k in b if k not in a] + [k for k in a if k not in b and k & present]:
        out |= set(k)
    return out


MIN_HINTS = 2


def pick_hints(trans, n_hints, overall, sub, reagents, n_min=MIN_HINTS):
    """Hint atoms: atoms with a bond made or broken between substrate and product (overall), in the
    order in which the mechanism first changes them, substrate atoms first; an evenly spread subset
    when there are more than n_hints. Two atoms joined by a double or triple bond in the drawn
    molecule are never both hinted (only the C or the O of a carbonyl, one C of an alkene/alkyne).
    Only if fewer than n_min such atoms exist, atoms changed in single mechanistic steps are added."""
    first = {}
    for t, tr in enumerate(trans):
        for l in list(tr["sigma"]) + list(tr["pi"]):
            first.setdefault(l, t)

    def multiple_bond(l, m):
        if l[0] == "S" and m[0] == "S":
            bd = sub.GetBondBetweenAtoms(l[1], m[1])
        elif l[0] == "R" and m[0] == "R" and l[1] == m[1]:
            bd = reagents[l[1]][3].GetBondBetweenAtoms(l[2], m[2])
        else:
            return False
        return bd is not None and bd.GetBondTypeAsDouble() >= 2

    def allowed(l, chosen):
        return l[0] != "X" and l not in chosen and not any(multiple_bond(l, m) for m in chosen)

    order = lambda l: (first.get(l, len(trans)), 0 if l[0] == "S" else 1, str(l))
    cands = []
    for l in sorted(overall, key=order):
        if allowed(l, cands):
            cands.append(l)
    if len(cands) > n_hints:  # spread evenly over the mechanism, first and last included
        idx = sorted({round(k * (len(cands) - 1) / (n_hints - 1)) for k in range(n_hints)}) if n_hints > 1 else [0]
        cands = [cands[i] for i in idx]
    if len(cands) < n_min:  # too few overall changes: add atoms changed in single steps
        def rank(l, tr):
            return (0 if l[0] == "S" else 1, -(tr["sigma"].get(l, 0) + tr["pi"].get(l, 0)), str(l))
        for key in ("sigma", "pi"):
            for tr in trans:
                for l in sorted(tr[key], key=lambda l: rank(l, tr)):
                    if len(cands) < n_min and allowed(l, cands):
                        cands.append(l)
    cands.sort(key=order)
    return [(min(first.get(l, 0), len(trans) - 1), l) for l in cands]


MAX_NEXT_ATOMS = 3


def next_atoms(path, labels, trans, n_max=MAX_NEXT_ATOMS):
    """For each intermediate (path order), the atoms of its first form (RDKit index) that change in the next
    transition: sigma changes, or pi changes when there is none; most changes first, never both atoms of a double
    or triple bond, at most n_max, returned in index order."""
    out = []
    for t in range(1, len(path) - 1):
        m, tr = path[t][1], trans[t]
        idx = {l: j for j, l in enumerate(labels[t])}
        key = "sigma" if any(l in idx for l in tr["sigma"]) else "pi"
        cands = sorted((j for l, j in idx.items() if l in tr[key]), key=lambda j: (-tr[key][labels[t][j]], j))
        chosen = []
        for j in cands:
            multiple = any((b := m.GetBondBetweenAtoms(j, c)) is not None and b.GetBondTypeAsDouble() >= 2 for c in chosen)
            if len(chosen) < n_max and not multiple:
                chosen.append(j)
        out.append(sorted(chosen))
    return out



LAYOUT_TRIES = 80
MIN_GAP = 0.4      # a default layout with non-bonded atoms closer than this (in bond lengths) is replaced
MIN_ACCEPT = 0.3   # a replacement may not have atoms closer than this, unless no layout avoids it


def _crossings(m):
    c = m.GetConformer()
    pos = [(c.GetAtomPosition(i).x, c.GetAtomPosition(i).y) for i in range(m.GetNumAtoms())]
    bonds = [(b.GetBeginAtomIdx(), b.GetEndAtomIdx()) for b in m.GetBonds()]
    ccw = lambda A, B, C: (C[1] - A[1]) * (B[0] - A[0]) - (B[1] - A[1]) * (C[0] - A[0])
    n = 0
    for (a, b), (c2, d) in itertools.combinations(bonds, 2):
        if len({a, b, c2, d}) < 4:
            continue
        A, B, C, D = pos[a], pos[b], pos[c2], pos[d]
        if (ccw(A, C, D) > 0) != (ccw(B, C, D) > 0) and (ccw(A, B, C) > 0) != (ccw(A, B, D) > 0):
            n += 1
    return n


def _gap(m):
    if m.GetNumBonds() == 0:
        return 9.0
    c = m.GetConformer()
    pos = [(c.GetAtomPosition(i).x, c.GetAtomPosition(i).y) for i in range(m.GetNumAtoms())]
    bonded = {frozenset((b.GetBeginAtomIdx(), b.GetEndAtomIdx())) for b in m.GetBonds()}
    bl = sum(math.dist(pos[b.GetBeginAtomIdx()], pos[b.GetEndAtomIdx()]) for b in m.GetBonds()) / m.GetNumBonds()
    return min((math.dist(pos[i], pos[j]) / bl for i, j in itertools.combinations(range(m.GetNumAtoms()), 2)
                if frozenset((i, j)) not in bonded), default=9.0)


def _quality(m):
    g = _gap(m)
    return (g < MIN_ACCEPT, _crossings(m), -min(g, 0.6))


def best_layout(smi):
    """2D coordinates [[x, y], ...] in the atom order of smi when the default RDKit layout is poor (crossing bonds or
    overlapping atoms) and a better one is found; otherwise None."""
    m = Chem.MolFromSmiles(smi)
    if m is None or m.GetNumAtoms() < 4:
        return None
    try:
        rdDepictor.SetPreferCoordGen(False)
        rdDepictor.Compute2DCoords(m)
        base = _quality(m)
        if base[1] == 0 and _gap(m) >= MIN_GAP:
            return None
        best, best_q = None, base
        orders = [list(range(m.GetNumAtoms()))]
        for seed in range(LAYOUT_TRIES):
            o = list(range(m.GetNumAtoms()))
            random.Random(seed).shuffle(o)
            orders.append(o)
        for o in orders:
            mm = Chem.RenumberAtoms(m, o)   # atom i of mm is atom o[i] of m
            for cg in (False, True):
                rdDepictor.SetPreferCoordGen(cg)
                rdDepictor.Compute2DCoords(mm)
                q = _quality(mm)
                if q < best_q:
                    c = mm.GetConformer()
                    xy = [None] * m.GetNumAtoms()
                    for i, old in enumerate(o):
                        xy[old] = [round(c.GetAtomPosition(i).x, 3), round(c.GetAtomPosition(i).y, 3)]
                    best, best_q = xy, q
                if best_q == (False, 0, -0.6):
                    return best
        return best
    finally:
        rdDepictor.SetPreferCoordGen(False)


def problem_layouts(problem):
    smis = [problem["substrate"]["smiles"], problem["product"]["smiles"]]
    for st in problem["steps"]:
        smis += [it["forms"][0] for it in st["intermediates"]] + [r["smiles"] for r in st["reagents"] if r.get("smiles")]
    out = {}
    for s in dict.fromkeys(smis):
        xy = best_layout(s)
        if xy:
            out[s] = xy
    return out


def describe(l, sub, reagents):
    if l[0] == "S":
        return f"substrate atom {l[1]} ({sub.GetAtomWithIdx(l[1]).GetSymbol()})"
    if l[0] == "R":
        rm = reagents[l[1]]
        return f"reagent '{rm[2]}' atom {l[2]} ({rm[3].GetAtomWithIdx(l[2]).GetSymbol()})"
    return f"new atom {l}"


def curate(problem):
    sub, reagents, path, labels = label_structures(problem)
    trans = transitions(path, labels, reagents)
    hints = pick_hints(trans, N_HINTS, overall_sigma_atoms(path, labels, reagents), sub, reagents)
    sigma_events = sum(len(tr["made"]) + len(tr["broken"]) for tr in trans)
    n_int = sum(len(s["intermediates"]) for s in problem["steps"])
    score = 2 * (len(problem["steps"]) - 1) + n_int + 0.5 * sigma_events
    hint_json = []
    for t, l in hints:
        h = {"transition": trans[t]["name"]}
        if l[0] == "S":
            h.update({"mol": "substrate", "atom": l[1]})
        else:
            h.update({"mol": "reagent", "step": reagents[l[1]][1], "reagent": reagents[l[1]][2],
                      "atom": l[2]})
        hint_json.append(h)
    fmt = lambda ks: [" - ".join(sorted(describe(l, sub, reagents) for l in k)) for k in ks]
    report = {
        "transitions": [(tr["name"], fmt(tr["made"]), fmt(tr["broken"]), fmt(tr["order"]))
                        for tr in trans],
        "hints": [f"{trans[t]['name']} -> {describe(l, sub, reagents)}" for t, l in hints],
        "difficulty": {"steps": len(problem["steps"]), "intermediates": n_int,
                       "sigmaBondEvents": sigma_events, "score": score},
    }
    report["next"] = next_atoms(path, labels, trans)
    return hint_json, report


def main():
    path = next((a for a in sys.argv[1:] if not a.startswith("--")), "problems.json")
    data = json.load(open(path, encoding="utf-8"))
    for day in data["sets"]:
        for p in day["problems"]:
            hints, rep = curate(p)
            p["hints"] = hints
            lay = problem_layouts(p)
            if lay:
                p["layouts"] = lay
            else:
                p.pop("layouts", None)
            nxt = iter(rep["next"])
            for st in p["steps"]:
                for it in st["intermediates"]:
                    a = next(nxt)
                    if a:
                        it["hint"] = a
                    else:
                        it.pop("hint", None)
            p["difficulty"] = rep["difficulty"]
            print(f"\n== {day['date']} {p['id']}  score {rep['difficulty']['score']}")
            for name, made, broken, order in rep["transitions"]:
                print(f"   -> {name}")
                for x in made:
                    print(f"        made   {x}")
                for x in broken:
                    print(f"        broken {x}")
                for x in order:
                    print(f"        order  {x}")
            for h in rep["hints"]:
                print("   HINT", h)
    if "--write" in sys.argv:
        json.dump(data, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        print("\nwritten", path)


if __name__ == "__main__":
    main()
