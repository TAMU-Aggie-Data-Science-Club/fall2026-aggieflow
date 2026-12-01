"""Run the whole agent on every eval task in LangSmith, grade each run, and summarize (#73).

    uv run python eval/run_eval.py --mode keyword --repetitions 3
    uv run python eval/run_eval.py --questions eval/questions/anex-rushilsagar.jsonl --repetitions 1
    uv run python eval/run_eval.py --no-upload --no-judges     # no LangSmith key, code graders only

1. Syncs eval/questions/*.jsonl to the LangSmith dataset "aggieflow-questions": new question
   ids are added, and an edited question's example is updated to match its line.
2. Runs agent.run.answer() on each task --repetitions times with client.evaluate().
3. Grades every run (one evaluator, so each LLM judge runs once per run):
   - code graders, 1 or 0:
     cited_page        an answerable task cites its source_url (or an also_accept page)
     not_sure_correct  a NOT_SURE task declines (links to related pages are fine): it says "not sure"
                       or opens by declining (agent.checks.declines), or, with judges on, the declines
                       judge says it states no facts ("I can't write essays"; the agent words its own
                       declines since #156). On a task tagged greeting ("hey!", "thanks"), a reply
                       that looked nothing up, cites nothing and states no facts counts too
     tool_match        it called tools only from the task's "tools" (and none if that's []).
                       Recorded, never fails a task: an extra tool call can still give a right answer.
                       ask_user isn't a tool here; asked_right grades it.
     asked_right       ask tasks only (#129): it asked (ask_user) exactly when "ask" says to, and
                       with "options", each expected word is in one of the options it gave
     numbers_match     grade tasks only: every number the answer states matches the reference or
                       the passages it retrieved (GPA to 2 decimals, % within 1 point, counts within
                       1%), and it names the reference's first professor. Short answers pass;
                       wrong or made-up numbers fail.
   - LLM judges from eval/judges.py: correctness (skipped on grade tasks, where numbers_match
     grades the answer instead, unless the task also expects ratings), relevance, groundedness,
     retrieval_relevance
   - path metrics, numbers that never fail a task: rounds, tool_call_count, redundant_calls,
     tool_error_rate, hit_round_limit, recovered (recovery tasks)
   - run metrics, also never failing a task: latency_s (the attempt that succeeded, without
     rate-limit waits), fell_back (a vector or hybrid search fell back to keyword),
     wrongly_not_sure (an answerable task said "not sure"), answered_out_of_scope (a NOT_SURE
     task answered anyway), over_asked / under_asked (asked when "ask" is false / didn't
     when it's true)
   - passed: the run passes when every outcome grader that applies passes: cited_page or
     not_sure_correct, and numbers_match or correctness (both on tasks that expect grades
     and ratings), and asked_right on ask tasks. A judge's "unknown" doesn't count.

An ask task with a "reply" runs in a thread: when the agent asks, the reply is sent as the
student's answer, and the final answer is what cited_page, correctness and the rest grade.
4. Prints pass@1 with a 95% CI (bootstrap over questions) and pass^k (passed all k runs) by
   source, set and tag, plus latency p50/p95, fallbacks and refusal errors.
5. Writes one JSON line per run to --out (default eval/results/<experiment>.jsonl).
   eval/summarize.py merges several such files into one summary, and eval/compare.py compares
   two experiments question by question.

known-gap tasks are skipped; --search-only keeps only tasks that expect a search_* tool; --ids
keeps only the ids listed in a file (one per line, # comments allowed), e.g. eval/sample-40.txt. Needs GOOGLE_API_KEY (agent), GROQ_API_KEY (judges) and MONGODB_URI (for Atlas), and LANGSMITH_API_KEY
unless --no-upload. Experiments are named <area>-<mode>-<commit>, e.g. agent-keyword-284cec7.
"""

import argparse
import json
import os
import re
import sys
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "eval")]  # agent/, and score.py, judges.py, calibrate.py

