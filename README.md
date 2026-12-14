# Система приёма лабораторных работ

Реализованы этапы А и Б лабораторных работ 1–4 по траектории Python Core.

## Что реализовано

- пакет в `src`-layout с неизменяемым dataclass `Submission`;
- строгий разбор JSON/JSONL и валидация схемы;
- ISO-8601 timestamp с обязательной таймзоной;
- явная валидация AI-декларации (`used=true` требует непустого `description`);
- идемпотентный приём в памяти: дубликат (тот же id и тот же хеш) и конфликт (тот же id, другой хеш);
- CLI `lab-import import <file.jsonl>`, который продолжает работу после битых строк.
- синхронный контракт `Analyzer` и `AnalysisReport`;
- `LengthAnalyzer` и `TemplateAnalyzer`;
- JSONL- и in-memory-источники сдач;
- явный реестр фабрик анализаторов и `AnalysisService`.
- потоковый token-baseline сходства с 3-граммами и Jaccard;
- AST-представление с последовательной нормализацией имён;
- сравнение пар одного задания и top-k без self-match;
- отдельная отметка `same_student` для повторных версий;
- evidence с диапазонами исходного кода для token/AST и шаблонов;
- явный статус недостатка данных.
- воспроизводимый корпус ЛР2Б: 30 сдач, 40 размеченных пар и split dev/test;
- подбор порога на dev, confusion matrix, precision/recall/F1 и error analysis;
- профиль wall time и peak memory для 100, 1000 и 5000 записей.
- ограниченный исполнитель `AnalysisJob` на `ThreadPoolExecutor`: лимиты очереди
  и параллельности, статусы, тайм-аут, кооперативная отмена и сбор ошибок;
- CLI пакетного запуска анализа и измерение последовательного, потокового и
  процессного исполнения.
- этап А ЛР4: классификация ошибок анализатора, ограниченные повторы временных
  ошибок с backoff и jitter, SQLite-восстановление CLI-конвейера, отдельные
  диагностические отчёты и структурированные безопасные журналы.
- этап Б ЛР4: ручные решения преподавателя отдельно от автоматических отчётов,
  история решений в SQLite, выдача отчёта студенту, plugin-контракт и
  резервное копирование/восстановление базы.

## Запуск

Windows PowerShell:

