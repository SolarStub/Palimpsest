# Palimpsest

> **Единая десктопная оболочка для безопасного моддинга игр с ИИ**

`Palimpsest` объединяет автосканирование библиотеки Steam, управление изолированными песочницами и сохранениями, подключение подписных ИИ-инструментов (`Antigravity`, `Claude Code`, `Codex`, `Cursor`, `VS Code`, `GitHub Copilot`) и экспорт готовых модов — поверх подключаемых движковых модулей `Palim` (первый модуль: `Palim: Unity`).

## Быстрый старт

```powershell
# Запуск графической оболочки (WebView2 или локальный браузер Edge)
python palimpsest.py

# Запуск тестов Palimpsest
python -m unittest discover -s tests -v
```

На Windows также можно запускать оболочку двойным кликом по `start.cmd`.

## Подключение модулей (`dev-override` и релизная папка)

- Установленные релизные модули хранятся в `%LOCALAPPDATA%/Palimpsest/modules/<module-id>/`.
- Для разработки локального модуля (`../palim-unity`) `Palimpsest` автоматически подхватывает соседнюю папку `palim-*` с `palim-module.json` или использует путь из `PALIM_MODULE_DIR` / настройки **«Модули»** в интерфейсе (`hub.json`).

## Репозитории

- Palimpsest: https://github.com/SolarStub/Palimpsest
- Модуль `Palim: Unity`: https://github.com/SolarStub/palim-unity