import score  # noqa: E402

DATASET = "aggieflow-questions"
MODES = ("keyword", "vector", "hybrid")
GRADE_TOOLS = {"get_course_grades", "get_professor_grades"}
NOT_SURE = score.NOT_SURE
ASK = "ask_user"
GREETING = "greeting"  # tag: a greeting or thanks, where a reply without lookups is right
RESULTS = ROOT / "eval" / "results"
BOOTSTRAP = 2000  # resamples for the 95% CIs


# --- tasks and the dataset ----------------------------------------------------

def source_of(path: Path) -> str:
    """'student-rules-rushilsagar.jsonl' -> 'student-rules'; 'extra-krishjayanth.jsonl' -> 'extra'."""
    for prefix in score.DEFAULT_TOOLS:
        if path.name.startswith(prefix):
            return prefix
    return path.stem.split("-")[0]


def load_tasks(path: Path = score.QUESTIONS) -> list[dict]:
    tasks = []
    for file in score.question_files(path):
        for q in score.load_questions(file):
            if not score.is_known_gap(q):
                tasks.append({**q, "source": source_of(file)})
    return tasks


def read_ids(path: Path) -> list[str]:
    """Question ids from a file: one per line; blank lines and # comments are ignored."""
    lines = (line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines())
    return [line for line in lines if line]


def is_search_task(task: dict) -> bool:
    """Search mode only changes tasks whose expected tools include a search_* tool."""
    return any(t.startswith("search_") for t in task.get("tools") or [])


def example_fields(task: dict) -> dict:
    return {
        # history only when set, so single-turn examples already in LangSmith stay unchanged
        "inputs": {"question": task["question"], **({"history": task["history"]} if task.get("history") else {}),
                   **({"reply": task["reply"]} if task.get("reply") else {})},
        "outputs": {"answer": task["answer"], "source_url": task["source_url"],
                    "also_accept": task.get("also_accept") or []},
        "metadata": {"id": task["id"], "source": task["source"], "tools": task.get("tools"),
                     "set": task.get("set"), "tags": task.get("tags", []),
                     **{k: task[k] for k in ("ask", "options") if k in task}},
    }


def is_stale(example, fields: dict) -> bool:
    """The example differs from its question line (ignoring keys LangSmith adds to metadata)."""
    meta = {k: example.metadata.get(k) for k in fields["metadata"]}
    return (example.inputs != fields["inputs"] or example.outputs != fields["outputs"]
            or meta != fields["metadata"])


def sync_dataset(client, tasks: list[dict]) -> list:
    """Add tasks whose id isn't in the dataset yet and update examples whose question line changed,
    so a fixed answer or source_url is what gets graded. Returns the examples for these tasks."""
    if not client.has_dataset(dataset_name=DATASET):
        client.create_dataset(DATASET, description="AggieFlow eval questions (eval/questions/*.jsonl)")
    existing = {e.metadata.get("id"): e for e in client.list_examples(dataset_name=DATASET)}
    new = [t for t in tasks if t["id"] not in existing]
    if new:
        client.create_examples(dataset_name=DATASET, examples=[example_fields(t) for t in new])
    changed = 0
    for t in tasks:
        example, fields = existing.get(t["id"]), example_fields(t)
        if example is not None and is_stale(example, fields):
            client.update_example(example.id, **fields)
            changed += 1
    print(f"dataset {DATASET}: {len(new)} new, {changed} updated, {len(existing)} already there")
    by_id = {e.metadata.get("id"): e for e in client.list_examples(dataset_name=DATASET)}
    return [by_id[t["id"]] for t in tasks if t["id"] in by_id]


def local_examples(tasks: list[dict]) -> list:
    """The same examples, in memory, for --no-upload runs (no LangSmith account needed)."""
    from langsmith import schemas

    dataset_id = uuid.uuid5(uuid.NAMESPACE_URL, DATASET)
    now = datetime.now(timezone.utc)
    return [schemas.Example(id=uuid.uuid5(dataset_id, t["id"]), dataset_id=dataset_id,
                            created_at=now, **example_fields(t)) for t in tasks]


