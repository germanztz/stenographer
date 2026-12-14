# stenographer.py

Graba en **un único fichero OGG/Opus comprimido** todo el audio que entra y sale del equipo:

* **todos los micrófonos**: internos, USB, jack, cascos y **Bluetooth**;
* **todo lo que suena por cualquier salida**: altavoces internos, HDMI/DisplayPort,
  USB, jack y Bluetooth.

Todo se mezcla en tiempo real: no hay que configurar sinks virtuales, loopbacks
ni elegir un dispositivo "por defecto".

```
$ ./stenographer.py --list
Backend: PipeWire   (9 dispositivos)

TIPO        DEF  ID    DESCRIPCION
microfono        59    MateView GT Estéreo digital (IEC958)
                          alsa_input.usb-Dialog_Semiconductor...iec958-stereo
altavoz          63    Alder Lake ... Speaker
                          alsa_output.pci-0000_00_1f.3...HiFi__Speaker__sink
microfono   *    65    Alder Lake ... Digital Microphone
                          alsa_input.pci-0000_00_1f.3...HiFi__Mic1__source
microfono        90    Baseus Bass EH10 NC
                          bluez_input.A4_40_3E_22_CD_1E.0
altavoz     *    93    Baseus Bass EH10 NC
                          bluez_output.A4_40_3E_22_CD_1E.1
```

## Requisitos

* Linux con **PipeWire** (recomendado) o **PulseAudio**.
* Python 3.10 o superior y `ffmpeg` con soporte para `libopus` (salida OGG predeterminada).
* Sin dependencias de Python. Se puede elegir WAV con `--format wav`.
* Utilidades del servidor de audio:

  | Servidor    | Paquetes                                             |
  |-------------|------------------------------------------------------|
  | PipeWire    | `pipewire`, `pipewire-bin` (Debian/Ubuntu) / `pipewire-tools` (Arch) |
  | PulseAudio  | `pulseaudio-utils`                                    |

  El script detecta solo cuál usar (`--backend` para forzarlo).

## Uso

```bash
./stenographer.py                        # todo, fichero <fecha>.ogg
./stenographer.py --store-folder ./grabaciones # guardar en otra carpeta
./stenographer.py -o reunion.ogg         # nombre de salida
./stenographer.py --format wav -o reunion.wav # WAV sin comprimir
./stenographer.py --duration 600         # 10 minutos y termina
./stenographer.py --split-seconds 600   # un fichero nuevo cada 10 minutos
./stenographer.py --no-mics              # solo lo que suena por los altavoces
./stenographer.py --monitors default     # solo salida por defecto + micrófonos
./stenographer.py --mix avg              # si satura al mezclar muchas fuentes
./stenographer.py --include "Baseus|USB" # solo dispositivos que encajen
./stenographer.py --exclude "HDMI"       # excluir por patrón
./stenographer.py --rescan 2             # buscar cambios cada 2 s
```

Al iniciar una grabación, `stenographer.py` inicia `transcriber.py` en segundo
plano automáticamente. El monitor continúa después de cerrar la grabación para
transcribir también el último archivo y reutilizarlo en la siguiente sesión;
sus mensajes quedan en `transcriber.log` dentro de la carpeta vigilada.
Espera a que el tamaño y la fecha del audio permanezcan estables durante 10
segundos antes de enviarlo. Convierte el audio a WAV mono de 16 kHz para que
el endpoint pueda leer grabaciones OGG/Opus. Antes de enviarlo aplica un
filtro paso banda de 80 a 7600 Hz para atenuar ruido grave y agudo fuera de la
voz humana. Las transcripciones se agrupan en
un fichero diario `AAAAMMDD.txt`, añadiendo una línea por audio con
el formato `[AAAAMMDD-HHMMSS.ogg] texto de transcripción`. Los audios ya procesados
se registran para no repetirlos. Los que no tienen suficiente voz (por defecto,
menos de 0,5 s por encima de -40 dBFS) o cuya transcripción no contiene ninguna
palabra se omiten para evitar alucinaciones del modelo sobre silencio o ruido de
fondo. Con `transcription.delete_silent_audio: true` (valor predeterminado) esos
audios se eliminan; si se pone en `false`, se conservan. Se ajusta con
`transcription.silence_db`, `transcription.min_speech_seconds` y
`transcription.delete_silent_audio`. Los errores de API se
reintentan al cabo de 60 segundos. También puedes iniciarlo manualmente con
`python3 transcriber.py`.

En el primer arranque se crea `stenographer.yaml` junto al programa con todos
los valores predeterminados. Puedes editarlo para conservar tus preferencias;
las opciones escritas en la línea de comandos prevalecen sobre el fichero.
El YAML está organizado en `output`, `capture`, `devices`, `backend` y
`transcription`, con
comentarios de ayuda, rangos permitidos y ejemplos junto a cada opción.

`Ctrl+C` (o `SIGTERM`) cierra el fichero correctamente. Durante la grabación se
pueden conectar/desconectar dispositivos (por ejemplo unos auriculares
Bluetooth): el script los detecta y los añade/retira en caliente.

### Opciones principales

