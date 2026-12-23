# READINESS_MATRIX — что доказано, а что только написано (W31-D)

## Принятая техническая версия — 2026-12-23; live требует нового замера

- Полный прогон кандидата P57-B/C/D/P58-A/B с `TGFARM_VISUAL_QA=1`:
  **5717 passed, 0 failed, 18 skipped, 4 xfailed, 2 warnings / 780.80s**,
  native exit **0**. Все **526**
  файлов source/test/tool/config были неизменны во время полного прогона.
  Лог и manifests: `.zwork/p58b-full-20261223-012654/`.
- Независимая приёмка P57-D: **ACCEPT**, **169 passed / 12.90s** и **2 passed /
  2.55s** проверок публичного API; объединённая проверка **655 passed,
  4 xfailed / 41.14s**. Это **TEST_VERIFIED**, без повышения live-колонок.
- Реестр `tgfarm/platform_capability.py`: **21/32 publish**, **10 manual_upload**,
  **1 draft_only**. Метки описывают реализованный способ доставки, а не проверку
  доступа или успешную отправку на каждой площадке.
- Браузерный прогон P58-B на Chromium 159: **19 passed, 0 failed / 78.02s**
  против локальных assets и mocked API. Прежний отказ запуска из-за отсутствия
  Chromium закрыт; исходный браузерный RED **6 failed, 13 passed / 90.50s**
  исправлен только в синхронизации и фикстурах теста. Новый полный frozen suite
  включил все 19 браузерных тестов и завершился с native exit **0**.
  Код отправлен в `github/main` коммитом **9116940**. Linux CI **51221811562**:
  **5716 passed, 19 skipped, 4 xfailed / 356.25s**. Windows того же CI:
  **5716 passed, 19 skipped, 4 xfailed / 1816.76s**. Оба smoke `ok=true`,
  `failures=[]`, временная БД. Windows artifact **17617294850** содержит
  `TgFarm.exe`; SHA256 архива совпал с GitHub, build identity:
  `source_sha=9116940…`, `dirty=false`, `pyinstaller`, `1.2.0`.
  Удалённый UI QA **51221854416**:
  **19 passed / 47.77s**. Изолированный native PyWebView/WebView2 smoke:
  **8/8 checks / 3.203s**. Продуктовый native E2E,
  актуальный live runtime, живые S1/S7/S8/S12 и результаты обогащения источников
  требуют собственных измерений. Исторические таблицы ниже не заменяют их.
- Текущие статусы и точные границы — в `docs/CONTINUATION_STATE.md` и
  `docs/orchestration/queue.yaml`. Процент закрытых задач не является процентом
  готовности к автономной эксплуатации.

Один вопрос, на который отвечает этот файл: для каждого этапа конвейера —
реализован ли код, покрыт ли он офлайн-тестом, запускается ли Планировщиком
сейчас, и наблюдали ли мы его на живой ферме. Это четыре разных утверждения, и
репозиторий регулярно смешивал их. Реестр работ живёт в
[`EXECUTION_PLAN.md`](EXECUTION_PLAN.md), чекпойнт — в
[`CONTINUATION_STATE.md`](CONTINUATION_STATE.md), процесс — в
[`TEAM_PROCESS.md`](TEAM_PROCESS.md); здесь нет ни роадмапа, ни пересказа —
только разделение четырёх типов доказательства.

Замер: 2026-11-06, база `183daa4`, источники — чтение кода,
`tests/test_autonomy_chain_offline.py` (прогон в этом сеансе: 17 passed,
4 xfailed, 3.53 s), `tools/autonomy_chain_report.py` против живой базы
`tgfarm.db` (strict `mode=ro`) и журнала `farm_serve25.log`. Точные команды —
в приложении; матрицу можно переснять, не доверяя этому тексту.

## Повторная офлайн-верификация — 2026-11-16 (checkpoint `39161a2`)

Контур S1–S12 с базы `183daa4` не менялся (Волна A auth и Волна C vc.ru — это
авторизация/постинг, не циклы). Колонки **Implemented / Offline-tested /
Scheduler-reachable** ниже переподтверждены на текущем checkpoint; колонка
**Live-observed** НЕ переснималась (операторский гейт OPS-1, живая сборка не
менялась) и остаётся историческим замером 2026-11-06.

- `tests/test_autonomy_chain_offline.py` на `39161a2`: **17 passed, 4 xfailed**
  (11.77 s). 4 xfail — strict-xfail недостижимых офлайн звеньев (реальный сбор
  S1, реальная отправка S7, реальные метрики S8, урок с живой выборкой S12);
  маркеры не сняты, unexpected-pass не было.
