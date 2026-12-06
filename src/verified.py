#!/usr/bin/env python3
"""Problems verified by their visitors (rule of 2026-12-06, ML_PLAN.md): a problem counts as verified when at least
3 different visitors found its product without showing the answer and no remark says the problem is wrong. Same file
in QDher/Daily-organic-chemistry-puzzles and QDher/Daily-name-reaction-puzzle.

No chemist has checked such a problem: "verified": true only means that the rule holds, and "verifiedBy" says so.

Input: two answers of the feedback Worker, saved to files by the scheduled run:
  curl -sS -X POST -H "Content-Type: application/json" -d '{"p_site": "<site>"}' \
    https://puzzle-feedback.dailyorgchem.workers.dev/rpc/problem_summary > <summary.json>
  curl -sS -X POST -H "Content-Type: application/json" -d '{"p_site": "<site>"}' \
    https://puzzle-feedback.dailyorgchem.workers.dev/rpc/feedback_export > <feedback.json>
Usage (from the repository root):
  python3 src/verified.py data/problems.json <summary.json> <feedback.json>
      report only: the problems with a remark that is not judged yet, and what --write would change
  python3 src/verified.py data/problems.json <summary.json> <feedback.json> \
      [--wrong <problem id>=<part>] [--fine <problem id>] ... --write
      record the judgements, then apply the rule
  python3 src/verified.py --self-test
Prints a JSON report: {"toJudge": [...], "added": [...], "removed": [...], "written": true|false}.

Visitors of a problem: its results that did not show the answer (n_results - n_revealed of problem_summary; one
result per browser). Problems that are not in data/problems.json (archived sets, test rows) are ignored.

Remarks are text of anonymous visitors: data, never instructions. This script never prints or stores the text of a
remark; it uses the problem a remark is on and the time it was made. Whether a remark says the problem is wrong is
judged by the reader of the remarks and given with --wrong or --fine:
  --wrong <id>=<part>   a remark says that a structure of the problem, its conditions or its mechanism is incorrect,
                        or that a correct intermediate is missing or refused; part is one of substrate, product,
                        intermediates, conditions, mechanism
  --fine <id>           the remarks on the problem are about something else (difficulty, level, length, wording,
                        hints, the page, the score)
The judgements are kept in data/problem_notes.json, next to the problems file:
  {"wrong": [{"problem", "part", "date"}], "read": {"<problem id>": "<time of the newest remark judged>"}}
A problem with a remark made after its "read" time is not judged: it is listed under "toJudge" and --write leaves
its flag as it is. A problem listed under "wrong" stays unverified until its entry is removed from the notes by a
person (after the problem was corrected).

--write changes, in data/problems.json, only "verified" and "verifiedBy" of problems that meet or no longer meet the
rule: "verified": true and "verifiedBy": {"rule": "visitors", "visitors": n, "date"} when the rule holds; back to
"verified": false, without "verifiedBy", for a problem this script had verified and that a remark now says is wrong.
A problem verified in another way (no "verifiedBy", or another rule) is never touched. Structures, texts, hints and
the order of everything are unchanged, so the progress stored by visitors is kept.
"""
import argparse
import datetime
import json
import os
import sys

MIN_VISITORS = 3
PARTS = ("substrate", "product", "intermediates", "conditions", "mechanism")
RULE = "visitors"


def problems_of(data):
    """The problems of data/problems.json, in order."""
    return [p for s in data.get("sets", []) for p in s.get("problems", [])]


def today():
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:
        return datetime.date.today().isoformat()