| Opción | Descripción |
|---|---|
| `-o, --output FICHERO` | fichero de salida (por defecto `AAAAMMDD-HHMMSS.ogg`) |
| `--store-folder CARPETA` | carpeta de destino (por defecto, `reccordings`) |
| `--format {ogg,wav}` | formato de salida (OGG/Opus comprimido por defecto) |
| `-d, --duration SEG` | parar tras N segundos |
| `--split-seconds SEG` | crear un fichero cada N segundos (defecto 300; 0 desactiva) |
| `--rate HZ` | frecuencia de muestreo (defecto 48000) |
| `--channels {1,2}` | mono o estéreo (defecto 2) |
| `--mix {auto,sum,avg}` | `auto`: media solo de las fuentes con señal (defecto); `sum`: suma directa; `avg`: media de todas |
| `--monitors {all,default,none}` | qué salidas capturar (defecto `all`) |
| `--no-mics`, `--no-speakers` | desactivar un tipo de fuente |
| `--include REGEX`, `--exclude REGEX` | filtrar por nombre/descripción |
| `--rescan SEG` | reescanear dispositivos cada N s (0 = nunca, defecto 5) |
| `--chunk-ms MS`, `--latency-ms MS` | tamaño de bloque de mezcla y latencia pedida |
| `--backend {auto,pipewire,pulse}` | servidor de audio |
| `--list` | listar dispositivos y salir |

Las claves de configuración son `output.file`, `output.format`, las opciones
de captura (`folder`, `duration`, `split_seconds`, `rate`, `channels`, `chunk_ms`, `latency_ms`, `mix`),
las opciones de dispositivos (`monitors`, `no_mics`, `no_speakers`, `include`,
`exclude`, `rescan`), `backend.type` y los campos bajo `transcription`.

La configuración de transcripción incluye `transcription.folder` (relativa al
directorio de ejecución, salvo que sea absoluta), `transcription.api_endpoint`,
`transcription.api_key`, `transcription.model`, `transcription.prompt`,
`transcription.extra_params`, `transcription.silence_db`,
`transcription.min_speech_seconds` y `transcription.delete_silent_audio`. Los
parámetros adicionales se escriben como un
objeto JSON entre comillas, por ejemplo `'{"language": "es"}'`. La clave API
se envía como `Authorization: Bearer ...` si está configurada. El endpoint debe
aceptar una solicitud multipart con los campos `file` y `model`, como en el
ejemplo de API de audio de OpenAI/Ollama.

## Cómo funciona

1. Enumera los dispositivos del servidor de audio:
   * PipeWire: `pw-dump` (JSON de nodos `Audio/Source` y `Audio/Sink`).
   * PulseAudio: `pactl list sources` (los `.monitor` son las salidas).
2. Lanza **un proceso de captura por dispositivo** (`pw-record`, o `parec`),
   todos al mismo formato: `s16le`, 48 kHz, 1/2 canales. El servidor se encarga
   de remuestrear cada dispositivo (incluidos los Bluetooth, que suelen ir a
   8/16 kHz).
3. Las salidas se capturan con `-P stream.capture.sink=true`, que engancha la
   captura a los **puertos monitor** del sink: es exactamente lo que se está
   reproduciendo, sin crear sinks virtuales ni loopbacks.
4. Un bucle con reloj de pared mezcla bloques de 100 ms (suma con control de
   picos y ganancia automática) y codifica el resultado a OGG/Opus a 64 kbit/s.
   Una salida inactiva
   aporta silencio, no bloquea la grabación.
5. Al parar normalmente, ffmpeg finaliza el contenedor OGG. `--format wav`
   genera PCM sin comprimir y actualiza la cabecera durante la grabación.
6. Cada 300 segundos (configurable con `--split-seconds` o
   `capture.split_seconds`) cierra el fichero y empieza otro con un nombre
   basado en la nueva marca de tiempo (`AAAAMMDD-HHMMSS.ogg`).
   `duration` sigue limitando la duración total; usa
   `--split-seconds 0` si no quieres particiones.

## Limitaciones y consejos

* **Bluetooth**: hay que conectar los auriculares/cascos antes o durante la
  grabación. En modo manos libres (HFP) el micrófono baja a 8/16 kHz y la
  calidad es la que es; PipeWire remuestrea a 48 kHz. Algunos dispositivos no
  empiezan a entregar audio por su "monitor" hasta que suena algo por ellos.
* Los micrófonos captan también lo que sale por los altavoces (eco). Es normal
  al grabar "todo"; con cascos no ocurre.
* Con muchas fuentes a la vez, `--mix sum` puede saturar: usa `--mix avg` o
  `--mix auto` (por defecto).
* Coste orientativo: 9 dispositivos ≈ 10 % de un núcleo. OGG/Opus estéreo a
  64 kbit/s ocupa aproximadamente 0,5 MB/minuto.
* Transcribir: los motores tipo Whisper (`faster-whisper`, `whisper.cpp`)
  aceptan OGG/Opus directamente.

## Instalación

```bash
chmod +x stenographer.py
mkdir -p ~/.local/bin && cp stenographer.py ~/.local/bin/
```
