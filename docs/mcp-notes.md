# MCP ЮKassa для хакатона — что важно для кода

Источник — документация организаторов из бота @yookassa_hack_dev_bot (полный текст в проекте claude.ai: `claude/yookassa-mcp-hackathon-docs.txt`). Перед кодом сверить с `tools/list`.

## Подключение

- URL: `https://mcp.yookassa.ru/hackathon` (Streamable HTTP).
- Заголовок: `Authorization: Bearer ${YOOKASSA_MCP_TOKEN}`. Токен и ShopID — из бота, свой токен не выпускать.
- Если инструментов MCP не хватает, можно звать API ЮKassa, но для него нужны отдельные ключи (shopId + secret key). Токен MCP для API не подходит.

## Инструменты (9)

| Инструмент | Что делает | Особенность хакатона |
|---|---|---|
| `create_invoice` | Счёт с корзиной, ссылка на страницу счёта | Работает в тестовом магазине; принимает `receipt`; сохранить способ оплаты нельзя |
| `get_invoice` | Счёт и данные связанного платежа | — |
| `create_payment` | Платёж, ссылка на оплату | Принимает `receipt`, `save_payment_method`, `payment_method_id` |
| `get_payment` | Платёж по ID | В ответе есть `payment_method_id`, если способ сохранён |
| `get_payments_list` | Список с фильтрами | В элементах есть `payment_method_id`; параметры запроса как в публичной версии |
| `create_refund` | Полный или частичный возврат | Только на хакатоне; `payment_id`, `amount`, `description` ≤ 250, `receipt` |
| `get_refund` | Возврат по ID | — |
| `get_refunds_list` | Список возвратов | Фильтр по платежу — для расчёта остатка |
| `get_receipts` | Чеки, статусы, фискальные реквизиты | Только на хакатоне; фильтр `payment_id` ИЛИ `refund_id` |

`create_payment` не идемпотентен (ответ организаторов): при сбое создаётся новый платёж. Свою защиту делаем меткой в описании и поиском по списку.

## Чеки

- В тестовом магазине по умолчанию включён режим проверки чеков, сценарий «Платёж и чек одновременно». Его не выключаем.
- `receipt` обязателен в каждом `create_invoice`, `create_payment`, `create_refund`. Отдельно отправить чек после оплаты нельзя: инструмента нет.
- В тестовом магазине чек не уходит в ОФД, но статусы и реквизиты имитируются.
- Чек `canceled` на хакатоне переотправить нельзя — только сообщить человеку.

Объект `receipt`:

| Поле | Обязательно | Значение у нас |
|---|---|---|
| `customer.email` / `customer.phone` | одно из двух | контакт родителя; телефон `79000000000` |
| `items[].description` | да, 1–128 символов | «Занятие по английскому, 60 мин» |
| `items[].amount.value` / `.currency` | да | `"1500.00"`, `"RUB"` |
| `items[].vat_code` | да, 1–12 | из профиля школы |
| `items[].quantity` | да | целое > 0 |
| `items[].measure` | да | только `"piece"` |
| `items[].payment_subject` | да | `"service"` |
| `items[].payment_mode` | да | `"full_payment"` за проведённые занятия, `"full_prepayment"` за пакет вперёд (уточнить у бухгалтера) |
| `internet` | да | `true` |
| `tax_system_code` | да | из профиля школы |

Маркировка, `timezone`, `mark_*` — нам не нужны (услуги).

Для возврата: позиции чека — возвращаемые занятия, итог чека = сумма возврата.

## Автоплатёж

- Только через `create_payment`. Первый платёж: `save_payment_method` = `required` / `optional` / `none`. У нас — `optional` (родитель решает на странице оплаты) и только при согласии в боте.
- После оплаты `get_payment` → `payment_method_id`, храним в связке с учеником.
- Повторное списание: `create_payment` с `payment_method_id` и новым `receipt`. Расписание и отмену ведём сами.
- Оплатить с сохранением можно картой или кошельком ЮMoney.