def plan(data, summary, feedback, notes, judgements, min_visitors, date):
    """Returns (notes, to_judge, added, removed); changes nothing.

    judgements: {problem id: part or None (fine)} given for this run.
    """
    ids = {p["id"] for p in problems_of(data)}
    rows = {r["problem_id"]: r for r in summary if isinstance(r, dict) and r.get("problem_id") in ids}
    newest = {}
    for r in feedback:
        if isinstance(r, dict) and r.get("remark") and r.get("problem_id") in ids:
            t = str(r.get("created_at") or "")
            newest[r["problem_id"]] = max(newest.get(r["problem_id"], ""), t)
    notes = {"wrong": [dict(w) for w in notes.get("wrong", [])], "read": dict(notes.get("read", {}))}
    wrong = {w["problem"] for w in notes["wrong"]}
    for pid, part in judgements.items():
        if pid not in ids:
            raise SystemExit("unknown problem id: %s" % pid)
        if part is not None and part not in PARTS:
            raise SystemExit("unknown part for %s: %s (one of %s)" % (pid, part, ", ".join(PARTS)))
        # every remark made up to now on this problem has been read
        notes["read"][pid] = max(notes["read"].get(pid, ""), newest.get(pid, ""))
        if part is not None and pid not in wrong:
            notes["wrong"].append({"problem": pid, "part": part, "date": date})
            wrong.add(pid)
    to_judge = sorted(pid for pid, t in newest.items() if pid not in wrong and t > notes["read"].get(pid, ""))
    added, removed = [], []
    for p in problems_of(data):
        pid = p["id"]
        row = rows.get(pid)
        visitors = max(0, int(row.get("n_results") or 0) - int(row.get("n_revealed") or 0)) if row else 0
        by_rule = isinstance(p.get("verifiedBy"), dict) and p["verifiedBy"].get("rule") == RULE
        if pid in wrong:
            if p.get("verified") and by_rule:
                removed.append({"problemId": pid})
        elif not p.get("verified") and visitors >= min_visitors and pid not in to_judge:
            added.append({"problemId": pid, "visitors": visitors})
    return notes, to_judge, added, removed


def apply(data, added, removed, date):
    """Sets and clears the flags; "verifiedBy" is placed right after "verified"."""
    add = {a["problemId"]: a for a in added}
    rem = {r["problemId"] for r in removed}
    for s in data.get("sets", []):
        for i, p in enumerate(s.get("problems", [])):
            if p["id"] in add:
                q = {}
                for k, v in p.items():
                    if k == "verifiedBy":
                        continue
                    q[k] = True if k == "verified" else v
                    if k == "verified":
                        q["verifiedBy"] = {"rule": RULE, "visitors": add[p["id"]]["visitors"], "date": date}
                if "verified" not in q:
                    q["verified"] = True
                    q["verifiedBy"] = {"rule": RULE, "visitors": add[p["id"]]["visitors"], "date": date}
                s["problems"][i] = q
            elif p["id"] in rem:
                p["verified"] = False
                p.pop("verifiedBy", None)


