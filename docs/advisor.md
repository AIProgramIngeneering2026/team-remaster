# Контракт советника перевода (#41)

План — [границы и откат](advisor-plan.md). В #41 реализован модуль
`remaster.advisor`. Выполнить его проверки можно командой
`python -m pytest tests/test_advisor.py` из корня после установки зависимостей.

## Tool

Вызов `await analyze(record, MockAdvisor())` принимает StoredJob. Tool.run получает
только копию статуса и кода ошибки, если он есть. Пример входа и ответа:

```json
{"status":"failed","error_code":"translation_unavailable"}
```

```json
{"action":"check_provider","reason":"Проверьте доступность сервиса перевода.","evidence":[{"field":"error_code","value":"translation_unavailable"}],"confidence":0.9}
```

Допустим ровно один вариант для каждого входа translate:
processed → review_translation, failed с translation_unavailable → check_provider,
остальные failed и rejected → manual_review. Остальные входы отклоняются до Tool.
Обязательны все четыре поля, непустая после удаления пробелов причина, хотя бы
один факт с точным совпадением поля и значения и число confidence от 0 до 1.
Дополнительные поля запрещены, включая решение и статус. Код сохраняет только
проверенный результат `advice.model_dump()`. Таймаут по умолчанию 1 с.

## HTTP-контракт для интеграции в #42

- POST /jobs/{id}/proposal без тела → 200, существующее или новое предложение.
  Неизвестная Job → 404, неподходящая → 409 job_not_analyzable.
  Ошибки 502 invalid_advice и 504 advisor_timeout допускают повтор без записи.
- GET /jobs/{id}/proposal → 200 с тем же форматом либо 404 при отсутствии.
  Чтение не запускает Tool. Старый GET /jobs/{id} сохраняет свой контракт.
- POST /proposals/{id}/decision принимает
  `{"choice":"accepted","comment":"Проверю доступность провайдера"}`.
  Допустимы accepted и rejected, пустой или пробельный комментарий → 400,
  неизвестное предложение → 404. Возвращает 200 с обновлённым предложением.
  Повтор возвращает исходное время, изменение выбора или текста → 409.
  Решение не выполняет совет.

Все операции используют текущий доступ к Job. Ошибки содержат code, message,
details. До решения status=pending и decision=null. Пример после решения:

```json
{
  "id":"a91d830c-956c-462b-bf77-55a51f164bf5",
  "job_id":"b002cc1c-32af-4490-a9bc-530f94c5d62a",
  "status":"accepted",
  "advice":{
    "action":"check_provider",
    "reason":"Проверьте доступность сервиса перевода.",
    "evidence":[{"field":"error_code","value":"translation_unavailable"}],
    "confidence":0.9
  },
  "decision":{"choice":"accepted","comment":"Проверю доступность провайдера","decided_at":"2026-12-19T10:00:00Z"}
}
```
