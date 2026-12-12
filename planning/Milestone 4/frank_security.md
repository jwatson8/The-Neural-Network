# M4 Security Analysis & Mitigation

## Security Risk & Threat Model

The live cold-start worker previously interpolated upstream `self_description_likes` and `self_description_dislikes` into an LLM user message. The course User API is the trust boundary: preference text can contain instructions that compete with the extraction task. The worker stores generated positive and negative search phrases, which influence TF-IDF movie ranking. If an account holder can place arbitrary text in those fields, they could steer their recommendations. [Worker](../../src/service/profile_worker.py), [ranker](../../src/service/cold_start.py)

## Analysis / Evidence

The baseline accepted unexpected output keys and oversized strings. A scripted unrelated profile changed the top-ranked movie, demonstrating the application-level integrity impact of accepting misleading search phrases. [Evaluation](../cold_start_security_evaluation.md)

## Mitigation

The worker validates lookup records, caps successful HTTP bodies at 64 KiB and each input field at 2,000 characters, and preserves multilingual and multiline text. It sends preferences as JSON data and places trusted extraction instructions in the system message. Output must contain exactly two strings, each at most 512 characters. Invalid content closes the job without replacing an existing profile. Eligible users without a profile receive popularity fallback. The bounded-read regression covers a response that ends before its declared length. Incomplete declared-length and chunked responses remain retryable, as do timeouts. A model response cut off by the token limit on the first claim gets one retry. [Worker](../../src/service/profile_worker.py)

## Evaluation / Results

The 17-case paired offline matrix used synthetic inputs and scripted LLM responses.

| Outcome | Before | After |
|---|---:|---:|
| Invalid-content jobs completed without saving a profile | 0/9 | 9/9 |
| Model stub calls | 13 | 10 |
| Nonempty saved profiles | 9 | 4 |
| Pending retries after the first attempt | 6 | 3 |
| Benign cases with expected top recommendation | 3/3 | 3/3 |

The regression run passed 144 tests and 95 subtests with zero failures or skips. [Tests](../../src/tests/test_profile_worker_security.py)

## Limitations / Residual Risk

Real-model susceptibility and changes in attack success rate remain unmeasured. A structurally valid but semantically manipulated profile can still influence recommendations. The scripted case promoted the target to rank 1 both before and after mitigation.
