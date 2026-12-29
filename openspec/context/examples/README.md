# Примеры по реальному коду

Примеры описывают условия существующих тестов, а не новый результат их запуска. Контракт находится в указанной
спецификации; выполнение на пользовательских медиа требует самостоятельного доказательства.

## Положительный и граничный случаи

1. **Известный лаг 7 и неизвестный лаг 6.** В [test_analysis.py](../../../tests/test_analysis.py) тест
   `test_strict_known_lag_accepts_near_duplicate_when_bypass_is_not_smooth` сравнивает позиции 1 и 8.
   Миниатюры совпадают, D=0, различий в хешах нет. Оба скачка A=100 и B=200 больше порога 3.
   Обход неплавный, поскольку C=100 ≥ 0,75×min(100, 200)=75. При лаге 8−1=7 срабатывает строгая ветка
   `strict-known-lag`. В `test_strict_similarity_does_not_override_unknown_lag` совпадающий кадр находится
   в позиции 2. При том же обходе лаг 8−2=6 даёт отказ по [ANA-003](../../specs/frame-analysis/spec.md).

2. **Отказ второй операции первой фазы.** В [test_renamer.py](../../../tests/test_renamer.py) тест
   `test_failure_during_first_phase_rolls_back` подменяет второе перемещение ошибкой `OSError`.
   Проверяются `TransactionError`, неизменное соответствие имён и хешей содержимого и единственный журнал
   со статусом `rolled_back`. Контракт: [REN-003/004](../../specs/rename-transactions/spec.md).

## Отвергаемые случаи

3. **Несвязанный обратный CSV.** В [test_workflow_artifacts.py](../../../tests/test_workflow_artifacts.py) тест
   `test_undo_pair_without_journal_is_ignored` исключает отмену и пересборку по обратному CSV без журнала.
   В `test_authoritative_sort_does_not_fall_back_to_orphan_undo` для отмены выбирается CSV из журнала
   завершённой сортировки, даже если есть более новый несвязанный CSV.
   Связь отмены задаёт [REN-005](../../specs/rename-transactions/spec.md), готовность каталога —
   [WEB-004](../../specs/local-web-workflow/spec.md).

4. **Потеря аудиокадров или длительности последнего кадра.**
   В [test_video.py](../../../tests/test_video.py) тесты `test_output_verification_rejects_lost_audio_frames`
   и `test_output_verification_rejects_collapsed_last_frame_duration` отклоняют соответствующие нарушения.
   В `test_single_frame_requires_measured_duration` одной номинальной частоты 90 000 Гц недостаточно для
   единственного кадра. В `test_missing_or_zero_last_interval_blocks_publication` при метках 0 и 40 мс выход
   с концом на 40 мс или с неизвестным концом отклоняется. В `test_final_interval_from_video_stream_end`
   последний интервал равен 0,48 − 0,36 = 0,12 с, то есть 10 800 единиц шкалы 90 000 Гц.
   В `test_manifest_cleanup_on_inaccessible_frame` при потере доступа к JPEG удаляется незаконченный список
   кадров. В [test_video_timing.py](../../../tests/test_video_timing.py) проверка
   `test_real_ffmpeg_preserves_exact_last_packet` требует 3608 единиц для 1924/48 000 с
   и одну единицу для 5 мкс. В обоих случаях сохраняются два реальных кадра.
   Контракты [VID-001/003/006/007](../../specs/video-rebuild/spec.md).

## Сквозной пример и повтор операции

5. **Синтетический VFR-результат с настоящим FFmpeg.**
   В [test_video.py](../../../tests/test_video.py) тест `test_real_ffmpeg_rebuilds_small_video` использует
   изображения 96×64 и AAC в `tmp_path`. Ожидаются четыре кадра, `audio_copied=True`, последний интервал
   0.120000 с, длительность видеоряда 0.480000 с и непустой новый MP4.
   Тест входит в общий pytest и запускает реальные процессы. Если FFmpeg или ffprobe отсутствует, он получает
   `SKIPPED`; это не подтверждает пересборку. Контракт: [VID-001…007](../../specs/video-rebuild/spec.md).

6. **Однократное восстановление истории после перезапуска.**
   В [test_job_store.py](../../../tests/test_job_store.py) тест `test_recovery_terminalizes_active_job_once`
   проверяет переход `running → interrupted`, признаки `active=False`, `terminal=True` и событие `done`;
   повторное восстановление возвращает пустой список.
   `test_roundtrip_unicode_and_bounded_history` при лимите 2 сохраняет две последние задачи и события 2/3.
   Контракт: [WEB-006](../../specs/local-web-workflow/spec.md).

