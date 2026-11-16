# Kobra S1 OSD

Небольшой read-only OSD для Anycubic Kobra S1. Показывает состояние печати,
прогресс, имя файла, ETA, температуры и слои поверх второго монитора.

## Требования

- Python 3.13+
- Kobra S1 и компьютер в одной сети
- `Settings -> Network -> LAN Mode` включён на принтере

## Запуск

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python kobra_osd.py --ip 192.168.1.50
```

Для этого принтера:

```bash
.venv/bin/python kobra_osd.py --ip 192.168.50.114
```

Поддерживается штатная прошивка Kobra S1; Rinkhals не требуется.

IP можно задать через `KOBRA_IP`. Для окна на втором мониторе удобно сначала
узнать координаты монитора средствами ОС, затем указать, например:

```bash
.venv/bin/python kobra_osd.py --ip 192.168.1.50 --geometry 420x210+2560+40
```

Полезные параметры:

- `--geometry WIDTHxHEIGHT+X+Y` — размер и положение;
- `--opacity 0.85` — прозрачность от 0.25 до 1.0;
- `--fullscreen` — полноэкранный режим на текущем мониторе;
- `--poll 15` — интервал опроса в секундах;
- `Esc` — закрыть OSD.

OSD ничего не записывает в принтер и не хранит MQTT-учётные данные на диске.
