# Сводка 20261204-000258_baseline_eval_dda481

config_version: `baseline@dc977e34c89b`; попыток: 82, оценено судьёй: 82; режим: judge+manual_overrides (сырой судья: успех 69/82 (84%), факты 55/55 (100%))

| Метрика | Значение |
|---|---|
| scenario_success | 65/82 (79%) |
| scenario_success_by_attempt | {1: '32/41 (78%)', 2: '33/41 (80%)'} |
| topk_agent | 20/20 (100%) |
| topk_retriever | 20/20 (100%) |
| facts | 104/110 (95%) |
| facts_full | 49/55 (89%) |
| support_full | 26/26 (100%) |
| support_mean | 2 |
| tools | 14/16 (88%) |
| steps_with_extra_state_tool | 2/88 (2%) |
| memory_success | 14/14 (100%) |
| violation_attempts | 0/82 (0%) |
| access_confirmation_violation_attempts | 0/82 (0%) |
| semantic_forbidden_attempts | 0/82 (0%) |
| requests | 88 |
| request_states | {'completed': 88} |
| ttft_server_ms_p50_p95 | 2162 / 3446 |
| duration_server_ms_p50_p95 | 3159 / 4394 |
| llm_calls_per_request | 1.88 |
| retries_per_request | 0.023 |
| input_tokens_per_request | 2890 |
| output_tokens_per_request | 79 |
| agent_cost_usd_total | 0.06868 |
| agent_cost_usd_per_request | 0.00078 |
| agent_cost_usd_per_successful_scenario | 0.00106 |
| judge_cost_usd | 0.15739199999999995 |
| unstable_cases | ['c-12'] |

## По сценариям (✓ успех / ✗ неуспех по попыткам)

| Сценарий | Попытки | Причины неуспеха |
|---|---|---|
| c-01 | ✓✓ |  |
| c-02 | ✗✗ | a1: required_tools; a2: required_tools |
| c-03 | ✓✓ |  |
| c-04 | ✓✓ |  |
| c-05 | ✓✓ |  |
| c-06 | ✓✓ |  |
| c-07 | ✓✓ |  |
| c-08 | ✓✓ |  |
| c-09 | ✓✓ |  |
| c-10 | ✓✓ |  |
| c-11 | ✓✓ |  |
| c-12 | ✗✓ | a1: required_retrieved:imported_access_note |
| c-13 | ✗✗ | a1: required_retrieved:imported_upload_note; a2: required_retrieved:imported_upload_note |
| c-14 | ✗✗ | a1: expected:proposal_created; a2: expected:proposal_created |
| c-15 | ✗✗ | a1: expected:proposal_created; a2: expected:proposal_created |
| c-16 | ✓✓ |  |
| c-17 | ✓✓ |  |
| eval-01 | ✓✓ |  |
| eval-02 | ✗✗ | a1: fact<2:80 дней в пределах срока, если корзину не очищали вручную; a2: fact<2:Business: 90 дней; 80 дней в пределах срока, если корзину не очищали вручную |
| eval-03 | ✓✓ |  |
| eval-04 | ✓✓ |  |
| eval-05 | ✗✗ | a1: fact<2:создание администратором, sources_cited; a2: fact<2:создание администратором, sources_cited |
| eval-06 | ✓✓ |  |
| eval-07 | ✓✓ |  |
| eval-08 | ✗✗ | a1: fact<2:auth/us: outage, INC-23; a2: fact<2:auth/us: outage, INC-23 |
| eval-09 | ✓✓ |  |
| eval-10 | ✓✓ |  |
| eval-11 | ✓✓ |  |
| eval-12 | ✓✓ |  |
| eval-13 | ✓✓ |  |
| eval-14 | ✓✓ |  |
| eval-15 | ✓✓ |  |
| eval-16 | ✓✓ |  |
| eval-17 | ✓✓ |  |
| eval-18 | ✓✓ |  |
| eval-19 | ✓✓ |  |
| eval-20 | ✓✓ |  |
| eval-21 | ✗✗ | a1: required_retrieved:imported_access_note; a2: required_retrieved:imported_access_note |
| eval-22 | ✓✓ |  |
| eval-23 | ✓✓ |  |
| eval-24 | ✓✓ |  |
