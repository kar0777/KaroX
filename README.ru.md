<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/karox-logo-white.png">
    <img src="docs/assets/karox-logo-black.png" alt="KaroX" width="460">
  </picture>
</p>

<p align="center">
  <strong>Небольшой быстрый агент для программирования в терминале.<br>И мост, через который ChatGPT и Claude работают на вашем компьютере.</strong>
</p>

<p align="center">
  <a href="CHANGELOG.md"><img src="https://img.shields.io/badge/version-6.0.0b16_beta-e0a23f" alt="Версия 6.0.0b16 beta"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-4bdc9c" alt="Лицензия: MIT"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-%3E%3D3.12-6f8a80" alt="Python 3.12 или новее"></a>
  <a href="#supported-by"><img src="https://img.shields.io/badge/поддержали-33_команды-7C3AED" alt="33 поддержавшие команды"></a>
</p>

<p align="center">
  <a href="#install">Установка</a> ·
  <a href="#local">Локальные модели</a> ·
  <a href="#chatgpt">ChatGPT и Claude</a> ·
  <a href="#how-it-compares">Бенчмарки</a> ·
  <a href="docs/guide.ru.md">Руководство</a> ·
  <a href="README.md">English</a>
</p>

<p align="center">
  <a href="https://github.com/kar0777/KaroX/releases/download/v6.0.0b7/karox-chatgpt-demo.mp4"><img src="docs/assets/karox-chatgpt-demo.webp" alt="ChatGPT через KaroX собирает Pomodoro-таймер на локальном диске" width="860"></a><br>
  <sub>ChatGPT Plus собирает и проверяет приложение на моём ПК через <code>/bridge</code>. <a href="https://github.com/kar0777/KaroX/releases/download/v6.0.0b7/karox-chatgpt-demo.mp4">Смотреть со звуком (43 с)</a></sub>
</p>

> [!TIP]
> **Уже платите за ChatGPT?** Подключите его к своему проекту командой `/bridge`. На ChatGPT Plus и старших планах это включает **dots**: до 6 субагентов Астра 6.3 на max effort, и теперь они работают с вашими локальными файлами.

## <img src="docs/assets/icons/bolt.svg" width="24" height="24" alt=""> Почему KaroX

