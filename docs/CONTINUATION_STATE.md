# TgFarm — continuation checkpoint

> Этот файл — краткая передача следующему инженерному циклу. Единственный подробный реестр статуса: [EXECUTION_PLAN.md](EXECUTION_PLAN.md). Для всех требований см. [MASTER_REQUIREMENTS_TRACEABILITY.md](MASTER_REQUIREMENTS_TRACEABILITY.md).

**Дата:** 2026-11-16  
**Основная ветка:** `main`  
**Последний функциональный checkpoint:** `6ada5cbff53691aa727d889f635535f07c79ad6c` (vc.ru gated auto-publisher; HEAD `db75dfa` — docs). Предыдущий: `f4b9496c6919584abb46860b95502186afedcb02`

## Что перенесено в main в этом заходе

- `e61cd3c` — backend Desktop OAuth, стабильный loopback listener, system browser, LinkedIn/TikTok/YouTube PKCE, корректный YouTube reconnect, платформенные credential flows и регрессионные тесты.
- `c81ac6a` — UI для Client ID/Secret, official docs/Redirect URI, system browser в PyWebView, Dzen flow completion, четыре независимых proof статуса платформы и восемь Desktop/OAuth тестов.
- `4ca2570` — S12 failure memory: ошибки pipeline и crosspost агрегируются отдельно, crosspost связан с конкретным каналом, secret redaction, повторное чтение идемпотентно, permanent rejection включён, сбой чтения одного источника не уничтожает данные другого.

Открытые PR #60 и #56 содержат теперь уже перенесённые изменения и должны быть закрыты как superseded после успешного CI. Не пытаться повторно вливать старые ветки.

## Текущее CI