```text
python -m venv .venv
(если PowerShell: Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass)
.venv\Scripts\Activate.ps1
python -m pip install -e .
python -m pip install pytest
lab-import import submissions.jsonl
python -m pytest -v
```
Linux / macOS

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python -m pip install pytest
lab-import import submissions.jsonl
python -m pytest -v
```

## Отчёт CLI

```json
{"accepted": 2, "duplicate": 1, "errors": [{"code": "invalid_json", "field": null, "line": 2, "message": "invalid JSON: Expecting property name enclosed in double quotes"}]}
```

## Структура

- `models` — Submission, AiDeclaration;

- `analysis` — Assignment, Evidence, AnalysisReport, Analyzer и AnalysisContext;

- `analyzers` — LengthAnalyzer и TemplateAnalyzer;

- `sources` — SubmissionSource, JsonlSubmissionSource, InMemorySubmissionSource и контекст заданий;

- `registry` — AnalyzerRegistry и default_registry;

- `analysis_service` — AnalysisService, выбирающий анализатор через реестр.

- `similarity` — token/AST-признаки, сравнение пар и top-k-кандидаты.

- `experiments` — генерация корпуса, оценка методов и профилирование.

- `jobs` — модель `AnalysisJob` и ограниченный исполнитель.

- `job_repository` — контракт `AnalysisJobRepository` и потокобезопасная in-memory реализация;

- `sqlite_repository` — SQLite-хранилище сдач, заданий, отчётов и событий статуса ЛР3Б.
- `diagnostic_reports` в SQLite — диагностики выполнения, отдельно от итоговых
  отчётов анализа.

- `errors` — IntakeIssue (code/field/message), IntakeError и потомки (ParseError, ValidationError, ConflictError);

- `parser` — разбор JSONL-строки и валидация схемы, расчёт content_hash;

- `repository` — протокол SubmissionRepository + in-memory реализация;

- `service` — IntakeService (политика дубликатов/конфликтов), AcceptanceResult;

- `cli` — argparse, import_jsonl, печать JSON-отчёта.

Доменный слой не читает stdin и не ходит в HTTP. Intake использует
`SubmissionRepository` с in-memory реализацией; SQLite-репозиторий, добавленный
в ЛР3Б и расширенный в ЛР4А, хранит сдачи, задания анализа, итоговые отчёты и
диагностики, не меняя существующий intake.

## Лабораторная работа 2, этап А

Token-baseline исключает комментарии и служебные токены, строит множество
токеновых 3-грамм и вычисляет Jaccard. Если объединение признаков пустое,
результат имеет `score=null` и статус `insufficient_evidence`. AST-метод
нормализует имена в порядке первого появления; это уменьшает влияние
переименования, но не доказывает происхождение решений. Индекс полного корпуса
на этом этапе не создаётся: потоковый источник уменьшает память чтения, однако
поиск top-k хранит переданный набор кандидатов.
Повторная версия того же студента не отбрасывается, но помечается
`same_student=true`; сдачи другого задания исключаются. Для корректного
прямого сравнения две сдачи должны иметь один `assignment_id`.

## Ограничения нормализации AST:
- порядок первого появления важен: `a, b` и `b, a` дадут разные `name_0`/`name_1`,
  даже если смысл тот же;
- встроенные имена (`print`, `len`) тоже нормализуются — перекрытие встроенного
  имени и обычное использование могут совпасть;
- атрибуты (`obj.attr`) и строковые литералы (`"hello"` vs `"world"`) не
  нормализуются — различаются;
- нормализуются `Name`, `arg`, `FunctionDef`/`AsyncFunctionDef`/`ClassDef`;
  имена в других конструкциях (например, ключевые аргументы вызова) — нет;
- позиции (`lineno`/`col_offset`) выбрасываются в `_freeze_ast`, чтобы
  форматирование не влияло на сравнение структуры.

## Расход памяти:
- `CodeFeatures`: `frozenset` 3-грамм — O(число токенов) на сдачу (каждая
  3-грамма — кортеж из 3 строк); `template_lines` — O(число шаблонных строк);
- `AstFeatures`: кортеж `_freeze_ast` — O(число узлов AST) на сдачу;
- `top_k_similar` строит `SimilarityResult` для всех кандидатов (O(n) на
  переданный набор), потом сортирует — полный перебор, память O(n) на набор;
- полный индекс корпуса не создаётся; потоковое чтение уменьшает память
  чтения, но не делает полный индекс константным по памяти.

Корпус 30 сдач / 40 пар и split dev/test по `family_id` входит в этап Б и
находится в `data/lab2`.

## Лабораторная работа 2, этап Б

Корпус создаётся детерминированно с seed `20261117`:

```powershell
python -m lab_system.experiments generate data/lab2 --seed 20261117
python -m lab_system.experiments evaluate data/lab2
python -m lab_system.experiments profile data/lab2 --repeats 3
```

То же доступно через установленную команду:

```powershell
lab2-experiment generate data/lab2 --seed 20261117
lab2-experiment evaluate data/lab2
lab2-experiment profile data/lab2 --repeats 3
```

`manifest.json` хранит `family_id`, происхождение и split каждой сдачи.
`pairs.jsonl` хранит `derivation_relation` и `template_only`. Внутри каждого
split семейства не пересекаются: производные одной работы не попадают
одновременно в dev и test.

На dev выбирается порог, максимизирующий F1 для сигнала
`review_required = score >= threshold`; test используется только после выбора
порога. Результаты сохраняются в `evaluation.json`, а измерения — в
`profile.json`. Набор синтетический и малый, поэтому полученные метрики не
переносятся на реальные студенческие работы.

Выполнена оптимизация token-baseline: в одном сравнении признаки каждой
сдачи строятся один раз и переиспользуются для template evidence и Jaccard.
В `profile.json` сравниваются reference-реализация старого пути с повторной
токенизацией и текущий оптимизированный путь. Это воспроизводимый benchmark
до/после, а не запуск старого git-коммита. Для каждого сохранены три замера
wall time и топ функций `cProfile`; checksum score должен совпасть. Дополнительно указаны Python,
платформа, CPU, seed и параметры. Основные замеры используют `tracemalloc`;
конкурентность не используется.

Для текущего seed token получил на test F1 `0.857`, с тремя реальными
ошибками (один FN и два FP); к ним добавлен отдельный типовой пример общего
разрешённого шаблона. AST получил F1 `1.0`, поэтому в его error analysis
явно записана оговорка об отсутствии ошибок и показаны типовые случаи, включая
разрешённый шаблон. В benchmark 1000 пар median wall time составил примерно
`147.51 ms` до и `83.51 ms` после; число вызовов `extract_code_features`
снизилось с 4000 до 2000, а checksum score совпал. Это замер конкретной
машины и синтетического набора, не гарантия ускорения на всех данных.

### Интерпретация результатов и ограничения

- **Почему score не доказывает нарушение:** он измеряет только выбранную
  токеновую или структурную близость. Общие требования, шаблоны, короткие
  решения и учебные идиомы могут давать совпадения. `review_required` означает
  только необходимость человеческой проверки, а не вердикт.
- **Где возможна утечка данных:** если варианты одной исходной работы или одного
  `family_id` окажутся и в dev, и в test, test перестанет быть независимым.
  Поэтому split задаётся на уровне family, и пары должны целиком принадлежать
  split обеих своих семей. Также нельзя выбирать порог или менять алгоритм,
  ориентируясь на test-метрики.
- **Какие выводы нельзя делать по малому корпусу:** синтетические метрики не
  оценивают качество на реальных студенческих работах и не позволяют заключать
  о распространённости нарушений. Результат зависит от набора примеров,
  генератора, seed и простоты синтетических семейств.
- **Изменение конфигурации:** разрешённые строки задаются в
  `assignments.json`. Добавление нового шаблона меняет шаблонные evidence и
  может изменить score/метки для соответствующих пар. Это проверяется тестом
  без изменения кода анализатора.

## Формат входных данных

```json
{
  "submission_id": "sub-1",
  "assignment_id": "lab-1",
  "student_id": "student-1",
  "submitted_at": "2026-11-12T12:00:00+03:00",
  "text": "Explanation",
  "code": "print('ok')",
  "ai_declaration": {"used": false, "description": ""}
}
```

Если `used` равно `true`, `description` не должно быть пустым. Повторяющийся идентификатор с тем же каноническим содержимым является дубликатом, а с другим содержимым — конфликтом.

## Проверка воспроизводимости

Проверено, что пакет устанавливается как обычный (`pip install`)
в отдельном venv **вне** исходного каталога, и CLI работает оттуда.

### Команды

```powershell
mkdir E:\clean_test
cd E:\clean_test
python -m venv venv
venv\Scripts\Activate.ps1
pip install E:\Python_мага\main_lab
lab-import --help
python -c "import lab_system; print(lab_system.__file__)"
```

### Результат

```bash
PS E:\Python_мага\main_lab> cd E:\clean_test
PS E:\clean_test> python -m venv venv
PS E:\clean_test> venv\Scripts\Activate.ps1
(venv) PS E:\clean_test> pip install E:\Python_мага\main_lab
Processing e:\python_мага\main_lab
  Installing build dependencies ... done
  Getting requirements to build wheel ... done
  Preparing metadata (pyproject.toml) ... done
  Building wheel for lab-submission-system (pyproject.toml) ... done
  Created wheel for lab-submission-system: filename=lab_submission_system-0.1.0-py3-none-any.whl size=6599 sha256=9bed36d1df8ff85eede22ac03f3064873b3a598610f8e5e3f9cb9f6cfc6fc39c
  Stored in directory: ****************************************************************************