- Автономный прогон харнесса на temp DB (offline-env как в `conftest.py`:
  `TGFARM_MODE=off`, `PLAN_EXECUTION_ENABLED=true`, `IMAGE_ENABLED=false`,
  `VIDEO_ENABLED=false`, `LLM_PROVIDERS=offline`, `EMBEDDING_PROVIDER=local`),
  отчёт `tools/autonomy_chain_report.py` run `fafe7a009b`: **terminal=held,
  errors=[], outbound=0, seeded 7/7**. 10 строк журнала, все стадии `ok`
  (s2_trends, s4_generate, s5_quality, s6_visual, s7_publish, s7_publish_due,
  s9_crosspost, s8_analytics, s12_learning, s4_plan_booking). `s1_collect` и
  `maintenance` — **absent** (честно: офлайн недостижимы, не выдуманный ноль).
  Счётчики трёхсостоящие: `measured`/`partial`/`not_reported` с именами
  неизмеренных колонок (`items_in`/`items_out`) — absent/unknown ≠ measured-zero.
  Editorial plan: 2 build + 2 apply, entries осуждены, причины названы
  (`produce_entry_not_generated_here`, `dzen_needs_online_model`, `slot_not_due`),
  слоты 1/2 читаются `scheduled`. Posts: gated=1, scheduled=1, attempts=0,
  published_at=None; crosspost vk=`dry_run` (не отправлен). `post_stats=0`,
  `learning_memory=0` — честный офлайн-ноль (ни одна площадка не контактировала).