7. **История подключается только при явном веб-запуске.**
   В [test_web_app.py](../../../tests/test_web_app.py) тест `test_sqlite_is_enabled_only_for_explicit_web_runtime`
   сначала проверяет отсутствие файла БД без явного режима веб-запуска. Затем явный запуск восстанавливает задачу
   со статусом `interrupted` и подключает хранилище; после завершения сессии хранилище освобождено.
   В том же файле `test_sse_replays_events_and_honors_cursor` при `cursor=0` получает первое событие и `done`.
   Если курсор равен номеру последнего события завершённой задачи, ответ имеет код 200 и пустое тело.
   В `test_sse_recovers_after_unsaved_events` в базе остались события с номерами 1–8. После перезапуска
   клиент с курсором 9 или 14 получает одно событие `done` со статусом `interrupted`.
   В `test_start_failure_preserves_full_history_across_restart` отказ запуска потока или фиксации
   транзакции сохраняет 16 прежних задач с событиями. При следующем успешном запуске выбывает
   только старейшая задача. Правила запуска определяет [WEB-005](../../specs/local-web-workflow/spec.md).
   Контракт: [WEB-006](../../specs/local-web-workflow/spec.md#requirement-web-006-sse-и-ограниченная-история).

8. **Прямое переименование по устаревшему плану.**
   В [test_web_app.py](../../../tests/test_web_app.py) тест
   `test_direct_rename_rejects_stale_algorithm_without_changing_frames` передаёт согласованный план версии
   `local-return-v1` или `local-return-v2` в подтверждённый `POST /api/rename`. Задача получает `failed`. Имена и хеши JPEG
   сохраняются, журнал и обратный CSV не создаются. В [test_renamer.py](../../../tests/test_renamer.py)
   `test_plan_algorithm_is_checked_before_transaction` проверяет тот же отказ при предварительном просмотре
   и применении для устаревшей, отсутствующей и некорректной версии. Контракты:
   [REN-002](../../specs/rename-transactions/spec.md), [WEB-004](../../specs/local-web-workflow/spec.md).

9. **Следующая совместимая аудиодорожка с настоящим FFmpeg.**
   В [test_video.py](../../../tests/test_video.py) тест `test_real_ffmpeg_selects_later_aac_from_mov_named_mp4`
   создаёт синтетический MOV с расширением `.mp4`: первая дорожка PCM μ-law длится 0,8 с, следующая AAC и четыре
   видеокадра — 0,16 с. Результат содержит AAC выбранного потока с тем же числом аудиокадров и сэмплов; длительность
   проверяется как 0,16 с с допуском 0,025 с, исходный файл сохраняется. Этот тест требует установленных FFmpeg
   и ffprobe; их отсутствие означает `SKIPPED`, а не подтверждённую пересборку.
   `test_inconsistent_aac_timestamps_trigger_sample_preserving_normalization` отдельно проверяет нормализацию
   выбранной AAC-дорожки с индексом 3 при неподдерживаемой первой.
   В `test_real_ffmpeg_rejects_matroska_named_mp4` расширение не позволяет принять Matroska.
   При обычном копировании `test_copied_audio_compares_seconds_from_container_start` сравнивает
   метки показа от начала каждого контейнера с допуском 1 мс. После исправления AAC отсчёт
   меток пакетов начинается с нуля.
   В `test_longer_video_cannot_hide_unrepaired_aac_end` при длительности видеоряда 1 с исправленная дорожка
   должна заканчиваться через 3072 / 16 000 = 0,192 с. Конец на 0,893813 с исключает публикацию.
   `test_real_ffmpeg_repairs_aac_without_reencoding` сверяет временные метки и данные пакетов AAC после
   нормализации с настоящими FFmpeg и ffprobe.
   В `test_audio_selection_preserves_first_compatible_stream_or_rejects_all` указание на несовместимость
   сохраняет силу, даже если за ним идут ещё 8200 символов. В `test_failed_command_keeps_bounded_stderr_tail`
   пользователю видны многоточие и последние 8192 символа длинного сообщения.
   В `test_audio_probe_failure_does_not_skip_to_another_track` ошибка запуска, ошибка чтения или истечение
   времени ожидания останавливает выбор после одной попытки. Ошибка чтения имеет приоритет даже при сообщении
   о несовместимости. В `test_selected_audio_duration_excludes_discarded_track`
   отсчёт в контейнере начинается на отметке 10 с, видеоряд длится 2 с, выбранная дорожка начинается на отметке
   11 с и длится 3 с. Ожидаемая длительность равна `max(2, 11 + 3 − 10) = 4` с. Длительность контейнера 60 с
   с учётом отброшенной дорожки на расчёт не влияет.
   В [test_video_validation.py](../../../tests/test_video_validation.py) тест
   `test_mixed_audio_diagnostics_control_attempts_and_publication` меняет порядок сообщений и отделяет их
   8200 символами. Вместе с несовместимостью `Stream ended 120 ms early` останавливает выбор,
   а `Read 3 packets successfully, 0 read errors` допускает вторую пробу. Отдельная ошибка отменяет публикацию.
   Пример охватывает [формат оригинала](../../specs/video-rebuild/spec.md#requirement-vid-001-исходное-время-и-число-кадров),
   [выбор звука](../../specs/video-rebuild/spec.md#requirement-vid-005-аудио-без-перекодирования),
   [исправление AAC](../../specs/video-rebuild/spec.md#requirement-vid-006-исправление-временных-меток-aac),
   [проверку перед публикацией](../../specs/video-rebuild/spec.md#requirement-vid-007-проверка-и-публикация)
   и [диагностику](../../specs/video-rebuild/spec.md#requirement-vid-008-диагностика-внешнего-процесса).

10. **Полная диагностика длительности.**
    В [test_video.py](../../../tests/test_video.py) тест
    `test_duration_errors_include_actual_expected_delta_and_tolerance` проверяет сообщения о сокращённом
    последнем кадре и увеличенной длительности видеоряда: фактическое и ожидаемое значения, абсолютную разницу
    и допуск в секундах. Контракт: [VID-008](../../specs/video-rebuild/spec.md).

11. **Два имени одного CSV в Windows.**
    В [test_analysis.py](../../../tests/test_analysis.py) тест `test_short_name_cannot_overwrite_undo`
    получает короткое имя 8.3 у существующего файла и проверяет сохранность обратного CSV и его метаданных.
    В `test_short_name_becomes_reserved_during_analysis` защищённый файл появляется после выбора пути.
    В `test_short_name_of_regular_plan_is_writable` такое же обращение к обычному плану допустимо.
    Контракт задаёт [ANA-005](../../specs/frame-analysis/spec.md).

12. **Сверка истории перед действием.**
    В [test_history_integrity.py](../../../tests/test_history_integrity.py) тест
    `test_legacy_entry_must_match_snapshot` изменяет прежний журнал после успешного просмотра.
    Повторный просмотр и применение запрещены как для местного, так и для перенесённого плана.
    В `test_new_sort_after_moved_legacy_undo` после переноса пары и возврата имён новая сортировка
    подтверждается по её собственному плану и предыдущему поколению.
    В [test_web_app.py](../../../tests/test_web_app.py) тест `test_web_rechecks_all_journals_after_lock`
    меняет путь в более раннем журнале уже под блокировкой. Переименование и отмена отклоняются.
    В [test_web_history_paths.py](../../../tests/test_web_history_paths.py) тест
    `test_journal_invalid_paths_block_cli_and_api` проверяет исходный расширенный путь Windows в обоих
    поколениях. После исправления пути отсутствующий внешний CSV не препятствует повтору.
    Условия задают [REN-002 и REN-005](../../specs/rename-transactions/spec.md) и
    [WEB-003](../../specs/local-web-workflow/spec.md).

13. **Прерывание до регистрации обратной пары.**
    В [test_transaction_cleanup.py](../../../tests/test_transaction_cleanup.py) тест
    `test_process_exits_before_file_registration` завершает дочерний процесс сразу после создания
    временного CSV или файла метаданных. Имя известно, принадлежность не подтверждена.
    При обоих способах выбора журнала файл сохраняется. После его переноса повторное восстановление
    завершается откатом по [REN-004](../../specs/rename-transactions/spec.md).

14. **Формат кадра и точное время звука.**
    В [test_video_validation.py](../../../tests/test_video_validation.py) тест
    `test_rebuild_rejects_embedded_jpeg_before_encoding` исключает PNG и TIFF с вложенным JPEG.
    В `test_aac_repair_uses_exact_longest_stream_when_durations_missing` при 24 000 Гц конец
    последнего кадра на отметке 4448 + 1024 = 5472 отстоит от 3072 на 2400 единиц, то есть ровно
    на 0,100 с. Коррекция не нужна. Сдвиг на одну единицу до 5473 превышает допуск и требует коррекции.
    Условия задают [VID-001 и VID-006](../../specs/video-rebuild/spec.md).

15. **Порядок кадров при параллельной отмене.**
    В [test_web_app.py](../../../tests/test_web_app.py) тест
    `test_web_rebuild_keeps_confirmed_order_after_cli_undo` восстанавливает имена после строгого просмотра.
    Положение движущегося прямоугольника на каждом кадре готового MP4 подтверждает порядок сортировки.
    Повторная сборка отклоняется по [WEB-002](../../specs/local-web-workflow/spec.md).
    Копия требует свободного места в системном временном каталоге по суммарному размеру JPEG.

16. **Защита входов от замены.**
    В [test_analysis.py](../../../tests/test_analysis.py) тест
    `test_analysis_preserves_previous_plan_on_changed_input` проверяет сохранность прежней пары
    и повторный просмотр нового плана по [ANA-001 и ANA-005](../../specs/frame-analysis/spec.md).
    В [test_video_publication.py](../../../tests/test_video_publication.py) тест
    `test_video_input_protection_through_encoding` проверяет изменение списка на месте
    и попытку записи в JPEG до кодирования и во время него по [VID-001 и VID-002](../../specs/video-rebuild/spec.md).

17. **Каталоги K и K в Windows.**
    Отличие символа K (U+004B) от знака Кельвина (U+212A) существенно для путей.
    В [test_web_history_paths.py](../../../tests/test_web_history_paths.py)
    `test_web_plan_must_be_local_even_for_similar_paths` исключает применение внешней пары через веб-сервис.
    В [test_renamer.py](../../../tests/test_renamer.py) тест
    `test_recovery_rejects_journal_in_similar_directory` проверяет отказ при явном выборе внешнего журнала.
    Условия задают [WEB-003](../../specs/local-web-workflow/spec.md) и [REN-004](../../specs/rename-transactions/spec.md).

18. **Замена кадра и перенос плана отмены во время анализа.**
    В [test_analysis.py](../../../tests/test_analysis.py) тест
    `test_swap_at_end_of_scan_rejected_before_decode` сохраняет размер и время изменения JPEG при замене.
    В `test_moved_undo_survives_late_plan_publication` обратную пару переносят перед публикацией CSV
    или метаданных. После отказа анализа по ней можно вернуть прежние имена.
    В `test_separate_undo_moves_cannot_lose_the_metadata` части переносят по очереди, в том числе
    при одинаковых байтах двух CSV. Строгий просмотр и отмена должны принять перенесённую пару.
    В `test_last_scan_detects_an_earlier_change` при чтении последнего кадра меняют время первого
    или добавляют JPEG. Прежний план сохраняется, повторный анализ стабильного каталога допустим.
    Условия задают [ANA-001 и ANA-005](../../specs/frame-analysis/spec.md).

19. **Усечённый кадр и повторный откат.**
    В [test_renamer.py](../../../tests/test_renamer.py) тест
    `test_truncated_jpeg_with_consistent_snapshot` проверяет отказ просмотра и применения
    для обоих видов плана даже при совпадающих хешах.
    В [test_transaction_cleanup.py](../../../tests/test_transaction_cleanup.py) тест
    `test_retry_after_partial_undo_cleanup_with_unrelated_stage` снимает блокировку метаданных
    после удаления CSV и повторяет восстановление при наличии чужого временного файла.
    В `test_recovery_preserves_same_foreign_file` конфликтующее имя занимает чужой файл с запретом
    удаления. Повтор после снятия запрета завершает откат, а `test_conflict_must_still_be_identified`
    проверяет сохранение блокировки при подмене файла или потере сведений о владельце.
    В [test_renamer.py](../../../tests/test_renamer.py) тест
    `test_jpeg_snapshot_must_stay_current_until_completion` меняет время JPEG при окончательной проверке
    и записи журнала. Сортировка, отмена и применение без перемещений заканчиваются откатом.
    Условия задают [REN-002, REN-003 и REN-004](../../specs/rename-transactions/spec.md).

20. **Проверка звука и длительности до публикации.**
    В [test_video_validation.py](../../../tests/test_video_validation.py) тест
    `test_mixed_audio_diagnostics_control_attempts_and_publication` меняет порядок сообщений FFmpeg.
    Неожиданный конец файла останавливает выбор даже при несовместимом кодеке. При сообщении
    об успешном чтении трёх пакетов без ошибки проверяется следующая дорожка.
    В `test_real_audio_substitution_rejected_before_publication` при сборке подставляют другую дорожку AAC.
    В `test_output_requires_fixed_time_base` длительность 40 мс представлена как 3600 единиц по 1/90 000 с
    или одна единица в 1/25 с. Публикация допускается только в первом случае.
    Условия задают [VID-003, VID-005 и VID-007](../../specs/video-rebuild/spec.md).

21. **Изменение входов во время проверки.**
    В [test_analysis.py](../../../tests/test_analysis.py) тест
    `test_analysis_preserves_previous_plan_on_changed_input` меняет регистр имени после перечисления JPEG.
    Обе части прежнего плана сохраняются. В [test_renamer.py](../../../tests/test_renamer.py)
    `test_plan_still_current_after_hashing` меняет состав каталога, время изменения JPEG, путь в раннем
    журнале или последнее поколение. Проверяются просмотр и применение сортировки и отмены.
    В [test_history_integrity.py](../../../tests/test_history_integrity.py)
    `test_history_directory_during_strict_check` заменяет каталог истории и возвращает его на место.
    В `test_history_directory_during_web_copy` подмена во время копирования останавливает сборку.
    Копия удалена, а повтор при неизменной истории даёт MP4.
    Условия задают [ANA-005](../../specs/frame-analysis/spec.md), [REN-002](../../specs/rename-transactions/spec.md)
    и [WEB-002](../../specs/local-web-workflow/spec.md).

22. **Остановка до подтверждения результата.**
    В [test_transaction_cleanup.py](../../../tests/test_transaction_cleanup.py) тест
    `test_recover_unconfirmed_commit_after_restart` прерывает дочерний процесс или имитирует отказ записи.
    При остановке до последней сверки, в том числе после сброса журнала на диск, сохраняется `verifying`.
    Восстановление возвращает исходные имена и содержимое, сохраняет прежние обратные планы
    и меняет статус на `rolled_back`. Повторное восстановление отклоняется. Если процесс остановлен
    после подтверждения, строгий просмотр принимает обратную пару. После отмены для новой сортировки нужен анализ.
    Тесты `test_reused_checkpoint_name` и `test_late_reuse_before_rollback_confirmation` проверяют сохранность
    чужого файла на месте временного журнала. В `test_stop_after_installing_rollback_record` процесс
    остановлен до проверки остатков. После освобождения имени восстановление завершается.
    Условия задают [REN-003…006](../../specs/rename-transactions/spec.md).

23. **Расширенный путь и перенаправление запроса готовности.**
    В [test_web_history_paths.py](../../../tests/test_web_history_paths.py) тест
    `test_journal_invalid_paths_block_cli_and_api` проверяет путь в первом и последнем журналах
    через командную строку, прямой веб-запрос и обновление доступных действий.
    В [test_run_web_script.py](../../../tests/test_run_web_script.py) тест
    `test_health_check_never_follows_redirect` получает HTTP 302, проверяет единственный запрос
    и сообщение о занятом порте. Условия задают [WEB-003 и WEB-007](../../specs/local-web-workflow/spec.md).

24. **Кадры и даты создания в MP4.**
    В [test_video_validation.py](../../../tests/test_video_validation.py) тест
    `test_direct_rebuild_rechecks_snapshot_before_encoding` проверяет отказ до кодирования и повтор
    после восстановления каталога. В [test_web_app.py](../../../tests/test_web_app.py) тест
    `test_web_rebuild_keeps_confirmed_order_after_cli_undo` проверяет порядок по декодированным кадрам.
    В [test_video_metadata.py](../../../tests/test_video_metadata.py) тест
    `test_real_track_dates_and_timecode` сверяет через ffprobe даты контейнера, видео и звука
    за 23, 24 и 25 октября 2021 года. Для отдельного источника с временным кодом проверяется сохранение
    поля или явный отказ до публикации. [Проверки заголовков](../../../tests/test_mp4_times.py) охватывают
    границы записи [времени дорожек](../../../frame_sorter/mp4_times.py).
    Условия задают [VID-001 и VID-005](../../specs/video-rebuild/spec.md).

25. **Перенос подготовленного файла и граница подтверждения.**
    В [проверках транзакций](../../../tests/test_transaction_cleanup.py) тест
    `test_journal_object_survives_interrupted_transfer` останавливает процесс после переноса записи.
    `test_rollback_confirmation_protects_restored_set` проверяет исходный JPEG и повторное занятие временных
    имён при откате и восстановлении. `test_timestamp_after_status_poll` меняет время JPEG после опроса
    наблюдателя с возвратом значения и без него. В [проверках анализа](../../../tests/test_analysis.py)
    `test_publish_same_open_object` проверяет обе части плана при создании и замене.
    Условия задают [REN-003 и REN-004](../../specs/rename-transactions/spec.md)
    и [ANA-005](../../specs/frame-analysis/spec.md#requirement-ana-005-переносимый-план).

26. **Запись в журнал и выбор аудиодорожки.**
    В [проверках истории](../../../tests/test_history_integrity.py) тесты
    `test_open_history_writer_during_check` и `test_history_directory_during_web_copy` меняют байт
    и возвращают его до закрытия файла. Проверяется отсутствие новой транзакции и MP4, освобождение копии
    и повтор по [REN-002](../../specs/rename-transactions/spec.md#requirement-ren-002-строгая-проверка)
    и [WEB-002](../../specs/local-web-workflow/spec.md#requirement-web-002-один-сервис).
    В [проверках видео](../../../tests/test_video_validation.py) тест
    `test_mixed_audio_diagnostics_control_attempts_and_publication` сопоставляет число проб и публикацию
    при раннем конце потока, нулевом счётчике и отдельном сбое чтения
    по [VID-005](../../specs/video-rebuild/spec.md#requirement-vid-005-аудио-без-перекодирования).

27. **Остановка во время записи статуса.**
    В [проверках транзакций](../../../tests/test_transaction_cleanup.py) тесты
    `test_recover_unconfirmed_commit_after_restart` и `test_stop_before_rollback_acknowledgement`
    останавливают процесс на разных этапах фиксации. Если в журнале Windows стоит `confirmation_pending=1`,
    записанное значение `completed` ещё означает фазу `verifying`, а `rolled_back` — `rollback_sources`.
    При нуле или отсутствии признака действует записанный статус. До завершения восстановления
    приложение блокирует новые операции. Условия задают [REN-003 и REN-004](../../specs/rename-transactions/spec.md).

28. **Остановка при смене фазы и подмена записи.**
    В [проверках перезапуска](../../../tests/test_journal_restart.py)
    `test_stopped_during_provisional_decision` прерывает процесс до и после сброса признака подтверждения.
    Пока решение не принято, восстановление доступно. Тест `test_stop_before_phase_transfer`
    проверяет восстановление по каталогу и по пути журнала, а `test_changed_phase_record_blocks_cleanup`
    проверяет сохранность посторонней записи даже при совпадении её байтов с исходными.
    Условия задают [REN-003 и REN-004](../../specs/rename-transactions/spec.md).

29. **Ссылка на журнал и перенос одной части отмены.**
    В [проверках истории](../../../tests/test_web_history_paths.py)
    `test_link_to_history_file_blocks_strict_check` проверяет отказ при ссылке на сам файл.
    `test_link_to_history_directory_allows_regular_records` проверяет доступ через ссылку на каталог
    с обычными файлами по [REN-002](../../specs/rename-transactions/spec.md) и [WEB-002](../../specs/local-web-workflow/spec.md).
    В [проверках анализа](../../../tests/test_analysis.py) `test_undo_arriving_as_metadata_only`
    проверяет сохранность действующей отмены при совпадающем CSV, а `test_metadata_cannot_be_replaced_until_commit`
    проверяет попытку замены JSON до завершения публикации по [ANA-005](../../specs/frame-analysis/spec.md).

30. **Время окончания потока и несколько счётчиков в сводке.**
    В [проверках видео](../../../tests/test_video_validation.py)
    `test_mixed_audio_diagnostics_control_attempts_and_publication` проверяет обе очередности сообщений.
    Если несовместимый поток закончился на 0,880 с при ожидаемой длительности 1 с, следующей пробы и MP4 нет.
    При равной длительности и нулевых счётчиках ошибок следующая проба разрешена.
    Отдельная ошибка чтения сохраняет приоритет по [VID-005](../../specs/video-rebuild/spec.md).
