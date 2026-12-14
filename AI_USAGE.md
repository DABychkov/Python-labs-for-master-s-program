# Использование ИИ

## Моя работа

- Разобрал ТЗ ЛР 1 и памятку `Submission`, выделил поля и правила валидации.
- Спроектировал структуру пакета (`models`, `errors`, `parser`, `repository`, `service`, `cli`) и границы слоёв.
- Реализовал валидацию (`parse_submission`, `_parse_ai_declaration`), канонизацию и `content_hash`.
- Реализовал `IntakeService.accept`: дубликат по хешу, конфликт до `save`.
- Написал CLI `import_jsonl`/`main`, настроил `src`-layout и `pip install -e .`.
- Прогнал тесты и ручные сценарии через CLI, сверил вывод с ожидаемым.
- Этап Б: реализовал `AnalysisReport`/`Evidence`/`Assignment`/`AnalysisContext`/`Analyzer` (Protocol);
- реализовал `LengthAnalyzer`, `TemplateAnalyzer` (точные строки, `similarity`, «разрешённое»), `AnalyzerRegistry` и `AnalysisService` без ветвления;
- реализовал `JsonlSubmissionSource` (контекстный менеджер, `utf-8-sig`, номер строки в ошибке) и `InMemorySubmissionSource`;
- реализовал `InMemoryAnalysisContext` (задания `Assignment`, `unknown_assignment`);
- добавил третий `_ThirdAnalyzer` для теста расширяемости;
- прогнал тесты этапа Б (15), ручные сценарии, проверку установки в чистом venv.
- ЛР 2 этап А: реализовал `similarity.py` — `CodeFeatures`/`AstFeatures`/`SimilarityResult`;
- `extract_code_features`: `tokenize` с фильтром `NAME`/`NUMBER`/`STRING`/`OP`, 3-граммы, `template_lines`;
- `extract_ast_features`: `ast.parse`, `NameNormalizer` (`Name`, `arg`, `FunctionDef`/`AsyncFunctionDef`/`ClassDef`), `_freeze_ast` без позиций;
- `compare_submissions`: проверка `assignment_id`, `template_evidence`, token - `_jaccard`, ast - `_structure_similarity`, `_similarity_evidence`, `same_student`;
- `top_k_similar`: фильтр self/другого задания, сортировка с `None` в конце (исправил `score or -1.0` - `score if score is not None else -1.0`).
- ЛР 2 этап Б: `experiments.py` — генератор корпуса 30/40 с family-split, `evaluate_corpus` (порог на dev, метрики на test), динамический `_error_analysis` (FP/FN + типовые случаи), `_interpret_result`, `profile_corpus` (wall time/peak memory, `environment`, `report_version`), `_profile_optimization` (cProfile до/после, `score_invariant`).
- Проверил FP/FN на test, пометку при нуле ошибок, отсутствие утечки family между split, неизменность score при оптимизации.
- ЛР 3 этап А: добавил `AnalysisJob` с хешами сдачи/конфигурации, номером попытки, статусом и временными отметками;
- реализовал `AnalysisJobExecutor` на `ThreadPoolExecutor`: ограничение concurrency и общей вместимости очереди, `rejected`, отмена/тайм-аут через кооперативный `threading.Event`, обработка ошибок с продолжением остальных задач;
- добавил `lab-jobs` для запуска batch из JSONL и вывода отчётов/статусов, `lab-jobs-benchmark` для сравнения последовательного, потокового и процессного запуска;
- добавил тесты для 20 заданий при concurrency=3, переполнения/отмены очереди, отмены работающей задачи, тайм-аута, ошибки адаптера, сериализации отчёта, CLI, benchmark и закрытия пула.
- ЛР 3 этап Б: реализовал `SQLiteAnalysisRepository` на стандартном `sqlite3` — таблицы сдач, задач, отчётов и событий статуса;
- вынес контракт `AnalysisJobRepository` и потокобезопасный `InMemoryAnalysisRepository`, чтобы executor не зависел от конкретного backend;
- сделал `enqueue` транзакционным и идемпотентным: одинаковый ключ с теми же хешами возвращает прежнюю задачу, иной payload даёт `IdempotencyConflict`; конфликт содержимого сдачи также не перезаписывает оригинал;
- добавил атомарную запись отчёта и `succeeded`, журнал переходов и rollback при ошибке сохранения;
- подключил persistent-команды `lab-jobs submit/analyze/status/report`; отдельные вызовы работают с одной БД, а retry после `failed` требует нового ключа, того же содержимого/анализатора/конфигурации и увеличивает `attempt_no` (в ЛР4А постоянные ошибки дополнительно запрещено повторять);
- recovery прерванной CLI-обработки не относился к этапу ЛР3Б; повтор SQLite-транзакций при конкурентной блокировке не реализовывался;
- добавил тесты на повторное открытие БД, idempotency/conflict, rollback при сбое вставки отчёта, историю попыток и сквозной CLI между отдельными вызовами.
- ЛР 4 этап А: добавил `TransientAnalysisError`, `PermanentAnalysisError`,
  `RetryPolicy` с лимитом попыток, exponential backoff+jitter и управляемыми
  ожиданием/случайностью для детерминированных тестов;
