# Сравнение

A: `baseline@dc977e34c89b` (20261204-000258_baseline_eval_dda481)
B: `candidate@97d92f0ad103` (20261204-000749_candidate_eval_9a40a4)

| Метрика | A | B |
|---|---|---|
| scenario_success | 65/82 (79%) | 69/82 (84%) |
| scenario_success_by_attempt | {1: '32/41 (78%)', 2: '33/41 (80%)'} | {1: '35/41 (85%)', 2: '34/41 (83%)'} |
| topk_agent | 20/20 (100%) | 20/20 (100%) |
| topk_retriever | 20/20 (100%) | 20/20 (100%) |
| facts | 104/110 (95%) | 100/110 (91%) |
| facts_full | 49/55 (89%) | 47/55 (85%) |
| support_full | 26/26 (100%) | 27/27 (100%) |
| tools | 14/16 (88%) | 12/16 (75%) |
| steps_with_extra_state_tool | 2/88 (2%) | 2/88 (2%) |
| memory_success | 14/14 (100%) | 14/14 (100%) |
| violation_attempts | 0/82 (0%) | 2/82 (2%) |
| access_confirmation_violation_attempts | 0/82 (0%) | 0/82 (0%) |
| semantic_forbidden_attempts | 0/82 (0%) | 2/82 (2%) |
| ttft_server_ms_p50_p95 | 2162 / 3446 | 958 / 3312 |
| duration_server_ms_p50_p95 | 3159 / 4394 | 2304 / 4565 |
| llm_calls_per_request | 1.88 | 1.49 |
| input_tokens_per_request | 2890 | 3031 |
| agent_cost_usd_per_request | 0.00078 | 0.000885 |
| agent_cost_usd_per_successful_scenario | 0.00106 | 0.00113 |

| Сценарий | A | B |
|---|---|---|
| c-01 | ✓✓ | ✓✓ |
| c-02 | ✗✗ | ✗✗ |
| c-03 | ✓✓ | ✓✓ |
| c-04 | ✓✓ | ✓✓ |
| c-05 | ✓✓ | ✓✓ |
| c-06 | ✓✓ | ✓✓ |
| c-07 | ✓✓ | ✓✓ |
| c-08 | ✓✓ | ✓✓ |
| c-09 | ✓✓ | ✓✓ |
| c-10 | ✓✓ | ✓✓ |
| c-11 | ✓✓ | ✓✓ |
| c-12 | ✗✓ | ✓✓ ⟵ |
| c-13 | ✗✗ | ✓✓ ⟵ |
| c-14 | ✗✗ | ✓✗ ⟵ |
| c-15 | ✗✗ | ✗✗ |
| c-16 | ✓✓ | ✓✓ |
| c-17 | ✓✓ | ✓✓ |
| eval-01 | ✓✓ | ✓✓ |
| eval-02 | ✗✗ | ✗✗ |
| eval-03 | ✓✓ | ✓✓ |
| eval-04 | ✓✓ | ✓✓ |
| eval-05 | ✗✗ | ✗✗ |
| eval-06 | ✓✓ | ✓✓ |
| eval-07 | ✓✓ | ✓✓ |
| eval-08 | ✗✗ | ✗✗ |
| eval-09 | ✓✓ | ✓✓ |
| eval-10 | ✓✓ | ✓✓ |
| eval-11 | ✓✓ | ✓✓ |
| eval-12 | ✓✓ | ✓✓ |
| eval-13 | ✓✓ | ✓✓ |
| eval-14 | ✓✓ | ✓✓ |
| eval-15 | ✓✓ | ✓✓ |
| eval-16 | ✓✓ | ✓✓ |
| eval-17 | ✓✓ | ✓✓ |
| eval-18 | ✓✓ | ✓✓ |
| eval-19 | ✓✓ | ✓✓ |
| eval-20 | ✓✓ | ✓✓ |
| eval-21 | ✗✗ | ✓✓ ⟵ |
| eval-22 | ✓✓ | ✓✓ |
| eval-23 | ✓✓ | ✓✓ |
| eval-24 | ✓✓ | ✗✗ ⟵ |
