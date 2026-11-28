<div align="center">

# Робот по работе с маркетплейсами ПО

### Каждый час проверяет площадки малых закупок, находит запросы на программное обеспечение и готовит коммерческое предложение

![Площадок](https://img.shields.io/badge/площадок-17-2f8f4e?style=flat-square)
![Оценка](https://img.shields.io/badge/оценка_сделки-x%2F5-3b74c4?style=flat-square)
![КП](https://img.shields.io/badge/КП-DOCX_%2B_PDF-6f42c1?style=flat-square)
![E-mail](https://img.shields.io/badge/e--mail-Excel_%2B_КП-c98a00?style=flat-square&logo=gmail&logoColor=white)
![Telegram](https://img.shields.io/badge/Telegram-новые_сделки-26A5E4?style=flat-square&logo=telegram&logoColor=white)

![Python](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17-4169E1?style=flat-square&logo=postgresql&logoColor=white)
![React](https://img.shields.io/badge/React-61DAFB?style=flat-square&logo=react&logoColor=black)
![Docker](https://img.shields.io/badge/Docker-2496ED?style=flat-square&logo=docker&logoColor=white)

<a href="https://softline.artsch.dev"><img alt="Открыть стенд" src="https://img.shields.io/badge/Открыть_стенд-softline.artsch.dev-2f8f4e?style=for-the-badge" height="40"></a>

[Пример КП (PDF)](examples/kp-sberb2b-43005583.pdf) · [Пример КП (DOCX)](examples/kp-sberb2b-43005583.docx) ·
[Пример отчёта (Excel)](examples/deals-report.xlsx)

[Было и стало](#было-и-стало) · [Пример](#пример-реальная-закупка) · [Как работает](#как-работает) ·
[Площадки](#площадки) · [Запуск](#запуск)

</div>

Менеджеры маркетплейсов ищут запросы на ПО вручную. На каждую площадку уходит 2-4 часа в неделю, и до 70 %
подходящих сделок проходит мимо. Робот делает эту работу сам. Он собирает новые закупки, отбрасывает
неподходящие, оценивает остальные, подбирает позиции из каталога магазина и готовит КП по шаблону компании.
Менеджеру остаётся проверить и подать.

Логин и пароль для входа на стенд указаны в форме заявки.

## Было и стало

| Было | Стало |
|---|---|
| Менеджер открывает каждую площадку | Робот проверяет 17 площадок каждый час |
| Читает карточки и документы закупки | Условия оплаты, договора, ТЗ и сроки собраны в карточке сделки с цитатой из источника |
| Решает, стоит ли участвовать | Каждая сделка получает оценку от 0 до 5, список отсортирован по ней |
| Ищет нужные продукты в каталоге | Робот подбирает позиции из каталога магазина и считает маржу |
| Заполняет шаблон КП | КП готово в DOCX и PDF |
| Проверяет почту и площадки сам | Письмо с Excel и КП приходит по расписанию, о новых сделках сообщает Telegram |

## Пример: реальная закупка

СберB2B, закупка 43005583, АО «ПСЗ «Янтарь»: продление Kaspersky Security для интернет-шлюзов на 750 узлов.

Робот оценил сделку на 5 из 5: предоплата, договор площадки, понятное ТЗ, есть время на подготовку, продукт
есть в каталоге. Он нашёл позицию KL4413RATFR, выбрал цену по ступени для 750 лицензий и учёл, что продукт
из реестра российского ПО и НДС не облагается. Итог КП 491 167,50 ₽ совпал с суммой, которую Softline
подала на эту закупку.

[КП в PDF](examples/kp-sberb2b-43005583.pdf) · [КП в DOCX](examples/kp-sberb2b-43005583.docx)

## Как работает

```mermaid
flowchart LR
    P["<b>17 площадок</b><br/>каждый час"] --> F["<b>Отбор</b><br/>только ПО, цена до лимита,<br/>запрос КП, есть время"]
    F --> R["<b>Чтение</b><br/>карточка и документы<br/>закупки"]
    R --> S["<b>Оценка 0-5</b><br/>оплата, договор, ТЗ,<br/>срок, каталог"]
    S --> C["<b>Каталог</b><br/>позиции магазина,<br/>цена и маржа"]
    C --> K["<b>КП</b><br/>DOCX и PDF<br/>по шаблону"]
    K --> M["<b>Письмо</b><br/>Excel и КП"]
    K --> T["<b>Telegram</b><br/>новые сделки"]
    K --> W["<b>Веб-приложение</b><br/>сделки, архив,<br/>настройки"]

    classDef step fill:#eef4fb,stroke:#3b74c4,color:#123
    classDef out fill:#eaf7ee,stroke:#2f8f4e,color:#123
    class P,F,R,S,C,K step
    class M,T,W out
```

Цены, суммы и сроки робот считает обычным кодом. Языковая модель только читает свободный текст: условия
оплаты в описании закупки, требования в документах, название нужного продукта. Каждый её вывод
сопровождается цитатой, которую можно проверить в источнике. Если площадка не публикует какое-то условие,
в карточке написано «не раскрыто», и оценка его не засчитывает.

В настройках менеджер задаёт порог оценки для списка и уведомлений, скидки вендоров, получателей писем,
расписание рассылки, тихие часы и выходные. Письмо приходит раз в день, каждые несколько часов или в заданное
время. Неподходящие закупки лежат в архиве с причиной. Любую из них можно вернуть в работу, а лишнюю сделку
убрать в архив одной кнопкой.

Робот не входит на площадки под учётной записью и не обходит капчу: он читает только открытые данные.

## Площадки

| | | |
|---|---|---|
| ЕИС, запросы цен | ЭТП ГПБ, Торговый портал | Электронный магазин Московской области |
| B2B-Center | Bidzaar | Росэлторг |
| ТЭК-Торг | Фабрикант | РТС-тендер |
| Tender.Pro | ЕАТ «Берёзка» | Закупки360 |
| Сбербанк-АСТ УТП и СберB2B | ONLINECONTRACT | Портал поставщиков Южного Урала |
| Свердловская область, малые закупки | Курганская область, малые закупки | |

## Запуск

Нужны Docker и Node.js.

```bash
git clone https://github.com/tlqqqqqi/softline-marketplace-robot.git && cd softline-marketplace-robot
cp .env.example .env        # вписать логин и пароль входа и ключ языковой модели
(cd webapp && npm ci && npm run build)
docker compose --env-file .env -f deploy/compose.local.yml up -d --build
```

Стенд откроется на http://127.0.0.1:8088. Письма робота на локальном стенде не уходят наружу, их видно
на http://127.0.0.1:8025.

<details>
<summary>Для разработчиков</summary>

Нужны [uv](https://docs.astral.sh/uv/), Python 3.12 и Node.js.

```bash
docker compose -f docker-compose.dev.yml up -d
scripts/bootstrap.sh                            # своя база для чекаута, зависимости, миграции
uv run uvicorn mprobot.web.app:app --reload     # API
uv run python -m mprobot.worker                 # воркер
(cd webapp && npm ci && npm run dev)            # интерфейс
uv run ruff check mprobot tests && uv run pytest -q && (cd webapp && npx vitest run)
```

Код: `mprobot/sources/platforms/` - по модулю на площадку, `mprobot/core/` - отбор, оценка, подбор позиций,
`mprobot/kp/` - цена и КП, `mprobot/notify/` - письма и Telegram, `mprobot/web/` и `webapp/` - веб-приложение,
`deploy/` - docker compose и nginx. Новая площадка - файл `mprobot/sources/platforms/<id>.py` с
`DESCRIPTOR = SourceDescriptor(...)`, реестр находит его сам.

</details>
