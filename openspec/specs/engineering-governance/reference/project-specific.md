# Локальные инженерные правила

Нормативное приложение [инженерной спецификации](../spec.md): проектные ограничения, параметры и рабочие команды.

## Владельцы предметных контрактов

| Область                                                     | Нормативный владелец                                                                                                             |
|-------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------|
| Вход JPEG, анализ и переносимый план                        | [ANA-001…006](../../frame-analysis/spec.md)                                                                                      |
| Применение, отказ, восстановление и обратное переименование | [REN-001…006](../../rename-transactions/spec.md)                                                                                 |
| Пересборка, проверка и публикация MP4                       | [VID-001…008](../../video-rebuild/spec.md)                                                                                       |
| Локальный веб-интерфейс, общий сервис и состояние операций  | [WEB-001…007](../../local-web-workflow/spec.md)                                                                                  |
| Границы текущего продукта и будущие возможности             | [CTX-001/002](../../project-context/spec.md), [действующее изменение](../../../changes/plan-local-frame-enhancement/proposal.md) |

При изменении поведения исходного кода обновляются журнал изменений и документация соответствующего предметного контракта.

## Среда и зависимости

[pyproject.toml](../../../../pyproject.toml) определяет пакет, минимальную версию Python, сборку и наборы зависимостей;
[requirements.txt](../../../../requirements.txt) — закреплённый установочный набор.
Рабочие команды рассчитаны на Windows PowerShell 5.1, Python 3.14 и окружение `.venv`. Для пересборки MP4 нужны
FFmpeg и ffprobe в PATH. Их фактические версии фиксируются при проверке приложения. Для системного диалога выбора
каталога в Windows нужен tkinter.

Команды выполняются из корня проекта. Если окружение ещё не подготовлено, создайте его и установите зависимости.
Первая команда использует средство запуска `py`. Если оно недоступно, замените `py -3.14` на
`& "<путь к python.exe версии 3.14>"`. Здесь и далее заменяйте обозначения в угловых скобках фактическими путями.

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### Анализ и предварительный просмотр

Укажите существующий каталог JPEG. Выполняйте команды по одной, переходя к следующей только после успешного
завершения предыдущей. По умолчанию анализ записывает план в каталог кадров. Если для `analyze` указан
`--output`, присвойте `$plan` путь к этому CSV.

```powershell
$frames = "<frames-directory>"
$plan = Join-Path $frames "frame-sort-plan.csv"
.\.venv\Scripts\python.exe -m frame_sorter analyze --folder $frames
.\.venv\Scripts\python.exe -m frame_sorter preview --folder $frames --csv $plan
```

Журнал команд `python -m frame_sorter` — `logs/video-frame-sorting.log` в UTF-8. Требования к записи этапов и ошибок
и ограничение журнала `apply` описаны в [ENG-001](../spec.md#requirement-eng-001-среда-и-рабочие-входы).
При успешном просмотре и восстановлении команды `preview` и `recover` записывают результат операции в этот журнал.
Ошибки ввода и предметной области завершают команду с кодом 1 без трассировки, KeyboardInterrupt — с кодом 130.

### Применение и отмена

Следующая команда явно разрешает переименование исходных файлов. Запускайте её после проверки плана.

```powershell
.\.venv\Scripts\python.exe -m frame_sorter apply --folder $frames --csv $plan
```

Для возврата имён после успешной сортировки возьмите путь `undo_csv_path` из результата этой операции.
Сохраните рядом с обратным CSV его `.meta.json`. Укажите обратный CSV в `$plan`, повторите `preview` и подтвердите
возврат отдельным вызовом `apply`.

Отдельный [скрипт](../../../../rename_frames.py) поддерживает те же параметры каталога и плана.
Вызов `.\.venv\Scripts\python.exe .\rename_frames.py --folder $frames --csv $plan` показывает план.
Добавление `--apply` разрешает переименование по [REN-001](../../rename-transactions/spec.md#requirement-ren-001-явное-действие).

### Восстановление прерванной транзакции

При незавершённой транзакции сохраните журнал и временные файлы. Команда автоматически выбирает журнал,
только если в `.frame-sort-state` каталога кадров ровно одна незавершённая транзакция.

```powershell
.\.venv\Scripts\python.exe -m frame_sorter recover --folder $frames
```

При нескольких журналах укажите нужный незавершённый журнал через `--journal "<путь к журналу>"`.
Статусы `completed` и `rolled_back` исключают восстановление по [REN-006](../../rename-transactions/spec.md#requirement-ren-006-завершение-и-уведомление).

### Пересборка MP4

После сортировки укажите исходное видео и свободное имя результата с расширением `.mp4` в существующем каталоге.

```powershell
.\.venv\Scripts\python.exe -m frame_sorter rebuild --folder $frames --original-video "<original.mp4>" --output-video "<new-name.mp4>"
```

### Веб-интерфейс

Для работы через браузер достаточно подготовленного окружения. Предварительно выполнять команды сортировки не требуется.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run_web.ps1 -HostAddress 127.0.0.1 -Port 7863
```

После запуска откройте `http://127.0.0.1:7863/`.

## Проверки

Применимый обязательный набор для изменения поведения:

```powershell
.\.venv\Scripts\python.exe -B -m ruff check .
.\.venv\Scripts\python.exe -B -m pytest -p no:cacheprovider -q
.\.venv\Scripts\python.exe -m compileall -q frame_sorter tests rename_frames.py
node --check frame_sorter\web\static\app.js
.\.venv\Scripts\python.exe -B -m pip check
openspec validate --all --strict --no-interactive
```

Общий pytest включает `test_real_ffmpeg_rebuilds_small_video`, `test_real_ffmpeg_selects_later_aac_from_mov_named_mp4`
и `test_real_ffmpeg_repairs_aac_without_reencoding`.
Эти проверки обрабатывают синтетическое видео в `tmp_path` и пропускаются при отсутствии FFmpeg или ffprobe.
Если разрешена пользовательская приёмка медиа, она включает анализ реального каталога без изменения JPEG.
Проверки с переименованием и сквозная пересборка используют
отдельные копии JPEG, оригинального MP4 и материалов восстановления, а также новый путь результата; пользовательские
оригиналы и существующие результаты сохраняются.