- расширил persistent SQLite recovery для незавершённых `running`-задач,
  сохранил фактический счётчик попыток, ограничил финальные повторы и оставил
  запись финального отчёта вместе со статусом `succeeded` атомарной;
- добавил отдельные `DiagnosticReport` и SQLite-таблицу диагностик, CLI-команду
  `diagnostics`, а также structured logging с correlation/job ID, попыткой,
  статусом, длительностью, кодом ошибки и версией анализатора без текста кода
  сдачи и сообщения исключения;
- запретил CLI-повтор постоянной ошибки, сохранил возможность продолжать
  обработку остальных заданий после падения plugin;
- добавил `tests/test_reliability.py` для retry-классификации, изоляции сбоя
  plugin, восстановления CLI и отсутствия повторного итогового отчёта; изменил
  тест CLI ЛР3Б для проверки запрета permanent retry.


## Помощь ИИ

- Черновики сигнатур, docstring'ов, скелета модулей.
- Подсказки по синтаксису: `Protocol`, `@dataclass(frozen=True)`, `argparse` с `type=Path`, `pathlib`, `utf-8-sig`.
- Черновики `parametrize`-тестов и фабрики `payload(**changes)`.
- Формулировки сообщений об ошибках, тексты.
- Объяснения непонятных мест (`Protocol`, `deepcopy`, `utf-8-sig`).
- Черновики `Protocol` (`Analyzer`, `AnalysisContext`, `SubmissionSource`), `AnalyzerRegistry`, `AnalysisService`.
- Подсказки по `yield from`, `@dataclass(frozen=True)` для `Evidence`/`AnalysisReport`, `contextmanager`-паттерн.
- Черновики тестов этапа Б
- Подсказки по разделению permanent/transient ошибок, bounded retry с
  backoff+jitter и внедряемыми в тестах источником случайности/ожидания.
- Черновики structured diagnostic reports, безопасных логов и SQLite recovery
  в CLI; анализ транзакционной границы итогового отчёта.
- Черновики `CodeFeatures`/`AstFeatures`/`SimilarityResult`, `_jaccard`, `_freeze_ast`, `_similarity_evidence`.
- Подсказки по `tokenize.generate_tokens(io.StringIO(...).readline)`, `ast.NodeTransformer`, `visit_FunctionDef`/`visit_ClassDef`, `frozenset(zip(...))`.
- Черновики тестов ЛР 2 .
- Объяснения `score or -1.0` (баг для `0.0`), `same_student`, ограничений нормализации
- Черновики `_profile_optimization` (cProfile, tracemalloc, score_checksum), `_environment` (platform, sys), `_error_analysis` (поиск FP/FN, типовые случаи, интерпретации), `_interpret_result`.
- Подсказки по разделению модели `AnalysisJob` и исполнительного адаптера от существующего `AnalysisService`, bounded queue, кооперативной отмены и детерминированных тестов через `threading.Event`.


## Проверено вручную

- `python -m pytest -v` — все тесты проходят; ручные сценарии через `lab-import` дают ожидаемый JSON.
- Схема и коды ошибок сверены с требованиями ЛР 1.
- «Битая строка не останавливает импорт» — интеграционный тест + ручной файл.
- «Конфликт не перезаписывает» — `raise` до `save`, тест `count == 1`.
- «Вход не изменяется» — `deepcopy` + `raw == before`.
- ЛР 1 Этап Б: `python -m pytest tests/test_analysis.py -v` — 15 passed;
- ЛР 2 этап А: `python -m pytest tests/test_similarity.py -v` — 13 passed.
- ЛР 2 этап Б: `python -m pytest tests/test_experiments.py -v` — 6 passed; корпус 30/40 сгенерирован с seed `20261117`, `evaluate` даёт F1 0.857 для token и 1.0 для AST, `profile` — wall time 147.51 ms до и 83.51 ms после оптимизации, `score_invariant=true`.
- ЛР 3 этап А: `python -m pytest tests/test_jobs.py -v` проверяет лимиты, отмену, тайм-аут, ошибки и CLI; `lab-jobs-benchmark` сравнивает потоки для задержек и процессы для CPU-нагрузки. Синхронный анализатор нельзя безопасно прервать посреди произвольного вызова: адаптер должен кооперативно проверять cancellation event.
- Контрольный benchmark на 6 задачах/3 workers (Windows, Python 3.10.10): задержки — 81.98 ms последовательно и 30.59 ms в потоках; CPU — 573.62 ms последовательно и 529.75 ms в процессах; ошибок 0. Эти цифры зависят от машины и размера задачи; в CPU-замер включён запуск пула процессов.
- ЛР 3 этап Б: до исключения углублённого уровня полный набор тестов проходил (68 passed); после удаления recovery и SQLite bounded retry тестовый запуск не удался из-за недоступности sandbox runner, поэтому финальное число passed для состояния ЛР3Б тогда не заявлялось.
- ЛР 4 этап А: проверка `problems` для изменённых файлов не выявила
  диагностик. Повторный запуск `pytest` в текущей сессии заблокирован
  окружением: Windows sandbox сообщил, что требует BaseContainer. Поэтому
  результат тестов ЛР4А и регрессионных тестов пока не подтверждён запуском.
  Проверить можно командами:

  ```powershell
  python -m pytest tests\test_reliability.py tests\test_jobs.py tests\test_sqlite_repository.py -q
  python -m pytest -q
  ```