Successfully built lab-submission-system
Installing collected packages: lab-submission-system
Successfully installed lab-submission-system-0.1.0

[notice] A new release of pip available: 22.3.1 -> 26.3
[notice] To update, run: python.exe -m pip install --upgrade pip
(venv) PS E:\clean_test> lab-import --help
usage: lab-import [-h] {import} path

Import laboratory submissions from JSONL

positional arguments:
  {import}
  path

options:
  -h, --help  show this help message and exit
(venv) PS E:\clean_test> python -c "import lab_system; print(lab_system.__file__)"
E:\clean_test\venv\lib\site-packages\lab_system\__init__.py
```

## Тесты

```powershell
python -m pytest -v
```
Набор тестов покрывает этапы А и Б ЛР1, этапы А и Б ЛР2, этапы А и Б ЛР3 и
этапы А и Б ЛР4.
Запустить его можно командой `python -m pytest -v`.

- `Покрыто:` 
### Этап А 1 лаборатная 
валидный импорт, неизменность входа (deepcopy), timestamp без зоны, пустой student_id, неверный тип student_id, лишнее поле, битый JSON, дубликат, конфликт, продолжение импорта после битой строки, AI-декларация (5 случаев: не объект, лишнее поле, used не bool, description не строка, used=true без описания), ручная проверка: пакет устанавливается в чистое окружение

### Этап Б 1 лаборатная 
analyzer_id + analyzer_version для Length и Template; LengthAnalyzer — score=None, similarity=None, rubric_feedback с числами, evidence с диапазоном; TemplateAnalyzer — similarity=1.0 + точная строка + «разрешённое», нет совпадений - 0.0, (), «не найдено»; реестр + AnalysisService без ветвления; оба источника дают тот же Submission; файл закрыт при early stop и при ошибке; номер строки в ошибке JSONL; unknown_assignment + field="assignment_id"; третий анализатор без правки AnalysisService; ошибка анализатора пробрасывается; реестр: неизвестный create - KeyError, дубликат register - ValueError.

### Этап А 2 лаборатная
token: комментарии/служебные исключены; точная копия - 1.0; пустые признаки - None;
SyntaxError/TokenError - insufficient_evidence + error; AST: нормализация имён
(переменные, функции) - 1.0, разные структуры - 0.0; шаблон - template_only +
evidence + «не нарушение»; top-k: self/другое задание исключены, same_student
помечен, сортировка (0.0 выше None), bound; unknown method / negative top_k -
ValueError; разные assignment_id - ValueError.

### Этап Б 2 лабораторная
корпус 30 сдач и 40 пар, минимум 5 пар с шаблоном, 10 уникальных family_id, семейства dev и test не пересекаются, split пары совпадает со split обеих сдач, 20 пар с derivation_relation; отчет содержит оба метода token и ast, версию отчета и среду (python, platform, cpu), порог в диапазоне от 0 до 1, матрицу ошибок и f1, пометку при нуле ошибок, минимум 3 примера в анализе ошибок и хотя бы один с шаблоном; добавление нового шаблона в конфигурацию меняет template_only с False на True; оптимизация не меняет score (результат старого и нового пути совпадает); искусственные ложноположительные и ложноотрицательные результаты помечаются как реальные ошибки, а интерпретации различаются (упоминание шаблона для FP, слово «Пропуск» для FN); профиль содержит версию отчета, среду, cProfile до и после, score_invariant=true, число вызовов extract_code_features снизилось с 4000 до 2000, контрольные суммы score совпадают.

### Этап А 3 лабораторная
20 заданий при concurrency_limit=3 выполняются с максимум тремя активными анализаторами; очередь не превышает concurrency_limit + queue_limit, излишек получает rejected; отмена проверена до старта и во время работы; cooperative adapter получает cancellation event; timeout переводит задачу в timed_out; ошибка адаптера сохраняется в результате и не останавливает остальные задания; отчет содержит идентификаторы/хеши/attempt_no/status/timestamps; CLI возвращает JSON-статусы; executor закрывается через context manager; benchmark считает wall time, throughput и ошибки для thread/process моделей.

### Этап А 4 лабораторная
Transient-ошибка повторяется не больше max_attempts с проверяемыми backoff/jitter;
permanent-ошибка не повторяется; диагностика содержит безопасные структурированные
поля и хранится отдельно от AnalysisReport; сбой plugin не препятствует завершению
других заданий; `running`-задача восстанавливается после повторного старта CLI;
уже сохранённый итоговый отчёт не обрабатывается повторно и не дублируется.

## Лабораторная работа 3, этап А

`AnalysisJobExecutor` адаптирует синхронный `AnalysisService` к ограниченному
исполнению на `ThreadPoolExecutor`. Одновременно работают не более
`concurrency_limit` анализаторов; суммарная вместимость включает работающие и
ожидающие задачи и равна `concurrency_limit + queue_limit`. Избыточная
постановка получает статус `rejected`, исходная `Submission` не меняется.
JSONL batch сохраняет результаты в памяти в рамках одного запуска; persistent
CLI этапа Б использует SQLite без изменения контракта анализатора.

Каждое задание хранит `job_id`, идентификатор и хеш сдачи, анализатор, хеш
конфигурации, номер попытки, статус и временные отметки. Терминальные статусы:
`succeeded`, `failed`, `cancelled`, `timed_out` и `rejected`. Выбранная политика
ошибок — collect-errors: ошибка одного адаптера попадает в результат этого
задания, остальные продолжают работу. Тайм-аут/отмена сигнализируют
`threading.Event`; пользовательский синхронный адаптер должен периодически
проверять этот сигнал, чтобы остановиться во время работы. Обычный Python-поток
невозможно принудительно прервать безопасным способом; закрытие исполнителя
дожидается возврата адаптера. На этапе Б сдачи, задания, отчёты и история
переходов сохраняются в SQLite.

Запустить пакет из JSONL и вывести итоговые статусы:

```powershell
lab-jobs submissions.jsonl --assignments assignments.json --analyzer template `
  --concurrency-limit 3 --queue-limit 20 --timeout 30
```