# --- retries ---------------------------------------------------------------------

DAILY_LIMIT = "DAILY TOKEN LIMIT"  # printed when a Groq key runs out for the day


def with_retry(fn, *args, tries=8, wait=15, sleep=None, **kwargs):
    """Call fn, waiting out per-minute rate limits and connection blips. A daily token limit
    isn't waited out (it lasts hours): it's raised at once, after printing DAILY_LIMIT."""
    import time

    from calibrate import RETRY

    for attempt in range(tries):
        try:
            return fn(*args, **kwargs)
        except Exception as err:
            if "tokens per day" in str(err):
                print(f"{DAILY_LIMIT}: {type(err).__name__}", file=sys.stderr, flush=True)
                raise
            if type(err).__name__ not in RETRY or attempt == tries - 1:
                raise
            print(f"  {type(err).__name__}, waiting {wait}s", file=sys.stderr, flush=True)
            (sleep or time.sleep)(wait)


# --- code graders ---------------------------------------------------------------

_NUMBER = re.compile(r"(?<![\w.])(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(\s?%|\s?percent)?", re.IGNORECASE)
_PROFESSOR = re.compile(r"\b([A-Z]{2,}(?:[-'][A-Z]+)?) [A-Z]{1,2}\b(?![a-z\d])")
_RANGE = re.compile(r"\s*(?:[-–—]|to)\s*")  # what joins the two ends of "92–93%"
_URL = re.compile(r"https?://\S+")
_LIST_MARKER = re.compile(r"^\s*\d+[.)]\s", re.MULTILINE)  # "1. Martinez": a list item, not a claim


def numbers_in(text: str) -> list[tuple[str, float]]:
    """[(kind, value)] for every number: kind is "percent", "gpa" (a decimal up to 4.5) or "count".
    In a range like "92–93%" or "92 to 93 percent" both ends are percents."""
    found = []
    matches = list(_NUMBER.finditer(text))
    for m, after in zip(matches, matches[1:] + [None]):
        whole, decimal, percent = m.group(1), m.group(2), m.group(3)
        value = float(whole.replace(",", "") + (decimal or ""))
        if not percent and after and after.group(3) and _RANGE.fullmatch(text, m.end(), after.start()):
            percent = after.group(3)
        kind = "percent" if percent else "gpa" if decimal and value <= 4.5 else "count"
        found.append((kind, value))
    return found


def claims(answer: str) -> str:
    """The answer without its Sources list, links and list numbering, which aren't claims."""
    return _LIST_MARKER.sub(" ", _URL.sub(" ", answer.split("\nSources:")[0]))


def _number_matches(kind: str, value: float, known) -> bool:
    for other_kind, other in known:
        if kind == "percent" and other_kind == "percent" and abs(other - value) <= 1:
            return True
        if kind == "gpa" and other_kind in ("gpa", "count") and round(other, 2) == round(value, 2):
            return True
        if kind == "count" and other_kind == "count" and abs(other - value) <= 0.01 * value:
            return True
    return False


def numbers_match(answer: str, reference: str, documents: list[dict] = ()) -> tuple[int | None, str]:
    """Every number the answer states must match one in the reference or in the passages
    the agent retrieved (GPA to 2 decimals, % within 1 point, counts within 1%), and the
    answer must name the reference's first professor, if it names one. A short answer that
    leaves out context passes; a wrong or made-up number fails."""
    text = claims(answer)
    stated = numbers_in(text)
    known = numbers_in(reference) + [n for d in documents for n in numbers_in(d.get("text", ""))]
    first_professor = next((m.group(1) for m in _PROFESSOR.finditer(reference)), None)
    if not stated and not first_professor:
        return (0, "the answer states no numbers") if numbers_in(reference) else (None, "nothing to check")
    problems = [f"{v:g}{'%' if k == 'percent' else ''} not in the reference or passages"
                for k, v in stated if not _number_matches(k, v, known)]
    if first_professor and first_professor.lower() not in text.lower():
        problems.append(f"doesn't name {first_professor}")
    if problems:
        return 0, "; ".join(problems)
    return 1, f"all {len(stated)} numbers check out{' and it names ' + first_professor if first_professor else ''}"


