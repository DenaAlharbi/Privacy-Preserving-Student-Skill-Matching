"""
Regression tests for three bugs fixed on fix/bloom-collisions-fhe-calibration:

1. Bloom Filter hash collisions: "Java" and "UI/UX Design" mapped to only 4
   distinct positions, so the FHE check (which needs all 5 mask bits set)
   could never count them as a match.
2. FHE circuit calibration: Concrete sizes values from the inputset. Random
   samples rarely reach 2+ matches, so on some compilations match_count was
   bounded to [0, 1] and the threshold check always failed.
3. Duplicate skills in Student B's list ("Python", "python") were counted as
   two matches, which could reveal a single shared skill.

Unit tests run in milliseconds; pipeline tests run the real FHE circuit;
endpoint tests start the real FastAPI app with uvicorn and call it over HTTP.
"""
import hashlib
import itertools
import json
import os
import socket
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request

import numpy as np
import pytest

import backend.fhe_threshold as fhe_threshold
from backend.bloom_and_psi import (
    DEFAULT_HASH_SEEDS,
    create_bloom_filter,
    get_skill_indices,
)
from backend.fhe_threshold import (
    BLOOM_SIZE,
    MAX_SERVER_SKILLS,
    MAX_TOKEN,
    NUM_HASHES,
    build_membership_masks,
    create_inputset,
    evaluate_threshold,
    generate_tokens,
)
from backend.main import calculate_match

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# The 12 skills offered by the frontend (frontend/src/App.jsx)
CATALOGUE = [
    "Python", "AI", "Cybersecurity", "Web", "Databases", "Java", "JavaScript",
    "Machine Learning", "Cloud Computing", "Networking", "Embedded Systems",
    "UI/UX Design",
]


def _original_indices(skill):
    """The pre-fix hash function, used to show non-colliding skills are unchanged."""
    normalized = skill.strip().lower()
    return [
        int(hashlib.md5(f"{DEFAULT_HASH_SEEDS[i]}:{normalized}".encode("utf-8")).hexdigest(), 16) % BLOOM_SIZE
        for i in range(NUM_HASHES)
    ]


def _plaintext_match_count(bloom, masks):
    """What the FHE circuit computes, in plaintext."""
    return int(np.sum(np.sum(masks * bloom, axis=1) == NUM_HASHES))


# ---------------------------------------------------------------- unit level
@pytest.mark.parametrize("skill", CATALOGUE)
def test_every_catalogue_skill_has_five_distinct_positions(skill):
    indices = get_skill_indices(skill, size=BLOOM_SIZE, num_hashes=NUM_HASHES)
    assert len(indices) == NUM_HASHES
    assert len(set(indices)) == NUM_HASHES
    assert all(0 <= i < BLOOM_SIZE for i in indices)


@pytest.mark.parametrize("skill", ["Java", "UI/UX Design"])
def test_previously_colliding_skills_are_fixed(skill):
    assert len(set(_original_indices(skill))) < NUM_HASHES  # the bug existed
    assert len(set(get_skill_indices(skill))) == NUM_HASHES  # and is fixed


def test_non_colliding_skills_keep_their_original_positions():
    for skill in CATALOGUE:
        if len(set(_original_indices(skill))) == NUM_HASHES:
            assert get_skill_indices(skill) == _original_indices(skill)


def test_hashing_is_deterministic_and_normalized():
    assert get_skill_indices("  JAVA ") == get_skill_indices("java")
    assert get_skill_indices("UI/UX Design") == get_skill_indices("ui/ux design")


@pytest.mark.parametrize("skill", CATALOGUE)
def test_membership_mask_row_matches_own_bloom_filter(skill):
    masks = build_membership_masks([skill])
    assert int(masks[0].sum()) == NUM_HASHES
    bloom = np.array(create_bloom_filter([skill]).bit_array, dtype=np.int64)
    assert _plaintext_match_count(bloom, masks) == 1


def test_masks_reject_repeated_positions(monkeypatch):
    monkeypatch.setattr(fhe_threshold, "get_skill_indices", lambda *a, **k: [3, 3, 7, 9, 11])
    with pytest.raises(ValueError, match="repeated Bloom Filter positions"):
        build_membership_masks(["anything"])