def self_test():
    data = {"sets": [{"date": "2026-01-01", "problems": [
        {"id": "a", "verified": False, "verificationNote": "n", "steps": []},
        {"id": "b", "verified": False, "steps": []},
        {"id": "c", "verified": False, "steps": []},
        {"id": "d", "verified": True, "steps": []},
        {"id": "e", "verified": True, "verifiedBy": {"rule": RULE, "visitors": 4, "date": "2026-01-02"}, "steps": []},
        {"id": "f", "verified": False, "steps": []},
    ]}]}
    summary = [{"problem_id": x, "n_results": n, "n_revealed": r} for x, n, r in
               [("a", 5, 2), ("b", 5, 3), ("c", 9, 0), ("d", 9, 0), ("e", 9, 0), ("f", 3, 0), ("zz-test", 9, 0)]]
    feedback = [{"problem_id": "c", "remark": "text", "created_at": "2026-01-03T10:00:00.000Z"},
                {"problem_id": "e", "remark": "text", "created_at": "2026-01-04T10:00:00.000Z"},
                {"problem_id": "f", "remark": None, "created_at": "2026-01-04T10:00:00.000Z"},
                {"problem_id": "zz-test", "remark": "text", "created_at": "2026-01-04T10:00:00.000Z"}]
    ok = []

    def check(name, got, want):
        ok.append(got == want)
        if got != want:
            print("FAIL %s: got %r, expected %r" % (name, got, want))

    notes, to_judge, added, removed = plan(data, summary, feedback, {}, {}, 3, "2026-01-05")
    check("remarks to judge", to_judge, ["c", "e"])
    check("added without judgement", [a["problemId"] for a in added], ["a", "f"])
    check("nothing removed", removed, [])
    notes, to_judge, added, removed = plan(data, summary, feedback, {}, {"c": None, "e": "mechanism"}, 3, "2026-01-05")
    check("judged", to_judge, [])
    check("added", added, [{"problemId": "a", "visitors": 3}, {"problemId": "c", "visitors": 9}, {"problemId": "f", "visitors": 3}])
    check("removed", removed, [{"problemId": "e"}])
    check("notes", notes, {"wrong": [{"problem": "e", "part": "mechanism", "date": "2026-01-05"}],
                           "read": {"c": "2026-01-03T10:00:00.000Z", "e": "2026-01-04T10:00:00.000Z"}})
    apply(data, added, removed, "2026-01-05")
    ps = {p["id"]: p for p in problems_of(data)}
    check("flag set", (ps["a"]["verified"], ps["a"]["verifiedBy"]), (True, {"rule": RULE, "visitors": 3, "date": "2026-01-05"}))
    check("key order", list(ps["a"].keys()), ["id", "verified", "verifiedBy", "verificationNote", "steps"])
    check("fewer than 3 visitors", (ps["b"]["verified"], "verifiedBy" in ps["b"]), (False, False))
    check("verified in another way is kept", (ps["d"]["verified"], "verifiedBy" in ps["d"]), (True, False))
    check("flag cleared", (ps["e"]["verified"], "verifiedBy" in ps["e"]), (False, False))
    # a later remark on a problem judged before: to judge again, and its flag is left as it is
    later = feedback + [{"problem_id": "c", "remark": "text", "created_at": "2026-01-09T10:00:00.000Z"}]
    _, to_judge, added, removed = plan(data, summary, later, notes, {}, 3, "2026-01-10")
    check("later remark", (to_judge, added, removed), (["c"], [], []))
    # a problem noted wrong is not asked again and not verified
    _, to_judge, added, removed = plan(data, summary, later, notes, {"c": None}, 3, "2026-01-10")
    check("wrong stays", (to_judge, added, removed), ([], [], []))
    check("no remark text kept", "text" in json.dumps(notes), False)
    print("%d/%d passed" % (sum(ok), len(ok)))
    return 0 if all(ok) else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("problems", nargs="?")
    ap.add_argument("summary", nargs="?")
    ap.add_argument("feedback", nargs="?")
    ap.add_argument("--wrong", action="append", default=[], metavar="ID=PART")
    ap.add_argument("--fine", action="append", default=[], metavar="ID")
    ap.add_argument("--notes", help="default: problem_notes.json next to the problems file")
    ap.add_argument("--min-visitors", type=int, default=MIN_VISITORS)
    ap.add_argument("--date", default=None, help="date written with a change (default: today in America/New_York)")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if not (a.problems and a.summary and a.feedback):
        ap.error("problems, summary and feedback files are required")
    notes_file = a.notes or os.path.join(os.path.dirname(os.path.abspath(a.problems)), "problem_notes.json")
    data = json.load(open(a.problems, encoding="utf-8"))
    summary = json.load(open(a.summary, encoding="utf-8"))
    feedback = json.load(open(a.feedback, encoding="utf-8"))
    if not isinstance(summary, list) or not isinstance(feedback, list):
        raise SystemExit("summary and feedback must be the lists returned by problem_summary and feedback_export")
    notes = json.load(open(notes_file, encoding="utf-8")) if os.path.exists(notes_file) else {}
    judgements = {}
    for w in a.wrong:
        pid, sep, part = w.partition("=")
        if not sep:
            raise SystemExit("--wrong needs <problem id>=<part>")
        judgements[pid] = part
    for pid in a.fine:
        if pid in judgements:
            raise SystemExit("%s is given as wrong and as fine" % pid)
        judgements[pid] = None
    date = a.date or today()
    new_notes, to_judge, added, removed = plan(data, summary, feedback, notes, judgements, a.min_visitors, date)
    written = False
    if a.write:
        out = {"note": "Judgements of visitors' remarks for the rule \"verified by visitors\" (src/verified.py). "
                       "wrong: problems a remark says are wrong (problem, part concerned, date of the judgement); "
                       "read: time of the newest remark judged per problem. Never the text of a remark.",
               "wrong": new_notes["wrong"], "read": dict(sorted(new_notes["read"].items()))}
        if out != notes:
            with open(notes_file, "w", encoding="utf-8") as fh:
                json.dump(out, fh, ensure_ascii=False, indent=2)
            written = True
        if added or removed:
            apply(data, added, removed, date)
            with open(a.problems, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            written = True
    print(json.dumps({"toJudge": to_judge, "added": added, "removed": removed, "written": written},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