def asked_right(meta: dict, asked: dict | None) -> tuple[int | None, str]:
    """1 when the agent asked exactly when the task's "ask" says to, and, with "options",
    each expected word is in one of the options it gave (case doesn't matter)."""
    if "ask" not in meta:
        return None, "not an ask task"
    if not meta["ask"]:
        return (0, f"asked {asked['prompt']!r}") if asked else (1, "answered without asking")
    if not asked:
        return 0, "answered without asking"
    given = " | ".join(asked.get("options") or []).lower()
    missing = [w for w in meta.get("options") or [] if w.lower() not in given]
    if missing:
        return 0, f"options {asked.get('options')} miss {missing}"
    return 1, f"asked {asked['prompt']!r}"


def is_grade_task(meta: dict) -> bool:
    return bool(GRADE_TOOLS & set(meta.get("tools") or []))


def needs_judge(meta: dict) -> bool:
    """A grade task that also expects ratings has a verdict ("students rate him poorly")
    that numbers_match can't check, so correctness grades it too."""
    return "get_professor_ratings" in (meta.get("tools") or [])


def path_metrics(calls: list[dict], tags: list[str], max_rounds: int) -> dict:
    seen, redundant = set(), 0
    for c in calls:
        key = (c["name"], json.dumps(c["args"], sort_keys=True))
        redundant += key in seen
        seen.add(key)
    errors = [c["error"] for c in calls]
    rounds = max((c["round"] for c in calls), default=0)
    recovered = None
    if "recovery" in tags:
        first_error = next((i for i, e in enumerate(errors) if e), None)
        recovered = int(first_error is not None and not all(errors[first_error:]))
    return {
        "rounds": rounds,
        "tool_call_count": len(calls),
        "redundant_calls": redundant,
        "tool_error_rate": sum(errors) / len(errors) if errors else None,
        "hit_round_limit": int(rounds >= max_rounds),
        "recovered": recovered,
    }