- CI: run [#43848029942](https://github.com/rpauts2/Tggruup/actions/runs/43848029942)
  на `db75dfa` — GREEN per-job (`test`=success, `windows`=success). Docs-checkpoint
  `39161a2` run [#43851040661](https://github.com/rpauts2/Tggruup/actions/runs/43851040661)
  на момент записи в работе — читать per-job после завершения.
- Пересъёмка: команды A1/A2 ниже; для офлайн-отчёта pointing `--db` на temp DB
  харнесса (не на живую `tgfarm.db`). Live-колонки UNKNOWN до OPS-1.

## Колонки и теги

Офлайн-дополнение 2026-12-13, P53 readers: **CODE_VERIFIED** — общий
whole-snapshot selector отделяет доверенный primary material от legacy UNKNOWN
и проверяет глобальных владельцев. Его потребители — S8/formats/portfolio,
API detail/list/preview/trace/dashboard, distribution; S12/S3/S4/S7 проверяют
версию и размер доверенной выборки у metric-derived lessons. Старые значения
ChannelStat в API сохраняют UNKNOWN. Дневной producer очищает устаревшие
ERR/ER при отсутствии доверенных измерений. Первый P53 full RED был
5104 passed/36 failed/33 skipped/4 xfailed/2 warnings за 995.64s из-за
fixture provenance/isolation. После исправлений зафиксирован **TEST_VERIFIED**
full GREEN: **5140 passed, 0 failed, 33 skipped, 4 xfailed, 2 warnings за
678.13s**, native exit0. Focused B/C/E ordered slice430passed/0failed/1warning/
132.97s; D API/UI145passed/0failed/1warning/26.02s. Известные тестовые
identities не являются OBSERVED или CI_VERIFIED. Writers F/G пока выключены;
исторические NULL не восстановлены. Live behavior and global scan cost UNKNOWN.
Стоимость глобальных scans на production и live learning остаются UNKNOWN;
исторические Live-observed колонки ниже не менялись.

P53 verification update, 2026-12-13: the first full reader acceptance was RED
(5104 passed, 36 failed, 33 skipped, 4 xfailed, 2 warnings/995.64 s). Root traced
all failures to test fixtures and isolation; no live evidence was inferred.
After test-only repairs, the ordered B/C/E slice is **430 passed, 0 failed,
1 warning/132.97 s** and the D API/UI slice is **145 passed, 0 failed,
1 warning/26.02 s**. The fresh full suite has not run yet, so combined P53 status
remains UNKNOWN. This does not alter the historical Live-observed column.

Офлайн-дополнение 2026-12-13, P50-G: `tools/measure_source_text.py`
поддерживает датированные snapshots и сравнение одной доказуемой когорты по
`source_id`/`external_id`; новые и исчезнувшие строки считаются отдельно.
Тексты, URL и идентификаторы источников в отчёт не выводятся. SQLite открывается
через URI `mode=ro`; снимок читает строки и причины отказов в одной транзакции.
Это **TEST_VERIFIED** на временных базах: `tests/test_measure_source_text.py`
вместе с `tests/test_s1_enrichment_is_wired.py` — **43 passed, 0 failed,
1.82 с** (независимый прогон координатора). Строка S1 Live-observed ниже
сохраняет прежний замер; реальные новые before/after данные — **UNKNOWN**.

Подготовка отчётов оператором (здесь не выполнялась):

```powershell
.venv/Scripts/python.exe tools/measure_source_text.py --db '<копия-до.db>' --snapshot --dataset-id '<одна-линия-данных>' --as-of '<время-снимка-с-часовым-поясом>' --output before.json
.venv/Scripts/python.exe tools/measure_source_text.py --db '<копия-после.db>' --snapshot --dataset-id '<одна-линия-данных>' --as-of '<время-снимка-с-часовым-поясом>' --output after.json
.venv/Scripts/python.exe tools/measure_source_text.py --before before.json --after after.json --output comparison.json
```

Порог thin — объявленный `source_enrich_min_chars` (200 по умолчанию);
если конфигурация отличается, одинаковый `--min-chars` задаётся обоим снимкам.
Usable (не менее 300 символов либо выбранного более высокого порога) — только
диагностика длины. Изменение длины не доказывает качество статьи или причинный
эффект enrichment. Fetch/redirect/paywall outcomes в схеме не сохраняются и
остаются **UNKNOWN**; гистограмма отказов относится ко всем текущим rejected
постам, без приписывания конкретной попытке enrichment. Несовместимые снимки
не дают дельт, неизвестная идентичность когорты не превращается в ноль.

| Колонка | Вопрос |
|---|---|
| Implemented | есть ли код этапа в дереве |
| Offline-tested | утверждает ли поведение этапа офлайн-тест (без сети) |
| Scheduler-reachable | вызывает ли запущенный планировщик этот код сам, по часам |
| Live-observed | есть ли строка журнала/базы/лога, доказывающая фактический прогон на ферме |

Теги ячеек (верbatim): `OBSERVED`, `CODE_VERIFIED`, `TEST_VERIFIED`,
`CI_VERIFIED`, `DOCUMENTED_ONLY`, `INFERRED`, `UNKNOWN`. Ячейка `UNKNOWN`
печатается как `UNKNOWN` — её не заполняют, чтобы таблица выглядела полной.

## Одно измерительное свойство, которое портит наивное чтение

Живая ферма крутит сборку старше базы `183daa4`: в живой базе у таблицы `posts`
нет колонок `plan_slot_at` и `plan_entry_id` (`PRAGMA table_info(posts)`), а
`meta` строк журнала пуст (`{}`), поэтому трёхсостоящие счётчики
(measured/partial/not_reported) в живой колонке не читаются. Все ячейки
`Live-observed` ниже описывают запущенную сборку, а не обещания репозитория.
Это ровно та путаница, из-за которой файл существует.

## Матрица

| Этап | Implemented | Offline-tested | Scheduler-reachable | Live-observed |
|---|---|---|---|---|
| **S1 Research** (`tgfarm/s1_sources/`) | CODE_VERIFIED — collectors.py, telegram_source.py, extract.py, enrich.py; `tguser.list_chats`/`fetch_messages` используют awaited `connect()` под `ReadOnlyClient` (P47-A) | TEST_VERIFIED — test_s1_dedup_reprints.py, test_collector_registry.py, test_source_text_extraction.py (8), test_s1_article_body_enrichment.py (9), test_s1_enrichment_is_wired.py (3), test_telegram_and_sources.py; сетевая сборка offline недостижима и закреплена strict-xfail (tests/test_autonomy_chain_offline.py:1202) | CODE_VERIFIED — job `cycle`, `tgfarm/pipeline.py:2772` (сбор за `collect=True`) | OBSERVED «до», UNKNOWN «после» — `s1_collect` ok 1626 строк, последняя 2026-11-06 13:06:55; в базе 151 источник, включено 60. Замер 2026-12-10 (read-only): 89 411 raw_items, медиана текста 91 символ, thin (<200) 89.5%, usable (>=300) 7.5%. Обогащение тела статьи P41-A и исправленный Telegram reader ещё не наблюдались в живом цикле — «после» остаётся P41-B |
| **S2 Trend Scout** (`tgfarm/s2_trends/`) | CODE_VERIFIED — `__init__.py`, `pipeline.py:1532` | TEST_VERIFIED — test_autonomy_chain_offline.py:851, :860; test_s2_trend_acceleration.py | CODE_VERIFIED — job `cycle` | OBSERVED — `s2_trends` ok 2494 строки, последняя 2026-11-06 13:08:46 |
| **S3 Topic Router** (`tgfarm/s3_router/`) | CODE_VERIFIED — `__init__.py` (plan_cluster, skip-реестр) | TEST_VERIFIED — test_router_capability.py, test_router_skips_api.py, test_pipeline.py | CODE_VERIFIED — отдельного джоба нет; вызывается из недр S4/S5: s4_generation/__init__.py:1888, s5_quality/__init__.py:487 | CODE_VERIFIED (строка заведена 2026-12-11, P43-A) — цикл пишет `s3_route` с `clusters_routed`, `drafts_generated` и `skipped` (причины отказа из реестра роутера), test_s3_route_journal.py; живой базы с этой строкой ещё нет, поэтому OBSERVED не ставится. Историческая запись: до P43-A собственной строки не было и S3 был INFERRED из `s4_generate` ok 2437 (последняя 2026-11-05 12:46:48) |
| **S4 Writer + Fact Checker** (`tgfarm/s4_generation/`) | CODE_VERIFIED — `__init__.py`, memory.py; `pipeline.py:1543` | TEST_VERIFIED — test_autonomy_chain_offline.py:1029 (провенанс черновика); test_s4_durable_format_lessons.py; `test_w28a_retry_after_budget.py` (общий лимит попытки) | CODE_VERIFIED — job `cycle` | OBSERVED — read-only БД: 2,983 `s4_generate` ok, 2 cancelled, 0 error; последний ok 2026-11-22 07:13. Исторический `farm_serve25.log` (2026-11-04—07): 128 строк `s4_generate failed after`, из них 65 ≥40 мин; рядом 73 stale-watchdog уведомления и 73 `CancelledError` traces. Это не доказывает 128 ошибок бизнес-логики; live-эффект последующего budget-fix UNKNOWN — после 2026-11-22 новых циклов нет. Частичный счётчик созданных черновиков в S3 исправлен P46-A (TEST_VERIFIED) |
| **S5 Quality Review Board** (`tgfarm/s5_quality/`) | CODE_VERIFIED — `__init__.py`; `pipeline.py:1549` | TEST_VERIFIED — test_autonomy_chain_offline.py:1046; test_quality.py, test_publish_gate_matrix.py | CODE_VERIFIED — job `cycle` | OBSERVED — `s5_quality` ok 2426, последняя 2026-11-05 12:47:11; вердикты в базе: rejected 18903 / gated 49 / scheduled 242 постов. Замер 2026-12-11 (read-only): rejected 25 481 / published 766 / gated 638 / failed 365; разбивка отказов — length 20 197, copyright 3 421, formal 978; отказы по провайдеру: offline 25 471 (97% своих же черновиков), compatible 10 из 12. Реплей композера после P42-A: VK copyright-отказы 1 764 → 44, length 10 → 0 |
| **S6 Visual** (`tgfarm/s6_visual/`) | CODE_VERIFIED — `__init__.py`, article_images.py; `pipeline.py:1560` (условно: только для прошедших гейт) | TEST_VERIFIED — test_autonomy_chain_offline.py:1072 (media-строка + файл на диске); test_article_images.py | CODE_VERIFIED — job `cycle` | OBSERVED с оговоркой — ok 529 (последняя 2026-11-05 12:49:17) против 304 строк `error` (последняя 2026-11-02 17:58); media 1637 строк: template 1436 / article_image 188 / infographic 11 / ai_art 1 |
| **S7 Publishing** (`tgfarm/s7_publish/`) | CODE_VERIFIED — `pipeline.py:1563` + publish-tick `pipeline.py:2783`; Telegram требует Bot API receipt + совпадающий `t.me` permalink, VK/Dzen — валидный URL материала; Dzen path guard отвергает вложенные пути | TEST_VERIFIED — test_autonomy_chain_offline.py:1082 (слот или hold), :1096; P47-B combined permalink/state/maintenance/gate/timeout/cancellation/retry + Dzen slice: 362 passed; полный S7/S8 integration slice: 445 passed | CODE_VERIFIED — полный цикл и отдельный job `publish-tick` каждые 5 мин | OBSERVED — `s7_publish` ok 3699, последняя 2026-11-06 13:46:20; 527 опубликованных постов, последний 2026-11-06 13:16:23; `publish_tick` ok 1298 + 3 timeout. КАВЕАТ: строка `s7_publish_due` в живой базе отсутствует (0 строк) — это имя живёт только в харнессе; поведение Due-публикации покрыто `publish_tick`-строками. Изменения permalink-гейта проверены только офлайн; live-эффект UNKNOWN; P47-F MAX: `Message.url` must validate on `max.ru`; missing/invalid link stays `unknown` with ID retained. |
| **S8 Analytics** (`tgfarm/s8_analytics/`) | CODE_VERIFIED — `__init__.py`, audit.py, portfolio.py; `tg_sync.collect_post_stats` запрашивает точные message IDs и сохраняет неполное покрытие; форматы/coverage/planner/S12 требуют те же URL-доказательства, что и S7 (порции по 500 ID) | TEST_VERIFIED — test_autonomy_chain_offline.py:1116; `test_tg_post_stats_collection.py`, `test_telegram_metrics_job.py`, `test_metrics_coverage.py`; Telegram read/coverage/freshness: 133 passed; URL-denominator/S12: 83 passed; combined S7/S8 integration slice: 445 passed | CODE_VERIFIED — job `cycle` + `_register_collector_jobs`; отдельный `telegram-post-metrics` tick сохраняет `coverage` и `missing_count` в журнале (P46-D) | OBSERVED, но голодно — `post_stats` 24 строки на 16 постов из 766 опубликованных (2.1%), последний замер 2026-11-22 07:43, сумма просмотров 12 567. P46-C/D + P47-A исправляют точный поиск старых ID, partial coverage и async session; P47-D выравнивает знаменатели по permalink-гейту. Эффект в живой базе UNKNOWN до следующего owner-started metrics tick |
| **S9 Crosspost** (`tgfarm/s9_growth/adapters.py`) | CODE_VERIFIED — `pipeline.py:1566` + job `crosspost-tick` `pipeline.py:2792` | TEST_VERIFIED — test_autonomy_chain_offline.py:1096 (журнал исходов), test_crosspost_skipped.py, test_crosspost_retry_after.py | CODE_VERIFIED — два пути: цикл и самостоятельный тик каждые 10 мин | OBSERVED — `s9_crosspost` ok 2413; crosspost_logs: vk posted 455 (последний 2026-11-06 13:16:23), dzen posted 37 (последний 2026-11-04 16:18:55), vk failed 146 (последний 2026-11-06 02:06:13, категории auth/exception) |
| **S9 Native Editorial** (`tgfarm/platform_editorial.py`) | CODE_VERIFIED — choose_native_format/adapt_payload, вызывается из `distribution.py:423` | TEST_VERIFIED — test_platform_editorial.py, test_platform_editorial_policy.py; реестр (EXECUTION_PLAN, строка S9) утверждает 15→19+ тестов — DOCUMENTED_ONLY для самих чисел | UNKNOWN — производский вызов доказан только из `api.py:3842` (ручной предпросмотр); что планировщик доходит до адаптации по часам — не установлено | UNKNOWN — атрибуции в живой базе нет: колонки адаптации в `crosspost_logs` в живой схеме отсутствуют, отдельного имени в журнале нет |
| **S10 Format Planner** (`tgfarm/s10_format/`) | CODE_VERIFIED — `__init__.py` (plan_for_cluster, plan_with_history) | TEST_VERIFIED — test_format_performance_planner.py, test_format_planner_history.py, test_evidence_gated_format_lessons.py | CODE_VERIFIED — отдельного джоба нет; вызывается из S4: s4_generation/__init__.py:1740 | OBSERVED — `post_format` заполнен на всех 22624 постах: analysis 11124 / news 7893 / stat 1833 / flash 1769 / article 5; пять `article` за месяц — измерение, а не мнение |
| **S11 Video pipeline** (`tgfarm/s11_video/`) | CODE_VERIFIED — докстринг `__init__.py` называет модуль лицензионным гейтом видео и подтверждает утверждение онбординга («S11 — это видео-конвейер»); renderer.py рядом | TEST_VERIFIED — test_video_renderer.py, test_format_video.py | CODE_VERIFIED — только опосредованно: s4_generation/__init__.py:1890 (`fetch_video_for`) и s9_growth/__init__.py:364 (`render_post_short`); отдельного джоба в `_build_scheduler` нет — grep `s11`/`video` по `pipeline.py` пуст | OBSERVED единично — ровно 1 строка `media` с kind=video (2026-11-04 18:42:55, data/video/rendered/post_*.mp4); в farm_serve25.log упоминаний видео — 0 |
| **S12 Learning** (`tgfarm/s12_learning/`) | CODE_VERIFIED — `__init__.py`; `pipeline.py:1572` | TEST_VERIFIED — test_autonomy_chain_offline.py:1129 (рекомендация обязана назвать sample size); test_learning.py, test_gate_failure_learning.py; урок с живой выборкой — strict-xfail :1255 | CODE_VERIFIED — job `cycle` | OBSERVED, но на пустоте — `s12_learning` ok 2011 (последняя 2026-11-05 12:49:39), `learning_memory` 24 строки; уроки из вовлечения читали бы 22 строки post_stats — этот путь живьём не наполняется |
| **Шов editorial plan** (`tgfarm/plan_execution.py`, между S3 и S4) | CODE_VERIFIED — build/apply/booking, `pipeline.py:2830`, :2839, :2857 | TEST_VERIFIED — test_autonomy_chain_offline.py:873, :920, :973, :1276 (бронь слота = колонка posts, не доставка); test_plan_execution_apply.py | CODE_VERIFIED — три джоба зарегистрированы, но за флагом `settings.plan_execution_enabled` (`pipeline.py:2822`); в этом замере флаг не включался | UNKNOWN — строк `editorial_plan_build/apply` и `s4_plan_booking` в живой базе 0, `editorial_plans` пуста, и даже колонок `plan_slot_at`/`plan_entry_id` в живой схеме нет: включать флаг не в чем, и читать результат негде |

## Слабое звено каждого ряда — один исполнимый шаг

- **S1** — слабое: Offline-tested (реальный сбор в strict-xfail) и «после» не
  снято. Шаг: дать collectors точку входа с инъектированным транспортом вместо
  сети; маркер tests/test_autonomy_chain_offline.py:1202 снимется сам через
  XPASS, и это и есть сигнал, не решение — решение примет координатор. Второй
  шаг — P41-B: прогнать `tools/measure_source_text.py --json` после одного
  живого цикла S1 с обогащением и сравнить thin/usable и length-отказы с
  замером 2026-12-10 (до этого обогащение — TEST_VERIFIED, не OBSERVED).
- **S2** — слабое: Live-observed по глубине (счётчики строк журнала пусты).
  Шаг: задеплоить сборку базы и после следующего цикла повторить запрос A3 —
  ждать `meta.counters="measured"` вместо `{}`.
- **S3** — слабое: Live-observed. Шаг (сделан 2026-12-11, P43-A): цикл пишет
  строку `s3_route` с `clusters_routed`, `drafts_generated` и `skipped` из
  реестра роутера, A3 наконец печатает attributable-строку. Осталось: один
  живой цикл, и ячейка станет OBSERVED — сам код до этого TEST_VERIFIED.
- **S4** — исторические отмены/длинные проходы разобраны: прежняя запись о 83 строках не совпадает с полным подсчётом текущего `farm_serve25.log` (128 строк); см. измерение 2026-12-12 ниже. Код общего budget имеет TEST_VERIFIED; эффект на live UNKNOWN до следующего запуска владельцем. Не открывать S4-логику по одним историческим строкам.
  Детализация замера 2026-12-12: `farm_serve25.log` покрывает 2026-11-04 22:35:59—2026-11-07 12:25:59 и содержит 128 строк `s4_generate failed after`; у 65 длительность не меньше 40 минут, медиана 2,525,435 ms. В том же логе — 73 уведомления о stale cycle и 73 terminal `CancelledError` traces. Совпадение чисел не доказывает взаимно-однозначную связь между строками. Read-only запрос `file:tgfarm.db?mode=ro` показывает 2,983 `s4_generate` со статусом `ok`, 2 `cancelled`, 0 `error`; последняя запись `ok` — 2026-11-22 07:13:46, последний цикл — 2026-11-22 07:44:30. Следовательно, 128 исторических строк не являются доказательством 128 ошибок логики, а эффект budget-fix на живом запуске остаётся UNKNOWN.
  Отдельный текущий дефект измерения закрыт P46-A: при ошибке последующего кластера S3 сохраняет число уже созданных S4 черновиков; RED воспроизвёл 0 вместо 2, после фикса файл `test_s3_route_journal.py` дал 4 passed.
- **S5** — слабое: разбор вердиктов (rejected 18903 без известной разбивки).
  Шаг: `SELECT reject_reason, COUNT(*) … GROUP BY 1` (A3) и зафиксировать
  топ-причину тестом на её переформулирование.
- **S6** — слабое: live-надёжность (304 error-строки). Шаг: `SELECT error FROM
  pipeline_runs WHERE stage='s6_visual' AND status='error' ORDER BY id DESC
  LIMIT 5` (A3) и сделать реджект-тест на самый свежий не-сетевой текст.
- **S7** — слабое: именование шва (живой журнал не знает `s7_publish_due`).
  Шаг: завести это имя в live-тике `_publish_tick` через `_stage` — тогда
  A2-репорт перестанет печатать «absent» против живой базы; тестов для этого у
  исполнителя нет права, шв закрывает координатор.
- **S8** — слабое: глубина live (22 метрики на 527 постов). Шаг: проверить
  авторизацию Telethon-сессии панелью фермы и повторить A3 — `post_stats`
  обязан перестать быть константой между замерами.
- **S9 crosspost** — слабое: VK failed=146 продолжает расти. Шаг: повторить
  запрос A3 через сутки и сравнить счётчик failed; рост без смены токена —
  это новый инцидент, а не «история».
- **S9 native editorial** — слабое: обе правые колонки UNKNOWN. Шаг: назвать
  production-вызов адаптации (или признать, что это ручной предпросмотр API) и
  завести атрибут исхода адаптации в журнале кросспоста; до этого любая
  строчка про «S9 работает на ферме» — DOCUMENTED_ONLY.
- **S10** — слабое: `article` выбран 5 раз за месяц. Шаг: запросом A3
  (раскладка post_format на опубликованных) измерить, отбраковывает ли правила
  article на коротких кластерах, и зафиксировать измерение тестом, а не менять
  пороги на глаз.
- **S11** — слабое: live-частота n=1. Шаг: скормить одному живому кластеру
  источник с right-media того же домена и повторить A3-запрос по `media
  kind='video'`; если гейт отказал — записать отказ как измерение стоимости
  лицензии.
- **S12** — слабое: живые выборки пусты. Шаг: закрыть S8 (метрики), затем
  A3-запрос `learning_memory` обязан показать рост sample_size — иначе этот
  ряд остаётся честным нулём.
- **Editorial plan** — слабое: UNKNOWN целиком. Шаг: после деплоя сборки базы
  включить флаг (этим документом — нет; это действие координатора) и ждать
  непустые строки `editorial_plan_build/apply` в запросе A3; до первой строки
  любая оценка этого шва — UNKNOWN, и это правильный ответ.

## Сколько ячеек стало UNKNOWN и почему это не провал

Ровно **три** ячейки печатаются словом `UNKNOWN`: S9-native × Scheduler-reachable,
S9-native × Live-observed, editorial plan × Live-observed. Причина во всех трёх
одна: в живой базе нет ни строк журнала, ни колонок схемы, которые можно
показать пальцем; поставить туда `OBSERVED` или `DOCUMENTED_ONLY` означало бы
повторить тот самый дефект мышления, против которого этот файл написан. Одна
ячейка помечена `INFERRED` (S3 × Live): косвенное доказательство есть — этап
обязан выполняться внутри `s4_generate`, — прямого (атрибутируемой строки) нет.
Слабости вроде пустых счётчиков журнала или одной live-видео-строки названы в
ячейках как оговорки к `OBSERVED`, а не задним числом: их цифры приведены
рядом, и пересъёмка A3 их проверит.

## Чего эта матрица не видела: тишина между строками (замер 2026-12-11, P43-B)

Таблица выше отвечает «работает ли этап». Она не отвечает «писал ли кто-нибудь
вообще что-нибудь», и живая база показала разницу: последняя публикация
2026-11-17 01:47:28, последняя строка `cycle` 2026-11-22 07:44:30 — **19 дней
тишины** при 766 опубликованных постах и диске C:, занятом на 99% (4.4 ГБ
свободно из 238). Ни один алерт не поднялся, и это не случайность: каждый
алерт здесь смотрит на стадию — упавшую, зависшую, ушедшую в offline-композер.
Стадия, которая не запускается вовсе, не падает.

Причина, по которой `_publication_liveness_alert` молчал, читается в коде:
он начинается с `if queued_count <= 0: return None`, а `queued_count` — это
только `status='scheduled' AND scheduled_at <= now`, то есть 3 строки. 638
`gated` в это число не входят, а отсутствие новых строк `cycle` не читает
никто. Сделанное (P43-B): `_farm_stall_alert` в `collect_alerts`, окно
`ALERT_FARM_STALL_HOURS` (по умолчанию 72 ч, отдельно от трёхчасового
`ALERT_NO_PUBLISH_HOURS`), условие «и публикаций нет, и циклов нет» — поэтому
ферма, которая крутится, но не публикует, этим алертом не называется.
**UNKNOWN**: на живой базе алерт не наблюдался; процесс не перезапускался
(AGENTS.md §1), `OBSERVED` появится только после пуска владельцем.

## Что журнал не мог объяснить до 2026-12-11 (P44-A)

Строка S8 выше говорит «голодно», и это было единственное, что можно было
сказать: все пять последних строк `s8_analytics` в живой базе несут
`{"counters": "partial", "unmeasured": ["items_in"]}` — счётчики и ничего о
причине. При этом `s8_analytics.run()` уже возвращал диагноз по каждой
площадке (`dzen_status`/`dzen_reason`, `vk_status`/`vk_reason`) именно для того,
чтобы «saved: 0» отличалось от «площадке нечего измерять»; ответ умирал на
`return`, потому что `_stage` писал только счётчики плюс `meta` вызывающего, а
цикл не передавал ничего.

Сделанное (P44-A): `_stage(..., meta_of=...)` применяет к возвращённому
значению названный по ключам помощник `_collector_outcome_meta`, и тот же
помощник подключён в тике `_metrics_learning_tick` — то есть в той задаче,
которая на этой ферме и собирает метрики. Разбивка `post_stats` по площадкам
на тот же замер: dzen 17 строк на 9 постов из 75 опубликованных, все `views=0`;
**vk 0 строк при 676 опубликованных**; telegram 7 строк, последний замер
2026-10-10. Первый живой цикл после пуска будет нести причину в собственной
строке, а не требовать чтения кода.

## Что алерт называл неправильно (замер 2026-12-11, P45-A)

`editorial_review_backlog` — единственный алерт, который срабатывал на живой базе
все 19 дней тишины, — говорил «N постов ожидают редакционного одобрения». На
живой базе `TGFARM_APPROVAL_REQUIRED=false`: ничего не ждёт одобрения. 638
`gated` постов лежат в `vk_misc_ru`, а все 60 последних строк `publish_tick`
несут `reason: gated` с `gates: {daily_cap: …}`. То есть алерт называл
выключенного держателя очереди и молчал о настоящем — дневном капе площадки
(3/день), из-за которого разгрузка 638 постов заняла бы 213 дней.

Возраст той очереди (read-only): 196 постов старше 30 дней, 442 — от 14 до 30,
ни одного моложе недели; `scheduled_at` не выставлен ни у одного из 638. Счётчик
строк этого не показывал: «занято» и «не разгружается» выглядели одинаково.

Сделанное: причина берётся из журнала (`publish_tick` → `decision.gates`), фраза
об одобрении появляется только при `approval_required=True`, а возраст головы
очереди попадает в сообщение. Закрыто тестами предиката и шва; **UNKNOWN** —
живое сообщение не наблюдалось, процесс не перезапускался.

## Приложение A — как переснять матрицу

Все команды читали; ничего не запускается на запись, база открывается строго
`mode=ro`. Консоль Windows в cp1252 не печатает кириллицу — вывод перенаправлять
в файлы с `PYTHONIOENCODING=utf-8` (как ниже) или писать в файл
`encoding="utf-8"`.

A0. База и дерево:
```bash
git rev-parse HEAD        # ожидается 183daa4 или потомок
```

A1. Офлайн-цепочка (реально прогоняется, 3.5 с):
```bash
PYTHONIOENCODING=utf-8 python -m pytest tests/test_autonomy_chain_offline.py -q --tb=line
# замер этого сеанса: 17 passed, 4 xfailed
```

A2. Отчёт по цепочке против живой базы (только чтение):
```bash
PYTHONIOENCODING=utf-8 python tools/autonomy_chain_report.py \
  --db "C:/Users/Administrator/Desktop/ai/Tggruup/tgfarm.db" \
  --run-id b33eee8584          # последний полный цикл на момент замера
```
До правки `4f1d6c4` этот же запуск печатал «s1_sources … absent» рядом со
строкой `s1_collect ok` — так выглядит потерянный этап в отчёте.

A3. Read-only зонды базы (заменить путь и выполнить `sqlite3 "file:...?mode=ro"`):
```sql
SELECT stage, status, COUNT(*), MAX(created_at) FROM pipeline_runs GROUP BY 1,2;
SELECT status, COUNT(*) FROM posts GROUP BY 1;
SELECT coalesce(post_format,'NULL'), COUNT(*) FROM posts GROUP BY 1;
SELECT kind, COUNT(*) FROM media GROUP BY 1;
SELECT platform, status, COUNT(*), MAX(created_at) FROM crosspost_logs GROUP BY 1,2;
SELECT COUNT(*) FROM post_stats; SELECT COUNT(*) FROM learning_memory;
SELECT COUNT(*) FROM editorial_plans;   -- и строки editorial_plan_* журнала: 0
PRAGMA table_info(posts);                -- план-колонок в живой схеме нет
SELECT name FROM sqlite_master WHERE type='table' AND name='videos'; -- пусто
```

A4. Живой лог:
```bash
grep -c "s1_collect\|s2_trends\|s4_generate\|s5_quality\|s6_visual\|s7_publish\|s8_analytics\|s9_crosspost\|s12_learning" farm_serve25.log   # 5300
grep -o "stage [a-z0-9_]* failed" farm_serve25.log | sort | uniq -c                                                                          # s4_generate 83, s5_quality 14
grep -ci "video" farm_serve25.log   # 0 — S11 в этом запуске не звучал
```

A5. Прошиться по швам кода:
```bash
grep -n "_stage(result" tgfarm/pipeline.py
grep -n "add_job" tgfarm/pipeline.py
grep -n "s10_format\|s11_video" tgfarm/s4_generation/__init__.py tgfarm/s9_growth/__init__.py
```

A6. Машинная проверка языка этого файла (репозиторий дважды ловил CJK и
латинские слова внутри русского текста):
```bash
python -c "import io,re,sys; t=io.open('docs/READINESS_MATRIX.md',encoding='utf-8').read(); sys.stdout.write(str(len(re.findall(r'[\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7ff]', t))))"
# ожидается 0
```
P53 final full verification update, 2026-12-13: the frozen full reader suite is
**TEST_VERIFIED**, 5140 passed, 0 failed, 33 skipped, 4 xfailed, 2 warnings in
678.13s (native exit0, wrapper wall682.27s). Durable log/exit marker are kept
under %TEMP%/tgfarm-acceptance-20261213. P53-B/C/D/E have coordinator integration
acceptance. The P53-F Telegram writer is in local TDD implementation; no live
collection, production write or account result was observed. P53-G is BACKLOG
behind F. The live-observed columns remain unchanged; global ownership scan cost,
production metric origins and live learning quality are still UNKNOWN.