## Возвраты

1. `get_payment` — платёж `succeeded`.
2. `get_refunds_list` по платежу — сумма прошлых возвратов.
3. Остаток = сумма платежа − (успешные + ожидающие возвраты). Новый возврат ≤ остатка.
4. `create_refund` с `receipt` на сумму возврата.
5. `get_refund`, `get_receipts` по `refund_id`.

## Что проверить в первый час (и записать в фикстуры)

- Точные схемы инструментов из `tools/list`, в том числе формат корзины `create_invoice`.
- Рабочие `vat_code` и `tax_system_code` для тестового магазина.
- Есть ли в ответе `get_payments_list` поле `description` (нужно для поиска по метке) и какие фильтры по дате.
- Время смены статуса чека `pending` → `succeeded`.
- Тестовые карты для успешной оплаты и отказа — из документации ЮKassa по тестированию.

## Точные схемы `create_invoice` и `create_refund`

Статус на 5 декабря, 19:30 МСК: **не сверено с `tools/list`** — токен хакатона ещё не подключён. Ниже — базовая схема из публичной документации ([справочник инструментов](https://yookassa.ru/developers/payment-acceptance/integration-scenarios/mcp-server/tools)) и то, что добавляет хакатонная версия по документации организаторов. Блок между маркерами `schemas` перезапишет команда:

```bash
uv run python -m billing_agent.mcp.capture
```

### `create_invoice` — публичная версия

| Параметр | Тип | Обязательно | Примечание |
|---|---|---|---|
| `amount.value` | string | да | `"1500.00"` |
| `amount.currency` | string | да | `"RUB"` |
| `expires_at` | string | да | ISO 8601 UTC, `2026-12-08T10:00:00.000Z`; максимум 30 дней |
| `cart[]` | array | да | позиции счёта |
| `cart[].description` | string | да | 1–128 символов |
| `cart[].price.value` / `.currency` | string | да | **полная цена позиции** (не за единицу — сверить) |
| `cart[].discount_price` | object | нет | цена со скидкой |
| `cart[].quantity` | number | да | |
| `description` | string | нет | ≤ 128 символов; сюда метка `GETTS-XXXX` |
| `gateway_id` | string | условно | лучше заголовком `Mcp-Param-Gateway-Id`; у нас не нужен |

Ответ: `id`, `status`, `amount`, `url` (страница счёта), `payment_details.{id,status}` после оплаты, `description`, `expires_at` (только для `pending`).

Хакатонная версия добавляет `receipt` (поля — в разделе «Чеки» выше). Проверить по `tools/list`: где лежит `receipt` (верхний уровень или внутри корзины), совпадают ли `cart[]` и `receipt.items[]` по составу, и что значит `cart[].price` — цена за единицу или за всю позицию.

### `create_refund` — только хакатонная версия

В публичной версии инструмента нет: возвраты там только читаются (`get_refund`, `get_refunds_list`). По документации организаторов ожидаются:

| Параметр | Тип | Обязательно | Примечание |
|---|---|---|---|
| `payment_id` | string | да | платёж в статусе `succeeded` |
| `amount.value` / `.currency` | string | да | ≤ остатка платежа |
| `description` | string | нет | ≤ 250 символов |
| `receipt` | object | да (режим проверки чеков) | позиции — возвращаемые занятия, итог = сумма возврата |

### Что уже известно о списках (для анти-дублей)

- `get_payments_list`: фильтры `created_at_gte`, `created_at_lte` (ISO 8601), `payment_method`, `status`, `limit` 1–100 (по умолчанию 10), `next_cursor`. В элементах есть `description` — по нему ищем метку `GETTS-XXXX`.
- `get_refunds_list`: те же фильтры по дате и статусу плюс `payment_id`.

<!-- schemas:start -->
_Пока пусто: заполнится из `tools/list` при первом запуске `billing_agent.mcp.capture` с токеном._
<!-- schemas:end -->