Для имеющихся `assignments.json` допустимо также `--analyzer length`.
Проверить накладные расходы последовательного и конкурентного запуска:

```powershell
lab-jobs-benchmark --tasks 20 --workers 3 --io-delay 0.01 --cpu-iterations 2000000
```

Benchmark сравнивает последовательную обработку с потоками на моделируемом
задерживающемся адаптере и с процессами на CPU-нагрузке. Он показывает wall
time, throughput и число ошибок; ускорение не гарантируется. Для собственного
кода отмену можно запросить через `executor.cancel(job_id)`, а `with` гарантирует
закрытие пула при выходе. Сам пакетный CLI использует потоки; process pool в
benchmark нужен для отдельного измерения вычислительной нагрузки, а не является
автоматическим переключением исполнителя.

## Лабораторная работа 3, этап Б

SQLite: атомарное сохранение сдачи и задания, idempotency key (повтор одинакового
запроса возвращает ту же задачу, другая нагрузка даёт конфликт), отчёт вместе со
статусом `succeeded` в одной транзакции, журнал переходов, повторное открытие
БД. Повторная попытка после `failed` — отдельная задача с новым ключом и
увеличенным `attempt_no`; исходная запись остаётся в истории. Для успешной
задачи отчёт обязателен.

Постоянные команды используют одну SQLite-БД; `--db` можно ставить перед
подкомандой. `submit` принимает один JSON-файл сдачи, сохраняет его как
`queued`, а `analyze` забирает ожидающие задачи и применяет текущую
конфигурацию заданий. Если хеш конфигурации изменился после постановки, анализ
останавливается с явной ошибкой вместо использования другой конфигурации.
Пример сквозного запуска:

```powershell
lab-jobs --db data\lab3.sqlite submit submission.json `
  --assignments assignments.json --analyzer length --idempotency-key request-001
lab-jobs --db data\lab3.sqlite analyze --assignments assignments.json
lab-jobs --db data\lab3.sqlite status
lab-jobs --db data\lab3.sqlite report <job_id>
```

Для повторной постановки после `failed` указывается исходный job id и новый
ключ. Повтор допускается только для того же содержимого сдачи, анализатора
и конфигурации; с этапа ЛР4А CLI отклоняет повтор permanent-ошибки и разрешает
явный повтор только для временной диагностики (или старой задачи без диагностики):

```powershell
lab-jobs --db data\lab3.sqlite submit submission.json `
  --assignments assignments.json --analyzer length `
  --idempotency-key request-002 --retry-of <failed_job_id>
```

`status <job_id>` также возвращает журнал переходов. `status` и `report`
читают данные из БД независимо от процесса, который создал задачу; повторное
открытие сохранённого отчёта после перезапуска поддерживается. Автоматическое восстановление задач, прерванных посреди CLI-обработки, не
входило в этап ЛР3Б и добавлено отдельно как основное требование ЛР4А.
In-memory batch из этапа А сохранён для совместимости:
`lab-jobs submissions.jsonl ...` продолжает работать.

Проверки этапа Б включают idempotency и конфликт, round-trip после повторного
открытия БД, rollback при ошибке вставки отчёта, сохранение предыдущей попытки,
а также CLI-команды в разных вызовах с общей БД.

## Лабораторная работа 4, этап А — надёжность CLI

Исполнитель различает временные и постоянные ошибки. Только исключения,
классифицированные как временные (`TransientAnalysisError`, `TimeoutError`,
`ConnectionError`), повторяются внутри одного задания; постоянная ошибка
завершает задание без автоматического повтора. Число попыток ограничено
`--max-attempts` (по умолчанию 3), задержка растёт экспоненциально и включает
jitter. Политика принимает управляемые источник случайности и ожидание, чтобы
тесты проверяли повторы детерминированно. Явные пользовательские повторы через
`--retry-of` также запрещены для диагностики, помеченной как permanent.

Persistent-команда `analyze` сначала восстанавливает незавершённые `running`
записи из SQLite: если лимит попыток исчерпан, задача становится `failed`;
иначе она возвращается в очередь и продолжается с сохранённого счётчика
попыток. Запись итогового отчёта и состояния `succeeded` выполняется одной
транзакцией, а `analysis_reports.job_id` не допускает более одного итогового
отчёта на задачу. Поэтому повторное открытие CLI не затирает историю и не
создаёт копию уже сохранённого результата. Отчёт отдельного сбоя не заменяет
итоговый отчёт:

```powershell
lab-jobs --db data\lab4.sqlite analyze --assignments assignments.json `
  --max-attempts 3
lab-jobs --db data\lab4.sqlite diagnostics
lab-jobs --db data\lab4.sqlite diagnostics <job_id>
lab-jobs --db data\lab4.sqlite status <job_id>
lab-jobs --db data\lab4.sqlite report <job_id>
```

