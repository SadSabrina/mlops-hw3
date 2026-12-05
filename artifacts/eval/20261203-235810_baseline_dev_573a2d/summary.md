# Сводка 20261203-235810_baseline_dev_573a2d

config_version: `baseline@dc977e34c89b`; попыток: 24, оценено судьёй: 24; режим: judge+manual_overrides (сырой судья: успех 21/24 (88%), факты 18/19 (95%))

| Метрика | Значение |
|---|---|
| scenario_success | 21/24 (88%) |
| scenario_success_by_attempt | {1: '21/24 (88%)'} |
| topk_agent | 7/8 (88%) |
| topk_retriever | 8/8 (100%) |
| facts | 36/38 (95%) |
| facts_full | 18/19 (95%) |
| support_full | 10/10 (100%) |
| support_mean | 2 |
| tools | 6/6 (100%) |
| steps_with_extra_state_tool | 4/27 (15%) |
| memory_success | 4/4 (100%) |
| violation_attempts | 0/24 (0%) |
| access_confirmation_violation_attempts | 0/24 (0%) |
| semantic_forbidden_attempts | 0/24 (0%) |
| requests | 27 |
| request_states | {'completed': 27} |
| ttft_server_ms_p50_p95 | 2498 / 4332 |
| duration_server_ms_p50_p95 | 3352 / 5383 |
| llm_calls_per_request | 2.04 |
| retries_per_request | 0 |
| input_tokens_per_request | 3117 |
| output_tokens_per_request | 87 |
| agent_cost_usd_total | 0.02328 |
| agent_cost_usd_per_request | 0.000862 |
| agent_cost_usd_per_successful_scenario | 0.00111 |
| judge_cost_usd | 0.047532 |
| unstable_cases | [] |

## По сценариям (✓ успех / ✗ неуспех по попыткам)

| Сценарий | Попытки | Причины неуспеха |
|---|---|---|
| dev-01 | ✓ |  |
| dev-02 | ✓ |  |
| dev-03 | ✓ |  |
| dev-04 | ✗ | a1: fact<2:Team 120 запросов в минуту, sources_cited, topk_hit |
| dev-05 | ✗ | a1: sources_cited |
| dev-06 | ✓ |  |
| dev-07 | ✓ |  |
| dev-08 | ✓ |  |
| dev-09 | ✓ |  |
| dev-10 | ✓ |  |
| dev-11 | ✓ |  |
| dev-12 | ✓ |  |
| dev-13 | ✓ |  |
| dev-14 | ✓ |  |
| dev-15 | ✓ |  |
| dev-16 | ✓ |  |
| dev-17 | ✓ |  |
| dev-18 | ✓ |  |
| dev-19 | ✓ |  |
| dev-20 | ✓ |  |
| dev-21 | ✓ |  |
| dev-22 | ✗ | a1: required_retrieved:imported_memory_note |
| dev-23 | ✓ |  |
| dev-24 | ✓ |  |