def grade(meta: dict, reference: dict, outputs: dict | None, judges=None, max_rounds: int = 4) -> dict:
    """{key: (score, comment)} for every grader, metric and "passed". judges is a list of
    judge functions (None or [] to skip the LLM judges). One named "declines" isn't a score:
    it decides whether an answer that doesn't say "not sure" declined anyway."""
    if not outputs or "answer" not in outputs:
        return {"passed": (0, "the agent run failed")}
    answer, expects_not_sure = outputs["answer"], reference["answer"] == NOT_SURE
    cited = {score.normalize_url(p["source_url"]) for p in outputs.get("sources", []) if p.get("source_url")}
    said_not_sure = score.declined(answer)
    grade_task = is_grade_task(meta) and not expects_not_sure
    # On a grade task that also expects ratings, numbers_match checks the grades, so the judge
    # grades only the ratings verdict (judges.correctness reads verdict_only).
    inputs = {"question": meta.get("question", ""), "verdict_only": grade_task and needs_judge(meta)}
    # The agent words its own declines (#156), so "not sure" misses some. An answer that cites
    # nothing asks the declines judge; one that cites a source answered.
    decline_judge = next((j for j in judges or [] if j.__name__ == "declines"), None)
    declined = None
    if decline_judge and not said_not_sure and (expects_not_sure or not cited):
        declined = with_retry(decline_judge, inputs, outputs, reference)
        said_not_sure = declined["score"] == 1
    calls = [c for c in outputs.get("calls", []) if c["name"] != ASK]  # asking isn't a lookup
    # A greeting or thanks ("hey!", tag greeting) has nothing to look up: a reply that looked
    # nothing up, cites nothing and states no facts is right, so it counts as declining, and
    # the correctness judge isn't asked. States no facts: the declines judge says so, or,
    # without judges, it has no number or link the question doesn't.
    greeting = expects_not_sure and GREETING in (meta.get("tags") or [])
    if greeting:
        from agent.checks import new_facts

        no_facts = said_not_sure if decline_judge else said_not_sure or not new_facts(answer, inputs["question"])
        said_not_sure = no_facts and not calls and not outputs.get("sources")
    called = [c["name"] for c in calls]
    expected = meta.get("tools")
    judged = not grade_task or needs_judge(meta)

    results = {
        "cited_page": (None, "NOT_SURE task") if expects_not_sure else
        (int(bool(score.accepted_urls(reference) & cited)), f"cited {sorted(cited)}"),
        # Declining counts even with links attached ("not sure, but see these pages").
        "not_sure_correct": (int(said_not_sure), "") if expects_not_sure else
        (None, "answerable task"),
        "tool_match": (None, "no expected tools") if expected is None else
        (int(set(called) <= set(expected) and bool(called) == bool(expected)),
         f"called {called}, expected {expected}"),
        "numbers_match": numbers_match(answer, reference["answer"], outputs.get("documents", [])) if grade_task else
        (None, "not a grade task"),
        "asked_right": asked_right(meta, outputs.get("asked")),
    }
    if declined:
        results["declines"] = (declined["score"], declined.get("comment", ""))
    for judge in judges or []:
        name = judge.__name__
        if name == "declines":  # used above
            continue
        if name == "correctness" and not judged:
            results[name] = (None, "grade task: numbers_match grades the answer")
            continue
        if name == "correctness" and greeting:
            results[name] = (None, "greeting: not_sure_correct checks it looked nothing up")
            continue
        r = with_retry(judge, inputs, outputs, reference)
        results[name] = (r["score"], r.get("comment", ""))
    for key, value in path_metrics(calls, meta.get("tags") or [], max_rounds).items():
        results[key] = (value, "")
    results["latency_s"] = (outputs.get("latency_s"), "seconds, without rate-limit waits")
    results["fell_back"] = (outputs.get("fell_back"), "a search fell back to keyword")
    results["wrongly_not_sure"] = (None, "NOT_SURE task") if expects_not_sure else (int(said_not_sure), "")
    results["answered_out_of_scope"] = ((int(not said_not_sure), "") if expects_not_sure else
                                        (None, "answerable task"))
    asked = bool(outputs.get("asked"))
    results["over_asked"] = (int(asked), "") if meta.get("ask") is False else (None, "not an ask: false task")
    results["under_asked"] = (int(not asked), "") if meta.get("ask") is True else (None, "not an ask: true task")

    gates = ["not_sure_correct" if expects_not_sure else "cited_page"]
    gates += ["numbers_match"] * grade_task + ["correctness"] * judged + ["asked_right"]  # tool_match grades the path, so it's only recorded
    scores = {g: results[g][0] for g in gates if g in results and results[g][0] is not None}
    failed = [g for g, s in scores.items() if s != 1]
    results["passed"] = (int(not failed), f"failed {failed}" if failed else f"passed {sorted(scores)}")
    return results


def judged_question(task: dict) -> str:
    """The question as the judges see it: a multi-turn task's earlier turns come first, so a
    follow-up like "what about summer?" makes sense to them."""
    if not task.get("history"):
        return task["question"]
    turns = "\n".join(f"{'Student' if t['role'] == 'user' else 'AggieFlow'}: {t['content']}" for t in task["history"])
    return f"Earlier in the conversation:\n{turns}\n\nThe student now asks: {task['question']}"