Для одной временной ошибки диагностика записывается на каждую попытку; после
перехода в терминальный статус последующие задания продолжают обработку.
Structured log records содержат correlation/job ID, логическую и фактическую
попытки, статус, длительность, код ошибки и версию анализатора, но не полный
код сдачи, токены или текст исключения. CLI-команда `diagnostics` выдаёт
структурированные диагностические записи, а `report` — только успешный
финальный `AnalysisReport`.

**Краткая заметка о выпуске 4А:** CLI-конвейер теперь восстанавливает работу из
SQLite, ограничивает повторы временных сбоев и хранит диагностику отдельно от
результатов анализа. Контракт анализатора и пользовательские данные сдачи не
изменены.

Acceptance-тесты этапа проверяют ограниченный retry/backoff/jitter,
неповторение permanent-ошибки, изоляцию отказа plugin от других заданий,
восстановление `running`-задачи, сохранение единственного итогового отчёта и
отдельное хранение диагностики.

## Лабораторная работа 4, этап Б — ручная проверка и релиз

### Решение преподавателя

`TeacherDecision` хранится отдельно от автоматически сформированного
`AnalysisReport`. Решение связано с каноническим отчётом по `report_id`
(в SQLite-реализации он соответствует `job_id` успешного анализа) и содержит
идентификатор преподавателя, исход, причину и время создания. Поддерживаются
исходы `no_issue`, `needs_clarification` и `policy_violation`; для
`policy_violation` обязательна непустая причина.

Решения добавляются в историю, а не заменяют предыдущие: два решения по одному
отчёту сохраняются как две отдельные записи. Анализатор не создаёт
`TeacherDecision` автоматически. Репозиторий не позволяет записать решение для
отсутствующего отчёта.

Основные команды persistent CLI:

```powershell
lab-jobs --db data\lab4.sqlite submit submission.json `
  --assignments assignments.json --analyzer length `
  --idempotency-key release-request-001
lab-jobs --db data\lab4.sqlite analyze --assignments assignments.json
lab-jobs --db data\lab4.sqlite report <job_id>
lab-jobs --db data\lab4.sqlite decision <job_id> `
  --teacher-id teacher-01 --outcome needs_clarification `
  --rationale "Уточнить источник цитаты."
lab-jobs --db data\lab4.sqlite decisions <job_id>
lab-jobs --db data\lab4.sqlite student-report <submission_id>
```