def test_no_bloom_false_positives_within_catalogue():
    idx = {s: set(get_skill_indices(s)) for s in CATALOGUE}
    for r in range(1, len(CATALOGUE) + 1):
        for chosen in itertools.combinations(CATALOGUE, r):
            union = set().union(*(idx[s] for s in chosen))
            for other in CATALOGUE:
                if other not in chosen:
                    assert not idx[other] <= union, (chosen, other)


def test_inputset_covers_every_match_count():
    counts = {_plaintext_match_count(b, m) for b, m, _, _ in create_inputset()}
    assert set(range(MAX_SERVER_SKILLS + 1)) <= counts


def test_inputset_covers_token_range():
    tokens = {t for _, _, k, r in create_inputset() for t in (k, r)}
    assert 1 in tokens and MAX_TOKEN in tokens


def test_tokens_always_differ():
    for _ in range(5000):
        k, k_prime = generate_tokens()
        assert k != k_prime
        assert 1 <= k <= MAX_TOKEN and 1 <= k_prime <= MAX_TOKEN


# ------------------------------------------------------------ FHE pipeline
def _match(a, b):
    return calculate_match(a, b, 2)


@pytest.mark.parametrize("a,b,shared", [
    (["Java", "UI/UX Design", "AI"], ["Java", "UI/UX Design", "Web"], {"java", "ui/ux design"}),
    (["Java", "Python", "AI"], ["Java", "Python", "Web"], {"java", "python"}),
    (["UI/UX Design", "Web", "Networking"], ["Web", "UI/UX Design"], {"web", "ui/ux design"}),
    (["Python", "Web", "JavaScript", "Networking"], ["Web", "Databases", "JavaScript"], {"web", "javascript"}),
])
def test_threshold_success(a, b, shared):
    result = _match(a, b)
    assert result.threshold_satisfied is True
    assert set(result.common_skills) == shared


@pytest.mark.parametrize("a,b", [
    (["Python", "AI", "Cybersecurity"], ["Python", "Web", "JavaScript"]),  # 1 shared
    (["Java", "AI"], ["Java", "Web"]),                                     # 1 shared (Java)
    (["UI/UX Design", "AI"], ["UI/UX Design", "Web"]),                     # 1 shared (UI/UX)
    (["Python", "AI"], ["Web", "Databases"]),                              # 0 shared
])
def test_threshold_failure_reveals_nothing(a, b):
    result = _match(a, b)
    assert result.threshold_satisfied is False
    assert result.common_skills == []


def test_failed_threshold_tokens_differ():
    bloom = create_bloom_filter(["Python", "AI"]).bit_array
    for _ in range(10):
        res = evaluate_threshold(bloom, ["Python", "Web"], 2)
        assert res["threshold_satisfied"] is False
        assert res["client_token"] != res["server_token"]


def test_every_catalogue_pair_and_single_overlap():
    wrong = []
    for a, b in itertools.combinations(CATALOGUE, 2):  # exactly 2 shared
        extra = "AI" if "AI" not in (a, b) else "Web"
        r = _match([a, b, extra], [a, b])
        if not (r.threshold_satisfied and set(r.common_skills) == {a.lower(), b.lower()}):
            wrong.append(("pair", a, b, r.threshold_satisfied, r.common_skills))
    for s in CATALOGUE:  # exactly 1 shared
        others = [x for x in CATALOGUE if x != s]
        r = _match([s, others[0]], [s, others[1]])
        if r.threshold_satisfied or r.common_skills:
            wrong.append(("single", s, r.threshold_satisfied, r.common_skills))
    assert wrong == []


def test_duplicate_skills_in_b_count_once():
    result = _match(["Python", "AI"], ["Python", "python", " PYTHON ", "Web"])
    assert result.threshold_satisfied is False
    assert result.common_skills == []


def test_recompiling_in_process():
    saved = fhe_threshold._threshold_circuit
    try:
        for _ in range(3):
            fhe_threshold._threshold_circuit = None
            assert _match(["Python", "Web", "JavaScript"], ["Web", "JavaScript"]).threshold_satisfied is True
            assert _match(["Python", "AI"], ["Python", "Web"]).threshold_satisfied is False
    finally:
        fhe_threshold._threshold_circuit = saved