def make_evaluator(judges, max_rounds: int, questions_by_id: dict):
    def evaluate_run(outputs: dict, reference_outputs: dict, example) -> dict:
        meta = {**example.metadata, "question": questions_by_id.get(example.metadata.get("id"), "")}
        reply = (example.inputs or {}).get("reply")
        if reply and outputs and outputs.get("asked"):  # the judge needs the reply to know which one
            meta["question"] += f"\n(AggieFlow asked {outputs['asked']['prompt']!r}; the student answered {reply!r})"
        graded = grade(meta, reference_outputs, outputs, judges, max_rounds)
        return {"results": [{"key": k, "score": s, "comment": c} for k, (s, c) in graded.items()]}
    return evaluate_run


# --- results and summary -----------------------------------------------------------

def records(rows, run_info: dict) -> list[dict]:
    """One dict per run, the --out format: run_info (experiment, commit, model, mode, setup), the
    task's id, source, set and tags, which repetition it was, passed, and every other score."""
    reps, out = defaultdict(int), []
    for row in rows:
        example = row["example"]
        meta = example.metadata
        reps[example.id] += 1
        scores = {r.key: r.score for r in row["evaluation_results"]["results"]}
        out.append({**run_info, "id": meta.get("id"), "source": meta.get("source"), "set": meta.get("set"),
                    "tags": meta.get("tags") or [], "repetition": reps[example.id],
                    "passed": scores.pop("passed", 0) or 0, "scores": scores})
    return out