`student-report` формирует локальное представление отчётов и решений для
указанного `submission_id`; диагностические записи в него не включаются.
Команда не реализует аутентификацию или разграничение доступа: для
защищённого доступа потребовался бы отдельный backend.

### Plugin-контракт и SQLite backup/restore

Публичный контракт `Analyzer` позволяет зарегистрировать дополнительный
анализатор через `AnalyzerRegistry`, не добавляя ветвление в `AnalysisService`.
Контрактный тест запускает plugin через executor и проверяет, что выполнение
анализа само по себе не создаёт решение преподавателя.

SQLite backup/restore переносит сохранённые результаты и историю решений:

```powershell
lab-jobs --db data\lab4.sqlite backup --to backups\lab4.sqlite
lab-jobs --db data\restored.sqlite restore --from backups\lab4.sqlite
lab-jobs --db data\restored.sqlite report <job_id>
lab-jobs --db data\restored.sqlite decisions <job_id>
```

Restore заменяет целевую базу. Во время восстановления в неё не должны
записывать другие процессы. Приёмочный тест проверяет, что после backup/restore
восстанавливаются канонический отчёт и история решений.

### Приёмочные проверки этапа

В `tests/test_release.py` проверяются:

- plugin-контракт и отсутствие автоматического `TeacherDecision`;
- обязательная причина для `policy_violation`, добавление двух решений без
  перезаписи истории и доступность истории в `student-report`;
- отказ в добавлении решения без существующего канонического отчёта;
- сохранение отчёта и решений после SQLite backup/restore.

Подтверждённый прогон из консоли:

```powershell
python -m pytest tests\test_release.py tests\test_reliability.py tests\test_sqlite_repository.py -q
# 19 passed in 1.88s
python -m pytest -q
# 75 passed in 9.64s
python -m build --wheel --outdir dist
# Successfully built lab_submission_system-1.0.0-py3-none-any.whl
```

Wheel 1.0.0 успешно собран и установлен в отдельное виртуальное окружение
`E:\clean_test\.venv`, расположенное вне каталога исходников. Smoke-check
подтвердил доступность обеих CLI-команд и импорт установленного пакета из
`site-packages`.

### Проверка установки wheel 1.0.0 в чистом окружении

Предыдущий пример установки `0.1.0` подтверждает только раннюю версию пакета.
Файл wheel не хранится в Git: правила `.gitignore` исключают каталоги `dist/`
и файлы `*.whl`. После клонирования репозитория артефакт сначала собирается
локально из исходников, затем устанавливается в отдельный venv.

Команды выполняются в PowerShell из корня клонированного проекта:

```powershell
$projectRoot = (Get-Location).Path
python -m pip install build
python -m build --wheel --outdir (Join-Path $projectRoot "dist")
$wheel = Join-Path $projectRoot "dist\lab_submission_system-1.0.0-py3-none-any.whl"
$checkRoot = "E:\clean_test"
New-Item -ItemType Directory -Force $checkRoot | Out-Null
Set-Location $checkRoot
python -m venv .venv-release
.\.venv-release\Scripts\Activate.ps1
python -m pip install $wheel
python -m pip show lab-submission-system
lab-import --help
lab-jobs --help
python -c "import lab_system; print(lab_system.__file__)"
```

Фактический результат проверки в `E:\clean_test`:

```text
Successfully installed lab-submission-system-1.0.0
Name: lab-submission-system
Version: 1.0.0
Location: e:\clean_test\.venv\lib\site-packages

lab-import --help: справка CLI выведена успешно
lab-jobs --help: справка CLI и список persistent-команд выведены успешно

python -c "import lab_system; print(lab_system.__file__)"
E:\clean_test\.venv\lib\site-packages\lab_system\__init__.py
```

При повторении с командами выше путь импорта должен указывать на
`E:\clean_test\.venv-release\Lib\site-packages\lab_system\__init__.py`.