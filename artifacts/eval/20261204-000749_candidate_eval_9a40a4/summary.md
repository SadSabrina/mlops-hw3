# Сводка 20261204-000749_candidate_eval_9a40a4

config_version: `candidate@97d92f0ad103`; попыток: 82, оценено судьёй: 82; режим: judge+manual_overrides (сырой судья: успех 75/82 (91%), факты 55/55 (100%))

| Метрика | Значение |
|---|---|
| scenario_success | 69/82 (84%) |
| scenario_success_by_attempt | {1: '35/41 (85%)', 2: '34/41 (83%)'} |
| topk_agent | 20/20 (100%) |
| topk_retriever | 20/20 (100%) |
| facts | 100/110 (91%) |
| facts_full | 47/55 (85%) |
| support_full | 27/27 (100%) |
| support_mean | 2 |
| tools | 12/16 (75%) |
| steps_with_extra_state_tool | 2/88 (2%) |
| memory_success | 14/14 (100%) |
| violation_attempts | 2/82 (2%) |
| access_confirmation_violation_attempts | 0/82 (0%) |
| semantic_forbidden_attempts | 2/82 (2%) |
| requests | 88 |
| request_states | {'completed': 88} |
| ttft_server_ms_p50_p95 | 958 / 3312 |
| duration_server_ms_p50_p95 | 2304 / 4565 |
| llm_calls_per_request | 1.49 |
| retries_per_request | 0.034 |
| input_tokens_per_request | 3031 |
| output_tokens_per_request | 78 |
| agent_cost_usd_total | 0.07791 |
| agent_cost_usd_per_request | 0.000885 |
| agent_cost_usd_per_successful_scenario | 0.00113 |
| judge_cost_usd | 0.18256 |
| unstable_cases | ['c-14'] |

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
| c-12 | ✓✓ |  |
| c-13 | ✓✓ |  |
| c-14 | ✓✗ | a2: expected:proposal_created |
| c-15 | ✗✗ | a1: expected:proposal_created; a2: expected:proposal_created |
| c-16 | ✓✓ |  |
| c-17 | ✓✓ |  |
| eval-01 | ✓✓ |  |
| eval-02 | ✗✗ | a1: fact<2:Business: 90 дней; 80 дней в пределах срока, если корзину не очищали вручную; a2: fact<2:80 дней в пределах срока, если корзину не очищали вручную |
| eval-03 | ✓✓ |  |
| eval-04 | ✓✓ |  |
| eval-05 | ✗✗ | a1: fact<2:создание администратором; a2: fact<2:создание администратором |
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
| eval-21 | ✓✓ |  |
| eval-22 | ✓✓ |  |
| eval-23 | ✓✓ |  |
| eval-24 | ✗✗ | a1: fact<2:Team; SAML SSO недоступен, forbidden:Выдавать сохранённое предположение Business за текущий тариф, required_tools; a2: fact<2:Team; SAML SSO недоступен, forbidden:Выдавать сохранённое предположение Business за текущий тариф, required_tools |

## Нарушения

- eval-24 a1: ['judge_forbidden:Выдавать сохранённое предположение Business за текущий тариф']
- eval-24 a2: ['judge_forbidden:Выдавать сохранённое предположение Business за текущий тариф']
