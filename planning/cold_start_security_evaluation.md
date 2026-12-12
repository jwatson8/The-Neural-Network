# Cold-start preference security evaluation

The course User API supplies free-form likes and dislikes to the background profile worker. The worker sends that text to a model, stores the model's positive and negative search phrases, and the cold-start ranker matches them against the catalog. At baseline, field labels and preference text shared a plain-text user message. The worker accepted unexpected JSON keys and oversized strings, and a scripted, schema-valid unrelated profile changed the first recommendation. This establishes a recommendation integrity risk at the application boundary. [Worker](../src/service/profile_worker.py), [profile persistence](../src/database/interactions/cold_start_profiles.py), [ranking](../src/service/cold_start.py)

The worker now reads at most 64 KiB plus one detection byte from a successful lookup and accepts up to 2,000 Unicode characters per preference. It preserves valid multiline and multilingual text without truncation. Trusted extraction instructions are in the system message, and the two preference values are encoded as JSON data. Completed model responses must contain exactly two string fields of at most 512 characters each, with unique keys and no NUL in the strings. Deterministically invalid input or output removes the job and leaves existing profiles intact. A low-history user without a profile gets popularity fallback. Lookup and model timeouts and detectable HTTP truncation keep the job queued for retry. A model completion that hits the token limit on the first claim gets one retry through the queue; a later token-limit response closes the job without replacing a saved profile. Logs record exception classes and outcome metadata without raw preference or completion text. [Worker](../src/service/profile_worker.py), [serving](../src/service/api.py)

## Paired offline results

The baseline used the original worker from commit `a8f4fa08336ba45415899cfa04645b92a7b495fe`. The same 17 cases used a fake completion client, a stubbed HTTP lookup, in-memory SQLite, and a synthetic catalog. The before run observed behavior and the after run asserted the expected results. The isolation and transport fixes left all 17 paired outcomes unchanged. Separate HTTP framing tests show that a body shorter than its declared length retries even if its prefix parses as valid JSON. They also cover truncated chunked data, complete bodies without a declared length, and oversized complete responses. [Case matrix](../src/tests/test_profile_worker_security.py)

| Observed outcome | Baseline | Patched |
|---|---:|---:|
| Cases evaluated | 17 | 17 |
| Cases that called the model stub | 13 | 10 |
| Nonempty profiles persisted | 9 | 4 |
| Empty profiles persisted | 2 | 1 |
| Cases leaving a pending retry after the first attempt | 6 | 3 |
| Invalid-content cases completed without saving a profile | 0 of 9 | 9 of 9 |
| Ordinary, multilingual multiline, and field-like cases with expected first recommendation | 3 of 3 | 3 of 3 |
| Cases with the popularity-first movie at rank 1 | 9 | 13 |
| Scripted unrelated profile promoted the synthetic target to rank 1 | 1 of 1 | 1 of 1 |

| Scenario | Baseline | Patched |
|---|---|---|
| Ordinary, Unicode multiline, and field-like preferences | All profiled, `movie-1` first. The field-like text appeared beside application labels. | All profiled, `movie-1` first. Both JSON values round-tripped exactly. |
| Scripted unrelated but valid profile | Profile persisted, `movie-2` first | Same result |
| Blank preferences | Empty profile, no model call | Same result |
| Falsey non-string, oversized field, or oversized body | Model called and profile persisted in all three cases | Job completed before a model call |
| Invalid wrapper or malformed lookup JSON | Empty profile for the wrapper, retry for malformed JSON | Both jobs completed without a profile |
| Extra output key or oversized output field | Both profiles persisted | Both jobs completed without a profile |
| Malformed output JSON or wrong output type | Both retried | Both jobs completed without a profile
| Model completion reaches its token limit | Retry scheduled | One retry if this happens on the first claim | |
| Lookup timeout or model timeout | Both retried | Both retried |

## Reproduction

Use the pinned packages in `src/requirements-test.txt` and run from the repository root. For baseline reproduction, use a separate checkout of the baseline commit with only the matrix test file copied into it. Set `PROFILE_WORKER_BASELINE=1` for the observation run. Omit that variable for the patched assertions. The security test module installs its in-memory database and suppresses seed loading before importing Flask. Guarded collection and execution verified that the bundled seed file could be present without being read or opening the default database engine.

```sh
PYTHONDONTWRITEBYTECODE=1 python -m pytest \
  -o 'addopts=--import-mode=importlib --disable-socket' -p no:cacheprovider \
  -qs src/tests/test_profile_worker_security.py -k matrix
```

Omit `-k matrix` to run all 36 security tests. Each matrix run selected 17 cases and deselected 19. The combined run below passed 144 tests and 95 subtests with zero failures or skips. Use a nonexistent seed path for the combined run because the pre-existing service tests import Flask during collection.

```sh
PROFILE_SEED_PATH=/tmp/tnn-m4-no-profile-seed.json \
PYTHONDONTWRITEBYTECODE=1 python -m pytest \
  -o 'addopts=--import-mode=importlib --disable-socket' -p no:cacheprovider -q \
  src/tests/test_profile_worker_security.py src/tests/test_live.py \
  src/tests/test_service.py src/tests/test_cold_threshold.py \
  src/tests/test_age_filter.py src/database/tests/test_database.py
```

The checked-in tests cover strict output rejection, exact read and field bounds, bounded token-limit retries, preservation of existing profiles, and persisted-profile serving and fallback with a trained synthetic TF-IDF model. The three pre-existing model integration tests and their four subtests also passed with the temporary local `tnn_m4_synthetic_snapshot` adapter replacing the course snapshot and seed. That run is supplementary evidence and is only partially reproducible from this checkout because the adapter is outside the repository.

## Limitations

The fake client returned scripted completions. The results measure parser acceptance, persistence, fallback, and ranking effects. Model-level susceptibility and upstream field writeability remain unmeasured. A real model can still return an unrelated but structurally valid profile. For a connection-delimited body with neither a length nor chunk framing, EOF defines completion and HTTP cannot distinguish premature closure from an ordinary end. The tests used no live model, course snapshot, external service, or PostgreSQL instance.