- **Решает столько же, сколько Claude Code и OpenCode**, на той же модели и тех же задачах ([цифры](#how-it-compares)).
- **Лёгкий:** около 540 МБ на задачу, у Claude Code 1,3 ГБ, у OpenCode 2,6 ГБ.
- **Любая модель:** OpenAI, Anthropic, Gemini, DeepSeek, GLM, OpenRouter.
- **И для локальных моделей:** `karox local` работает с Ollama, LM Studio, llama.cpp и vLLM ([подробнее](#local)).
- **Можно без API-ключа:** через подписку ChatGPT или Claude, которая у вас уже есть.
- **Работает с сайтами и программами:** через ваш Chrome или Edge и с программами Windows в фоне, не забирая мышь.
- **Спрашивает перед рискованным:** оплаты, отправка файлов, опасные команды.

<a id="install"></a>

## <img src="docs/assets/icons/rocket.svg" width="24" height="24" alt=""> Установка

Одна строка. Всё нужное (uv и Python 3.12+) она поставит сама.

**Windows** (PowerShell):

```powershell
irm https://raw.githubusercontent.com/kar0777/KaroX/main/install.ps1 | iex
```

**macOS / Linux:**

```bash
curl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/install.sh | sh
```

Эта же строка обновляет KaroX. `karox uninstall` удаляет всё и сначала спрашивает. Другие способы: [руководство](docs/guide.ru.md#установка).

## <img src="docs/assets/icons/timer.svg" width="24" height="24" alt=""> Старт

Откройте терминал в папке проекта и наберите:

```bash
karox
```

Выберите провайдера и модель, вставьте ключ и дайте задачу. `/` показывает все команды.

Нет ключа? Выберите **«No API key: use ChatGPT or Claude in the browser»**.

<p align="center">
  <a href="https://github.com/kar0777/KaroX/releases/download/v6.0.0b1/karox-demo.mp4"><img src="docs/assets/karox-demo-preview.webp" alt="KaroX в терминале" width="860"></a><br>
  <sub>KaroX в терминале. <a href="https://github.com/kar0777/KaroX/releases/download/v6.0.0b1/karox-demo.mp4">Смотреть со звуком (52 с)</a></sub>
</p>

<a id="local"></a>

## <img src="docs/assets/icons/bolt.svg" width="24" height="24" alt=""> Модель на вашем компьютере

```bash
karox local
```

<p align="center">
  <img src="docs/assets/karox-local-demo.webp" alt="karox local находит и чинит ошибку с моделью 4B на обычном процессоре" width="860"><br>
  <sub>Модель 4B (qwen3.5:4b) на четырёх ядрах процессора, без видеокарты. После Enter запись ускорена в 10 раз: на деле починка заняла 3 минуты.</sub>
</p>

Без ключа, аккаунта и счетов, а код остаётся на вашем компьютере. KaroX сам находит Ollama, LM Studio, llama.cpp или vLLM. Если модели ещё нет, предложит подходящую по памяти.

Маленькая модель тонет в том, что агент рассказывает ей ещё до вашей задачи. Вот первый запрос каждого агента, инструкции вместе с инструментами:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/first-request-dark.png">
  <img src="docs/assets/first-request-light.png" alt="Токены в первом запросе: aider 876, pi 1314, KaroX 2892, OpenCode 7149, Qwen Code 7685, Codex 9050, Claude Code 12069. Ollama по умолчанию даёт модели 4096" width="860">
</picture>

- **Работает сразу после установки Ollama.** На большинстве компьютеров Ollama даёт модели 4096 токенов. У большинства агентов туда не помещаются даже их собственные инструкции, а длинный разговор молча теряет начало. KaroX сам просит нужное окно. Без единой настройки он решил 10 небольших задач из 10, Aider 6, а Claude Code, Codex, OpenCode, pi и Qwen Code ни одной ([цифры](docs/benchmarks.md#ollama-as-it-is-installed)).
- **Не заставляет ждать.** Модель загружается и читает инструкции, пока вы печатаете. На четырёх ядрах процессора без видеокарты это занимает около полуминуты; когда чтение закончилось, первый ответ приходил через 6–8 секунд, а не через 39–53.
- **Оставляет память модели.** Сам KaroX занял 35 МБ, шесть других агентов от 200 до 1300. Когда окно вручную увеличено для всех, по числу решённых задач с моделью на 4 млрд параметров все семь вышли вровень, а pi был быстрее ([цифры](docs/benchmarks.md#a-small-model-on-an-ordinary-computer-seven-agents)).

Подробнее: [руководство](docs/guide.ru.md#модель-на-этом-компьютере).

<a id="chatgpt"></a>

## <img src="docs/assets/icons/plug.svg" width="24" height="24" alt=""> Ваш ChatGPT на вашем коде

1. Наберите `/bridge` в KaroX. Он поднимет закрытый туннель (Tailscale) и, если нужно, предложит его установить.
2. Добавьте показанный адрес как коннектор в ChatGPT или Claude.
3. Пишите в чат. Модель читает, правит и запускает ваш проект, ходит по сайтам и работает с программами, всё на вашем компьютере.

Всё, что тратит деньги или отправляет ваши файлы куда-то, сначала спрашивается в чате. По шагам: [docs/chatgpt.ru.md](docs/chatgpt.ru.md).

## <img src="docs/assets/icons/bot.svg" width="24" height="24" alt=""> Скрипты и CI

```bash
karox run "fix the failing test in tests/test_api.py"
karox run --json "fix the failing test" > events.jsonl
karox mcp        # KaroX как MCP-сервер по stdio
```

<a id="how-it-compares"></a>

## <img src="docs/assets/icons/trophy.svg" width="24" height="24" alt=""> Сравнение

На реальных задачах с GitHub и в стиле Terminal-Bench, на одной модели, KaroX решает столько же, сколько Claude Code и OpenCode: 66,2% против 64,2% на 1 614 попытках. Это в пределах шума. Таблица обновляется автоматически в [английском README](README.md#how-it-compares).

Где KaroX выделяется, так это память:

| CLI | пик памяти на задачу |
|---|---:|
| KaroX 6 | **542 МБ** |
| Claude Code | 1 279 МБ |
| OpenCode | 2 585 МБ |

*Исправление от 13 декабря 2026: раньше здесь была цена на GLM-5.3-Flash ($3,88 у KaroX, $16,67 у Claude Code). Мы её убрали: шлюз нашего бенчмарка терял рассуждения модели у Claude Code, и он был в невыгодном положении. [Подробнее](docs/benchmarks.md#glm-53-flash) (англ.).*

**Против Claude Code на Claude Haiku 5.5** (66 задач с GitHub, по одной попытке, родной API Anthropic, декабрь 2026):

| CLI | решено | время на задачу (медиана) | цена всех задач | пик памяти (среднее) |
|---|---:|---:|---:|---:|
| KaroX 6.0.0b8 (сборка до выпуска) | 46/66 | **56 с** | $1,30 | **503 МБ** |
| Claude Code 2.1.353 | 43/66 | 109 с | **$1,04** | 1 537 МБ |

По решённым задачам ничья (95% интервал разницы от -2 до +8 задач). На задачу KaroX тратил 0,55 времени (от 0,41 до 0,72), в основном за счёт длинных задач; там, где Claude Code укладывается в две минуты, скорость одинаковая. [Подробности и оговорки](docs/benchmarks.md#claude-code-66-tasks-on-claude-haiku-55) (англ.).

**Против Codex CLI** (36 задач с GitHub, по одной попытке, GLM-5.3-Flash, декабрь 2026):

| CLI | решено | время на задачу (медиана) | цена задачи (медиана) | пик памяти (медиана) |
|---|---:|---:|---:|---:|
| KaroX 6.0.0b7 | 29/36 | 6,5 мин | $0,15 | **383 МБ** |
| Codex CLI 0.174.0 | 26/36 | **2,2 мин** | **$0,05** | 1 242 МБ |

По решённым задачам ничья: 95% интервал разницы от -1 до +7 задач. Codex был примерно в 4 раза быстрее и почти в 3 раза дешевле, и этот разрыв настоящий. KaroX занял около трети его памяти. [Как мерили и почему запускали Codex дважды](docs/benchmarks.md#codex-cli-36-tasks) (англ.).

Все прогоны, таблицы, оговорки и как повторить: [docs/benchmarks.md](docs/benchmarks.md) (англ.).

## <img src="docs/assets/icons/toolbox.svg" width="24" height="24" alt=""> Возможности

| Что | Как |
|---|---|
| Модели | OpenAI-совместимые, OpenAI Responses, Anthropic, Gemini; DeepSeek, GLM, OpenRouter, локальная Ollama |
| Чат | Потоковые ответы, продолжение и ветки сессий, диффы, undo/redo, файлы и картинки |
| Без интерфейса | `karox run`, поток событий JSON, лимиты, коды выхода для CI |
| ChatGPT и Claude web | `/bridge` со встроенным туннелем; direct mode работает на модели самого чата |
| Браузер | Ваш Chrome или Edge: страницы компактным текстом, клики, формы, вкладки, загрузка файлов, скриншоты |
| Рабочий стол (Windows) | Программы читаются через UI Automation и управляются в фоне |
| MCP | KaroX как сервер по stdio или HTTP, и другие MCP-серверы как инструменты |
| Безопасность | Подтверждение оплат, отправки файлов и опасных команд; проверка вывода MCP на секреты |
| Системы | Windows, macOS, Linux |

## <img src="docs/assets/icons/flask.svg" width="24" height="24" alt=""> Бета

KaroX 6.0.0b16 — бета. Самая зрелая часть — агент в терминале; мост и интерфейс чата ещё растут. Команда — `karox`, пакет Python — `karox6`.

Нашли ошибку или есть идея? [Откройте issue](https://github.com/kar0777/KaroX/issues). Pull request'ы приветствуются; CI проверяет стиль, типы, тесты и скорость на всех трёх системах.

## <img src="docs/assets/icons/books.svg" width="24" height="24" alt=""> Документация

[Руководство](docs/guide.ru.md) · [ChatGPT и Claude](docs/chatgpt.ru.md) · [Бенчмарки](docs/benchmarks.md) (англ.) · [Изменения](CHANGELOG.md) · [Заметки к релизам](docs/releases) · [English](README.md)

<a id="sponsors"></a>
<a id="supported-by"></a>

## <img src="docs/assets/icons/heart.svg" width="24" height="24" alt=""> Проект поддержали

KaroX делает один студент, а держится проект на этих командах. Их доступ к моделям, кредиты и инструменты делают возможными все бенчмарки и релизы. Спасибо!

<div align="center">

<table>
<tr>
<td align="center"><a href="https://routing.run"><img src="https://www.google.com/s2/favicons?domain=routing.run&sz=128" width="38" height="38" alt="routing.run"><br><sub><b>routing.run</b></sub></a></td>
<td align="center"><a href="https://vivgrid.com"><img src="https://www.google.com/s2/favicons?domain=vivgrid.com&sz=128" width="38" height="38" alt="Vivgrid"><br><sub><b>Vivgrid</b></sub></a></td>
<td align="center"><a href="https://puter.com"><img src="https://www.google.com/s2/favicons?domain=puter.com&sz=128" width="38" height="38" alt="Puter"><br><sub><b>Puter</b></sub></a></td>
<td align="center"><a href="https://www.verda.com"><img src="https://www.google.com/s2/favicons?domain=verda.com&sz=128" width="38" height="38" alt="Verda"><br><sub><b>Verda</b></sub></a></td>
<td align="center"><a href="https://tinfoil.sh"><img src="https://www.google.com/s2/favicons?domain=tinfoil.sh&sz=128" width="38" height="38" alt="Tinfoil"><br><sub><b>Tinfoil</b></sub></a></td>
<td align="center"><a href="https://www.stepfun.com"><img src="https://www.google.com/s2/favicons?domain=stepfun.com&sz=128" width="38" height="38" alt="StepFun"><br><sub><b>StepFun</b></sub></a></td>
</tr>
<tr>
<td align="center"><a href="https://browser-use.com"><img src="https://www.google.com/s2/favicons?domain=browser-use.com&sz=128" width="38" height="38" alt="Browser Use"><br><sub><b>Browser Use</b></sub></a></td>
<td align="center"><a href="https://tavily.com"><img src="https://www.google.com/s2/favicons?domain=tavily.com&sz=128" width="38" height="38" alt="Tavily"><br><sub><b>Tavily</b></sub></a></td>
<td align="center"><a href="https://sentry.io"><img src="https://www.google.com/s2/favicons?domain=sentry.io&sz=128" width="38" height="38" alt="Sentry"><br><sub><b>Sentry</b></sub></a></td>
<td align="center"><a href="https://wandb.ai"><img src="https://www.google.com/s2/favicons?domain=wandb.ai&sz=128" width="38" height="38" alt="W&B"><br><sub><b>W&amp;B</b></sub></a></td>
<td align="center"><a href="https://openrouter.ai"><img src="https://www.google.com/s2/favicons?domain=openrouter.ai&sz=128" width="38" height="38" alt="OpenRouter"><br><sub><b>OpenRouter</b></sub></a></td>
<td align="center"><a href="https://www.blockrun.ai"><img src="https://www.google.com/s2/favicons?domain=blockrun.ai&sz=128" width="38" height="38" alt="BlockRun"><br><sub><b>BlockRun</b></sub></a></td>
</tr>
</table>

**[Все 33 команды и личные благодарности →](SUPPORTERS.md)**

</div>

## <img src="docs/assets/icons/scale.svg" width="24" height="24" alt=""> Лицензия

[MIT](LICENSE). Сторонние материалы: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