_FRESH_PROCESS_CHECK = textwrap.dedent("""
    import contextlib, io, json, sys
    sys.path.insert(0, {root!r})
    from backend.main import calculate_match
    with contextlib.redirect_stdout(io.StringIO()):
        met = calculate_match(["Python", "Web", "JavaScript"], ["Web", "JavaScript"], 2)
        java = calculate_match(["Java", "UI/UX Design"], ["Java", "UI/UX Design"], 2)
        below = calculate_match(["Python", "AI"], ["Python", "Web"], 2)
    print(json.dumps([met.threshold_satisfied, sorted(met.common_skills),
                      java.threshold_satisfied, below.threshold_satisfied, below.common_skills]))
""")


@pytest.mark.parametrize("run", range(6))
def test_fresh_process_compilation(run):
    """The calibration bug only appeared on some fresh compilations."""
    out = subprocess.run(
        [sys.executable, "-c", _FRESH_PROCESS_CHECK.format(root=REPO_ROOT)],
        capture_output=True, text=True, cwd=REPO_ROOT, timeout=300,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    met, met_skills, java, below, below_skills = json.loads(out.stdout.strip().splitlines()[-1])
    assert met is True and met_skills == ["javascript", "web"]
    assert java is True
    assert below is False and below_skills == []


# ---------------------------------------------------- HTTP endpoints (uvicorn)
@pytest.fixture(scope="module")
def api():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=REPO_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            urllib.request.urlopen(base + "/", timeout=1)
            break
        except OSError:
            time.sleep(0.25)
    else:
        proc.kill()
        pytest.fail("uvicorn did not start")
    yield base
    proc.terminate()
    proc.wait(timeout=10)


def _call(base, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def _session(base, a, b):
    status, created = _call(base, "POST", "/sessions", {"threshold": 2})
    assert status == 200 and len(created["session_id"]) == 8
    sid = created["session_id"]
    status, first = _call(base, "POST", f"/sessions/{sid}/student-a", {"skills": a})
    assert status == 200 and first["status"] == "waiting"
    status, second = _call(base, "POST", f"/sessions/{sid}/student-b", {"skills": b})
    assert status == 200 and second["status"] == "ready"
    return _call(base, "GET", f"/sessions/{sid}/result")


@pytest.mark.parametrize("a,b,satisfied,shared", [
    (["Python", "Web", "JavaScript", "Networking"], ["Web", "Databases", "JavaScript"], True, {"web", "javascript"}),
    (["Python", "AI", "Cybersecurity"], ["Python", "Web", "JavaScript"], False, set()),
    (["Java", "UI/UX Design", "AI"], ["Java", "UI/UX Design", "Web"], True, {"java", "ui/ux design"}),
])
def test_session_flow_over_http(api, a, b, satisfied, shared):
    status, result = _session(api, a, b)
    assert status == 200
    assert set(result) == {"threshold_satisfied", "common_skills", "fhe_latency_ms"}
    assert result["threshold_satisfied"] is satisfied
    assert set(result["common_skills"]) == shared


def test_match_endpoint_over_http(api):
    status, result = _call(api, "POST", "/match", {
        "student_a_skills": ["Java", "Python", "AI"], "student_b_skills": ["Java", "Python", "Web"], "threshold": 2})
    assert status == 200
    assert result["threshold_satisfied"] is True
    assert set(result["common_skills"]) == {"java", "python"}


def test_endpoint_errors_unchanged(api):
    assert _call(api, "GET", "/")[0] == 200
    assert _call(api, "GET", "/sessions/deadbeef/result")[0] == 404
    status, created = _call(api, "POST", "/sessions", {"threshold": 2})
    sid = created["session_id"]
    assert _call(api, "GET", f"/sessions/{sid}/result")[0] == 409
    assert _call(api, "POST", f"/sessions/{sid}/student-c", {"skills": ["Python"]})[0] == 400
    assert _call(api, "POST", f"/sessions/{sid}/student-a", {"skills": []})[0] == 400