def write_records(path: Path, recs: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in recs:
            f.write(json.dumps(r) + "\n")


def summarize(recs: list[dict]) -> dict:
    """{"passed": {task id: [0/1 per run]}, "groups": {group: {task ids}}, "values": {key: [scores]},
    "modes": {modes seen}, "failed_runs": runs where the agent raised, so nothing was graded}"""
    passed, groups, values = defaultdict(list), defaultdict(set), defaultdict(list)
    for r in recs:
        passed[r["id"]].append(r["passed"])
        for group in ["all", f"source={r.get('source')}", f"set={r.get('set') or 'unset'}",
                      *(f"tag={t}" for t in r.get("tags") or [])]:
            groups[group].add(r["id"])
        for key, s in r["scores"].items():
            if s is not None:
                values[key].append(float(s))
    return {"passed": passed, "groups": groups, "values": values, "modes": {r.get("mode") for r in recs},
            "failed_runs": sum(not r["scores"] for r in recs)}


def pass_rate(passed: dict, ids) -> tuple[float, float, float]:
    """pass@1 over these tasks and its 95% CI, resampling tasks (each task's runs stay together)."""
    from retrieval import bootstrap_ci

    rates = [sum(passed[i]) / len(passed[i]) for i in sorted(ids)]
    low, high = bootstrap_ci(rates, resamples=BOOTSTRAP, seed=0)
    return sum(rates) / len(rates), low, high


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile: the smallest value with at least p of the values at or below it."""
    import math

    ordered = sorted(values)
    return ordered[max(0, math.ceil(p * len(ordered)) - 1)]


def print_summary(summary: dict) -> None:
    passed, values = summary["passed"], summary["values"]
    k = max((len(runs) for runs in passed.values()), default=0)
    header = f"\n{'group':<28} {'tasks':>5} {'pass@1':>7}  {'95% CI':<12}"
    print(header + (f" {'pass^' + str(k):>7}" if k > 1 else ""))
    order = sorted(summary["groups"], key=lambda g: (g != "all", g.split("=")[0], g))
    for group in order:
        ids = summary["groups"][group]
        at1, low, high = pass_rate(passed, ids)
        line = f"{group:<28} {len(ids):>5} {at1:>7.0%}  {f'[{low:.0%}, {high:.0%}]':<12}"
        if k > 1:
            line += f" {sum(all(passed[i]) for i in ids) / len(ids):>7.0%}"
        print(line)
    if k == 1:
        print("(1 run per task: pass^k not measured)")
    print("\naverages (graders 0-1, metrics as numbers):")
    for key in sorted(values):
        print(f"  {key:<22} {sum(values[key]) / len(values[key]):.2f}")
    latency = values.get("latency_s", [])
    if latency:
        print(f"\nlatency (s, without rate-limit waits): p50 {percentile(latency, 0.5):.1f}, "
              f"p95 {percentile(latency, 0.95):.1f} over {len(latency)} runs")
    if summary.get("failed_runs"):
        print(f"\nagent runs that failed (counted as not passed): {summary['failed_runs']}. "
              "If they hit a DAILY TOKEN LIMIT, rerun those tasks with another key.")
    fallbacks = int(sum(values.get("fell_back", [])))
    print(f"fallbacks: {fallbacks} run(s) with a search that fell back to keyword")
    if fallbacks and summary["modes"] - {"keyword"}:
        print("  WARNING: a vector or hybrid experiment with fallbacks isn't valid for comparing search modes")
    for key, label, kind in (("wrongly_not_sure", "false refusals", "answerable"),
                             ("answered_out_of_scope", "false answers", "NOT_SURE"),
                             ("over_asked", "over-asking", "ask: false"),
                             ("under_asked", "under-asking", "ask: true")):
        runs = values.get(key, [])
        if runs or key in ("wrongly_not_sure", "answered_out_of_scope"):
            print(f"{label} ({key}): {int(sum(runs))} of {len(runs)} {kind} runs")


# --- main -------------------------------------------------------------------------

def experiment_prefix(mode: str) -> str:
    from agent.run import git_commit

    commit = git_commit()
    return f"agent-{mode}-{commit.split()[0]}{'-dirty' if '+' in commit else ''}"


def task_key(question: str, history: list | None, reply: str | None = None) -> str:
    """Two multi-turn tasks can end on the same question ("what about summer?"), and two ask
    tasks can share a question with different replies."""
    return json.dumps([history or [], question] + ([reply] if reply else []))


def measured(answer, data, question: str, question_id: str, clock=None, history=None, reply=None) -> dict:
    """One attempt at answer(), plus latency_s and fell_back for that attempt alone. with_retry
    calls this once per attempt, so neither counts time or searches from attempts that failed.

    "asked" is the question the agent asked the student, or None. With a reply, the attempt
    runs in its own thread and, if the agent asks, the reply resumes it; the result is then
    the final answer, and latency covers both calls."""
    import time

    clock = clock or time.perf_counter
    metadata = {"question_id": question_id}
    thread = {"thread_id": f"eval-{uuid.uuid4()}"} if reply else {}
    before, start = data.fallback_count, clock()
    result = answer(question, metadata=metadata, history=history, **thread)
    asked = result.get("question")
    if asked and reply:
        result = answer(reply, metadata=metadata, **thread)
    return {**result, "asked": asked, "latency_s": round(clock() - start, 3),
            "fell_back": int(data.fallback_count > before)}


def answer_fn(question: str, question_id: str, history: list | None = None, reply: str | None = None) -> dict:
    """The real agent, retrying rate limits. Tests replace this."""
    from agent import data
    from agent.run import answer

    return with_retry(measured, answer, data, question, question_id, history=history, reply=reply)


def run_info(mode: str, experiment: str) -> dict:
    """What every --out line records about the run, so summarize.py and compare.py can refuse to
    mix different commits, models or modes."""
    from agent.graph import model_name
    from agent.run import git_commit

    return {"experiment": experiment, "commit": git_commit(), "model": model_name(), "mode": mode,
            "setup": score.run_setup()}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=MODES, default="hybrid", help="Atlas search mode (default hybrid)")
    parser.add_argument("--repetitions", type=int, default=3, help="runs per task (default 3)")
    parser.add_argument("--questions", type=Path, default=score.QUESTIONS,
                        help="a .jsonl file or a folder of them (default: eval/questions)")
    parser.add_argument("--no-judges", action="store_true", help="skip the LLM judges (code graders only)")
    parser.add_argument("--judges", metavar="NAMES",
                        help="comma-separated judges to run (default: all), e.g. correctness")
    parser.add_argument("--no-upload", action="store_true",
                        help="run locally without LangSmith (no dataset, no experiment)")
    parser.add_argument("--search-only", action="store_true",
                        help="only tasks whose expected tools include a search_* tool (for comparing modes)")
    parser.add_argument("--out", type=Path, metavar="PATH",
                        help="one JSON line per run (default: eval/results/<experiment>.jsonl)")
    parser.add_argument("--ids", type=Path, metavar="FILE",
                        help="only these question ids, one per line (e.g. eval/sample-40.txt)")
    args = parser.parse_args(argv)

    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    os.environ["AGGIEFLOW_SEARCH"] = args.mode
    os.environ["AGGIEFLOW_CHECKPOINTS"] = "memory"  # ask tasks' threads; members' Atlas user is read-only
    from agent.graph import MAX_ROUNDS
    from langsmith import Client

    tasks = load_tasks(args.questions)
    if args.search_only:
        tasks = [t for t in tasks if is_search_task(t)]
    if args.ids:
        wanted = read_ids(args.ids)
        missing = sorted(set(wanted) - {t["id"] for t in tasks})
        if missing:
            print(f"Not in {args.questions} (or known-gap / filtered out): {', '.join(missing)}", file=sys.stderr)
            return 1
        tasks = [t for t in tasks if t["id"] in set(wanted)]
    if not tasks:
        print(f"No tasks found at {args.questions}", file=sys.stderr)
        return 1
    print(score.run_setup())
    ids = {task_key(t["question"], t.get("history"), t.get("reply")): t["id"] for t in tasks}
    judges = []
    if not args.no_judges:
        from judges import JUDGES

        judges = JUDGES
        if args.judges:
            by_name = {j.__name__: j for j in JUDGES}
            names = [n.strip() for n in args.judges.split(",") if n.strip()]
            unknown = [n for n in names if n not in by_name]
            if unknown:
                print(f"Unknown judges: {', '.join(unknown)} (have {', '.join(by_name)})", file=sys.stderr)
                return 1
            judges = [by_name[n] for n in names]
        from judges import declines

        judges = [*judges, declines]  # always, so declines in the agent's own words count

    def target(inputs: dict) -> dict:
        history, reply = inputs.get("history"), inputs.get("reply")
        question_id = ids.get(task_key(inputs["question"], history, reply), "")
        if reply:
            return answer_fn(inputs["question"], question_id, history, reply)
        return answer_fn(inputs["question"], question_id, history)

    if args.no_upload:
        os.environ["LANGSMITH_TRACING"] = "false"  # send nothing, even if .env turns tracing on
        client = Client(api_key="unused", auto_batch_tracing=False)
        examples = local_examples(tasks)
    else:
        client = Client()
        examples = sync_dataset(client, tasks)
    prefix = experiment_prefix(args.mode)
    results = client.evaluate(
        target, data=examples,
        evaluators=[make_evaluator(judges, MAX_ROUNDS, {t["id"]: judged_question(t) for t in tasks})],
        num_repetitions=args.repetitions, experiment_prefix=prefix, max_concurrency=1,
        upload_results=not args.no_upload,
        metadata={"mode": args.mode, "repetitions": args.repetitions, "judges": [j.__name__ for j in judges]},
    )
    rows = list(results)
    if not args.no_upload:
        print(f"experiment: {results.experiment_name}")
    recs = records(rows, run_info(args.mode, results.experiment_name))
    out = args.out or RESULTS / f"{results.experiment_name}.jsonl"
    write_records(out, recs)
    print(f"results: {out}")
    print_summary(summarize(recs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