Пользовательский main `65487de` провалил run [#43447122615](https://github.com/rpauts2/Tggruup/actions/runs/43447122615) (Linux 2 failed, Windows 3 failed) — три контракта command center. `490f21a` чинит ровно их. После интеграции W36 checkpoint `37a6202` запушен в `github` (fast-forward, без force), remote SHA сверен.

Run [#43484978287](https://github.com/rpauts2/Tggruup/actions/runs/43484978287) на `37a6202` завершён: **Linux success, Windows failure** (`18 failed, 4283 passed, 15 skipped`). 18 падений — symlink readlink NT-префикс в тест-пост-условии W36-B (локально скрыто WinError 1314 skips). Renderer поведение корректно; падало только сравнение `readlink() == foreign`.

Исправления поверх `37a6202` → checkpoint `b6dee9e`:
- `073e22f` — flaky SingleInstance lock Windows (placeholder write в loser guard; ~48% → 30/30).
- `b6dee9e` — symlink readlink `//?/` префикс (as_posix + removeprefix; no-op POSIX, assertion не ослаблен).

Локальная полная suite на `b6dee9e`: `4283 passed, 33 skipped, 4 xfailed, 0 failed`. **CI GREEN:** run [#43489547500](https://github.com/rpauts2/Tggruup/actions/runs/43489547500) на `a7e6de8` завершён — Linux `test` success, Windows success (`4301 passed, 15 skipped, 4 xfailed`); 18 symlink-случаев прошли на CI Windows, подтверждая `b6dee9e`.

## Что уже есть в UI

- Command Center и публикационная очередь.
- AI Team, Content Studio и Analytics.
- Editorial Planner: overview, execution, ожидающие брони, plan topics и revision history.
- Platform Center/Connections с раздельными статусами auth/API/destination/publish.

Старый утверждённый факт про наличие planner: не строить второй workspace. Следующие изменения должны расширять существующий контракт только если аудит покажет конкретный пробел.

## Следующие действия

1. Полная верификация текущего checkpoint `f4b9496` (+ queue `8069985`, docs) → push `github` → прочитать новый CI per-job → записать run. CI на `a7e6de8` (#43489547500) уже зелёный (Linux + Windows), подтверждает `b6dee9e`.
2. Исправить регрессии, если появятся, не переписывая UI/backend целиком.
3. При зелёном CI закрыть PR #60 и #56 как superseded, указав main commits — **только с подтверждением владельца**.
4. Техническая релизная приёмка offline: demo smoke, recovery-сценарии, autonomy chain report на temp DB, ui-visual-qa, Windows EXE артефакт + build identity.
5. Составить платформенную матрицу полевых испытаний; credentials вводятся локально, live публикации — только с отдельным согласием (OPS-1/OPS-2).
6. Пройти полный цикл S1–S12 на изолированных тестовых аккаунтах и проверить восстановление после остановки/перезапуска.
7. Проверить чистую установку Windows EXE и Linux server deployment/backup/restore.

## Ограничения

- Не менять production DB, секреты, LIVE mode и реальные публикации без отдельного подтверждения.
- Не повторять `publish_unknown` автоматически; сначала reconciliation.
- Не считать токен/сессию признаком publish-ready.
- Не считать offline smoke, мок, fixture или CI proof live-доступа.
- Не называть AI Team живым multi-agent execution без соответствующих run/traces.
- Не создавать новые ветки для каждой мелочи; пользователь предпочитает прямую работу в `main`.


## Последнее продолжение — 2026-11-13

Функциональный checkpoint: `b6dee9e4efb8a67c46b9d2dd5e6c1038a8e6ad59`.

Дополнительные коммиты после OAuth/S12 переноса:
- `389276e` — первые исправления CI: актуальные UI selectors, channel-owned Post fixtures, восстановление поведения worst_angle.
- `6aaa865` — helper `_drop_lesson` для удаления устаревшего worst_angle.
- `971bdae` — atomic Desktop lock, уникальная запись desktop.port, неизменяемый сохранённый OAuth callback port, Reddit API approval gate в UI и matrix, VK token detection; регрессионные тесты.
- `64cd0e5` — очистка S12 lessons, выпавших из 20-row window. Источник может удалять старые записи только при успешном чтении, при сбое сохранённая память остаётся.
- `65487de` — пользовательский: correct OAuth field selector и UI contract assertions.
- `490f21a` — ремонт трёх красных CI-контрактов command center: runs `limit=100`, list-safe `$$()` на connect-dialog/platform-credential, bounded retry `os.replace` в desktop.py.
- `cd600b6`/`2e2f109` → merge `b27ad52` — W36-B video provenance: disjoint rollback-бэкапы, per-destination restore с recovery; mutation-tested.
- `3705eb8`/`97a16e3`/`c602442` → merge `37a6202` — W36-C nullable rate contract: отсутствующая rate/quality остаётся None, не coerced в ноль; None исключён из denominators/baselines.
- `073e22f` — flaky SingleInstance lock Windows: placeholder write внесён в loser guard; PermissionError на byte 0 больше не крашит конкурентный старт (~48% → 30/30).
- `b6dee9e` — symlink readlink NT-префикс: тест-пост-условие W36-B сравнивает `as_posix()` со снятым `//?/`; чинит 18 падений CI Windows, скрытых локальными WinError 1314 skips.

Аудит всех пользовательских веток (4 read-only агента, content-level): уникального кода вне main не осталось; whole-branch merge запрещён (net-negative). Ничего повторно не портировалось. **Коррекция 2026-11-16:** повторный content-аудит нашёл один настоящий пробел — analytics CSS (W38-B `15c14c9`), который панель рендерит, но app.css не определял. После этого порта пробел закрыт.

CodeAnt замечания по PR #60 (4 пункта) и #56 (3 пункта) перенесены в исправления; новые regression tests покрывают эти контракты.

Текущий CI: run #43484978287 на `37a6202` завершён (Linux success, Windows failure — 18 symlink). Исправлено `073e22f` + `b6dee9e`. **CI GREEN:** run #43489547500 на `a7e6de8` завершён — Linux `test` success, Windows success (`4301 passed, 15 skipped, 4 xfailed`); 18 symlink-случаев прошли на CI Windows. Checkpoint `b6dee9e` зелёный. PR #60/#56 закрывать только с подтверждением владельца.

Открытый остаток: flaky lock и symlink-префикс ПОЧИНЕНЫ (см. выше). Локальный Windows-аккаунт без symlink privilege (WinError 1314) — 18 symlink-случаев локально SKIP, проверяются только на CI Windows; легитимный skip, но скрывает дефекты пост-условий от ревью. После зелёного CI закрыть PR #60/#56 как superseded (подтвердить перед закрытием).

## Последнее продолжение — 2026-11-16 (финальная волна к релизу)

Функциональный checkpoint: `f4b9496c6919584abb46860b95502186afedcb02`. Субагенты в этой сессии недоступны — исполнение и review-проходы последовательные, координатором; независимое субагентное ревью не выполнялось (см. [RELEASE_PLAN.md](RELEASE_PLAN.md)).

Коммиты этого захода (поверх `a7e6de8`, который уже зелёный на CI #43489547500):
- `8e31c30` — W38-A: operator-tunable дневные лимиты VK/Dzen (пользовательский WIP принят). `primary_platform_daily_cap`: explicit override → Settings (`PRIMARY_VK_DAILY_CAP`/`PRIMARY_DZEN_DAILY_CAP`, ge=1) → default {dzen:2, vk:3}; unknown = KeyError. 337 тестов контура, 8 новых.
- `15c14c9` — W38-B: analytics CSS (единственный настоящий пробел аудита веток). TDD RED 2 → GREEN 41; container-query + media fallback; 3 UI contract теста.
- `f4b9496` — W34-B: per-delivery preparation budget. Один deadline на доставку (scout/AI/rules/publish); AI-доля 0.5; timeout подготовки = failed/skipped, никогда unknown; отмена после claim → shielded failed-строка. TDD RED 4 → GREEN 20; контур 125 + 640 passed/4 xfailed/0 failed; ruff-паритет точный. Исходный отклонённый diff не интегрировался.
- `8069985` — реконсиляция очереди: W24-B FAILED→CANCELLED (superseded W24-BR), W34-B→INTEGRATED, карточки W38-A/W38-B. queue_check 49 tasks/0 problems; test_w25a_queue 43 passed.

CI: run #43489547500 на `a7e6de8` — **GREEN** (Linux test + Windows, 4301 passed/15 skipped/4 xfailed), подтверждает `b6dee9e`. Текущий локальный checkpoint `f4b9496` (+queue/docs) **ещё не запушен**: полный suite → push github → чтение нового CI per-job → запись run (задача 6 RELEASE_PLAN). Не объявлять новый checkpoint зелёным до чтения CI.

Следующее: задача 6 (верификация/push/CI), задача 7 (offline релизная приёмка), задача 8 (операторские гейты: подтверждение закрытия PR #60/#56, OPS-1/OPS-2 чек-лист, рекомендация по ротации токена, финальный отчёт). Live-публикации, production DB, секреты, LIVE mode — без отдельного подтверждения владельца не трогать.

## Последнее продолжение — 2026-11-16 (Волна A auth + Волна C vc.ru gated)

Функциональный checkpoint: `6ada5cb` (vc.ru gated auto-publisher), HEAD `db75dfa` (docs). Push `github` fast-forward `cd1faa1..db75dfa` (без force); remote SHA сверен == `db75dfae4d78a0ca87250fd66278d1d71d486022`. Субагенты в этой сессии недоступны — исполнение и review последовательные, координатором; независимое субагентное ревью НЕ выполнялось.

**Волна A (auth-апгрейды, закрыта):**
- `5a0b262` telegraph — авто-выдача access-token через `createAccount` (анонимный, без login).
- `2027845` OK (odnoklassniki) — серверный OAuth 2.0 (ключи приложения→authorize→callback→token→MD5-сессия→`users.getCurrentUser`); токен локально, не эхо в браузер; TDD 8+seam.
- bluesky AT Proto OAuth — ОТЛОЖЕН (verify-first: hosted client-metadata URL + DPoP + PKCE блокер для локальной фермы; app-password `createSession`+`createRecord` уже авто-постит).
- Docs `cd1faa1`. CI run [#43841607366](https://github.com/rpauts2/Tggruup/actions/runs/43841607366) на `cd1faa1` — **independently verified per-job: `test`=success, `windows`=success**.

**Волна C (vc.ru браузерный авто-publish, gated):**
- `6ada5cb` — `community_drafts.publish_vc_ru` + `_vc_article_url` + `s9_growth.adapters.VcRuAdapter` по образцу pikabu: rules-proof гейт, fingerprint+state-machine (preparing/submitting/published/unknown/failed), verified-session, финальная перечитка правил перед кликом, confirm по URL статьи `vc.ru/{topic}/{id}-{slug}` (редактор не считается), `unknown` без слепого повтора. 7 TDD-тестов RED→GREEN. Полный suite **4323 passed, 33 skipped, 4 xfailed, 0 failed**. Ruff-паритет HEAD=WORK (20/25/3/1), ноль новых ошибок.
- **GATED (честно, §2.1/§4):** `VcRuAdapter` НЕ зарегистрирован в `ADAPTERS`; `DRAFT_ONLY` по-прежнему `{vc_ru}`; `platforms.py` **net-zero** (без promotion). Capability vc.ru = `draft_only`, НЕ `publish`. Селекторы кнопки publish требуют LIVE-verify (операторский гейт; live-тест отложен владельцем). Promotion до `publish` сломал бы ~20 `test_maintenance_vc_rules_watch.py` (vc_ru switch-less draft-only). **Шаг активации** (после live-verify + согласия): зарегистрировать адаптер + promote CATALOG + пересмотреть rules-watch тесты.
- CI run [#43848029942](https://github.com/rpauts2/Tggruup/actions/runs/43848029942) на `db75dfa` — **GREEN, independently verified per-job:** `test`=success/completed, `windows`=success/completed, overall conclusion=success, headSha=`db75dfae4d78a0ca87250fd66278d1d71d486022`. Подтверждает vc.ru gated-код `6ada5cb` + docs `db75dfa`.

**Оставшиеся пробелы (честно `manual_upload`, auto=False; research в [PLATFORM_POSTING_RESEARCH.md](PLATFORM_POSTING_RESEARCH.md)):**
- habr/tenchat/rednote — greenfield браузерные publish-пакеты (6–8 файлов). habr auto-auth УЖЕ есть в `browser_auth` (`habr_session_id`); publish требует `community_targets` hub-support + verified WYSIWYG/hub(1–5)/tag-селекторов + 24h rate-limit + karma-eligibility. tenchat — публичного API постинга НЕТ, только BROWSER-сессия. Селекторы под LIVE-verify; capability НЕ повышается вслепую (verify-first).
- tiktok/douyin — consent-gated Direct Post / video create **УЖЕ реализованы** (`tgfarm/tiktok_publish.py` init→chunked-upload→status-poll, `tgfarm/douyin_publish.py` upload→create; endpoints `/api/posts/{id}/tiktok|douyin/prepare|publish` с per-video consent-гейтом и durable crosspost claim; 15 offline-тестов passed). `TikTokAdapter.publish()`/`DouyinAdapter.publish()`=skipped — это намеренно отключённый фоновый crosspost, НЕ отсутствие кода. capability `manual_upload` по дизайну (consent-gated, не background-auto). Live-гейт = одобрение приложения (scope video.publish) + runtime per-video согласие владельца, а не недописанный код.
- vk_clips/rutube — video browser studio (clip-specific publish-API не существует, verify-first). Честный финал: `manual_upload` + manual-пакет (`manual_drafts`) + browser-автовход + editorial-адаптация реализованы; авто-publish API отсутствует.
- twitch/whatsapp_channels/snapchat — надёжного авто-пост пути нет (twitch не текстовая лента; whatsapp Baileys неофициальный/хрупкий; snapchat allowlist/хрупкий) → честное `manual_upload` ограничение (manual-пакет + browser-автовход реализованы), не unfinished gap.

**Операторские гейты (pending, отдельное согласие):** закрытие PR #60/#56 как superseded; OPS-1/OPS-2 чек-лист полевых испытаний; рекомендация по ротации токена (факт потенциальной экспозиции зафиксирован — ротация за оператором, §9); финальное сообщение о готовности. Live-публикации/production DB/секреты/LIVE mode не трогать без отдельного подтверждения; `publish_unknown` не повторять вслепую; токен/сессия ≠ publish-ready; offline/CI ≠ live-proof.

## Блок 3 офлайн-приёмка + честная оценка остатка — 2026-11-16

**Циклы S1–S12 переподтверждены офлайн** на checkpoint `39161a2` (контур не менялся с `183daa4`; Волна A/C — auth/постинг, не циклы):
- `tests/test_autonomy_chain_offline.py`: **17 passed, 4 xfailed** (11.77s). 4 xfail — strict-xfail недостижимых офлайн звеньев (реальный сбор S1 / отправка S7 / метрики S8 / урок с живой выборкой S12); маркеры не сняты.
- Автономный харнесс на temp DB (offline-env как `conftest.py`: IMAGE_ENABLED=false, VIDEO_ENABLED=false, LLM_PROVIDERS=offline, EMBEDDING_PROVIDER=local, TGFARM_MODE=off, PLAN_EXECUTION_ENABLED=true) → `tools/autonomy_chain_report.py` run `fafe7a009b`: **terminal=held, errors=[], outbound=0, seeded 7/7**; 10 строк журнала все `ok`; `s1_collect`/`maintenance` честно **absent** (не выдуманный ноль); счётчики трёхсостоящие (measured/partial/not_reported + имена неизмеренных колонок); editorial plan 2 build+2 apply, причины названы, слоты 1/2 scheduled; posts gated=1/scheduled=1, attempts=0, crosspost vk=dry_run; post_stats=0/learning_memory=0 — честный офлайн-ноль. Записано в [READINESS_MATRIX.md](READINESS_MATRIX.md) (повторная верификация). **Live-колонки НЕ переснимались** (OPS-1, живая сборка не менялась).

**Windows EXE артефакт + build identity (Task 4B, offline-приёмка):** CI windows-job сам собирает frozen EXE (PyInstaller `packaging/tgfarm.spec`), проверяет что `build_identity.json` перенесён в `dist/TgFarm/` с hash-match (шаг бросает throw иначе) и грузит артефакт. Зелёный run [#43851040661](https://github.com/rpauts2/Tggruup/actions/runs/43851040661) на `39161a2`: лог `stamped 39161a2b0b778175bc2179e0fbcc7a3bb5c88d33 False 1.2.0` (source_sha=39161a2…, dirty=False, app_version=1.2.0); артефакт `TgFarm-Windows-39161a2b0b778175bc2179e0fbcc7a3bb5c88d33` (~96 MB, expired=false). EXE создан, identity в бандле совпадает с stamped. Это CI-доказательство сборки, НЕ live-прогон фермы.

**UI visual-QA (offline-приёмка):** workflow `ui-visual-qa.yml` dispatch на main → run [#43854086723](https://github.com/rpauts2/Tggruup/actions/runs/43854086723) на `71647bc` — **GREEN per-job** (`browser-visual-smoke`=success/completed, conclusion=success). Push-CI этот контур пропускает (env-gated), поэтому dispatch выполнен вручную для приёмки.

**Остаток Блока 2 (постинг): единственный greenfield-пробел кода — habr/tenchat/rednote; активация требует LIVE-verify (verify-first Шаг 0 в RELEASE_PLAN), отложенного владельцем. Остальные площадки реализованы (см. ниже):**
- habr/tenchat/rednote — greenfield браузерные пакеты. `community_targets.recommend_community_target` hard-refuses не-vc/pikabu (строка 767); нужны новые directory/rules readers + host allowlist + платформенные селекторы редактора (habr: хабы 1–5 + теги + WYSIWYG; generic `_fill_editor_fields` их не покрывает). Селекторы целиком неподтверждены (нет reference-реализации). Писать их вслепую и повышать capability = overstatement (§2.1/§4); vc.ru был завершаем офлайн только потому, что его draft-инфраструктура уже существовала и была проверена.
- tiktok/douyin — consent-gated Direct Post / video create **реализованы** (`tiktok_publish.py`/`douyin_publish.py` + prepare/publish endpoints с per-video consent; 15 offline-тестов passed). `adapter.publish()`=skipped — отключённый фоновый crosspost, не пробел. capability `manual_upload` по дизайну. Live-гейт = одобрение приложения + runtime per-video согласие, не недописанный код.
- vk_clips/rutube — video browser studio; clip-specific publish-API не существует (verify-first подтверждено). Честный финал `manual_upload` + manual-пакет + browser-автовход + editorial реализованы.
- twitch/whatsapp_channels/snapchat — честное `manual_upload` (нет поддерживаемого posting-API; manual-пакет + browser-автовход реализованы), не unfinished gap.

**Вывод для оператора (срез предыдущего аудита):** техническая база зелёная по CI per-job; число площадок и их capability берутся из `platform_capability.py` и исторического аудита, не из этого checkpoint. Реализованы: vc.ru gated-издатель (`draft_only` до live-verify), tiktok/douyin consent-gated Direct Post/video create, vk_clips/rutube/twitch/whatsapp/snapchat — `manual_upload` по дизайну. Habr/tenchat/rednote требуют подтверждённых редакторов и правил. На момент этого checkpoint агентские инструменты доступны; независимые code/docs reviews выполняются параллельно.
## Checkpoint 2026-12-13 - orchestrator continuation

- HEAD and `github/main`: `7037cf0` (S4 partial-draft accounting already pushed). `origin` is legacy and must never be used for push. Existing uncommitted edits belong to this orchestrated wave; preserve them.
- P46-C/D + P47-A: Telegram exact-ID metrics, explicit missing/partial coverage, scheduled journal coverage, and awaited read-only sessions implemented. Focused combined suite: `133 passed, 1 warning`; metrics journal: `18 passed`.
- P46-B/P47-B: S7 requires material URLs for VK/Dzen/Telegram; Telegram keeps Bot API Message/chat receipt and durable URL in CrosspostLog. Missing URL remains `publish_unknown` with message ID retained; no retry. Follow-up is fixing raw nested Dzen href parsing and journaling URL-less Dzen results as `unknown`.
- P47-C complete: shared bounded Retry-After parser (`tgfarm/core/retry_after.py`) used by MAX + S9; deterministic HTTP-date and overflow tests. Coordinator checks: `32 passed, 1 warning`, plus `19 passed` for Facebook/TikTok consumers; compileall and diff-check passed.
- P47-D in review: S8 formats/coverage/planner/S12/maintenance use URL evidence, with 500-ID batching. Agent suite: `83 passed, 1 warning`; combined S7/S8 suite: `445 passed`.
- Full suite (first integrated pass): `4544 passed, 33 skipped, 4 xfailed, 1 failed` in 19:59. The one failure is `test_w24m_attribution.py::test_attribution_report_sees_null_tg_message_id_as_unknowable` (observed Telegram receipt journal row adds one item to attribution denominator); P47-E owns the remaining freshness/headline-attribution/denominator readers. No other test failed.
- Existing `upstream_busy` HTTP-200 retry behavior independently verified: `11 passed`. Queue: `72 tasks, 0 problems`. Full suite must be rerun after P47-B/P47-E repairs; final green status remains UNKNOWN.
- Next: finish P47-B and P47-E in separate file scopes, rerun target suites and full pytest, compileall/JS syntax/secret scan/queue; record exact results, commit finished meanings, push only `github`, inspect CI. Do not touch production DB (except explicit mode=ro), restart serve/desktop, enable live, or publish.

## Checkpoint 2026-12-13 - integrated P46/P47 reliability wave

- P46-C/D and P47-B/C/D/E are integrated. P47-F closes the MAX publish proof gap: only the documented `Message.url` on `https://max.ru` can return `posted`; absent/invalid URL returns `unknown` with `mid` retained for reconciliation. LLM `upstream_busy` HTTP-200 envelopes retry inside the bounded call budget and do not trip the breaker.
- Verification on final code: `4573 passed, 33 skipped, 4 xfailed, 0 failed, 2 warnings` (`pytest -q --tb=line`, 360.39s); compileall, `node --check`, queue (`73 tasks, 0 problems`), and `git diff --check` passed. Secret scan exits 0; its only findings are key-shaped values in ignored `.env` lines 25 and 32.
- Independent reviews confirmed Telegram receipt rows currently tie to their primary Post and MAX unknown outcomes retain their claim. Live platform behavior and production data remain UNKNOWN; no live mode, DB writes, process restarts, or publication was used.
- Continue by checking the final docs/diff and preserve the existing worktree. Do not push without owner authorization; if a push is requested, use only `github` and inspect CI per job.
