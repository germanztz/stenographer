#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
stenographer.py - graba TODO el audio del equipo en un unico fichero OGG/Opus.

Captura a la vez:
  * todos los microfonos: internos, USB, jack, cascos y Bluetooth,
  * todo lo que suena por cualquier altavoz/salida: altavoces internos,
    HDMI/DisplayPort, USB, jack y Bluetooth (via el "monitor" de cada sink),

mezcla las fuentes en tiempo real y lo escribe en un solo OGG/Opus.

Backends soportados (Linux):
  * PipeWire   -> pw-dump + pw-record      (recomendado)
  * PulseAudio -> pactl + parec

Sin dependencias de Python. Para la salida comprimida OGG/Opus se necesita ffmpeg.

Ejemplos:
    ./stenographer.py --list
    ./stenographer.py                          # todo -> <fecha>.ogg
    ./stenographer.py -o reunion.ogg
    ./stenographer.py --format wav -o reunion.wav
    ./stenographer.py --no-mics --monitors default   # solo lo que suena
    ./stenographer.py --include "Baseus|Digital" --duration 600
    ./stenographer.py --mix avg                # si satura al sumar fuentes

Detener: Ctrl+C (cierra el fichero correctamente).
"""

from __future__ import annotations

import argparse
import array
import ast
import json
import os
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass

VERSION = "1.0"
SAMPLE_BYTES = 2                      # s16le
# Un pico por debajo de esto (~ -42 dBFS) se considera silencio al repartir ganancia.
ACTIVE_PEAK = 256
READ_SIZE = 1 << 16                   # bytes por lectura de cada captura
CONFIG_NAME = "stenographer.yaml"
CONFIG_DEFAULTS = {
    "output": None,
    "store_folder": "reccordings",
    "format": "ogg",
    "duration": None,
    "split_seconds": 300,
    "rate": 48000,
    "channels": 2,
    "chunk_ms": 100,
    "latency_ms": 100,
    "mix": "auto",
    "rescan": 5.0,
    "monitors": "all",
    "no_mics": False,
    "no_speakers": False,
    "include": None,
    "exclude": None,
    "backend": "auto",
    "transcription_folder": "transcriptions",
    "api_endpoint": "http://localhost:11434/v1/audio/transcriptions",
    "api_key": None,
    "model": "lfm3-omni",
    "prompt": None,
    "extra_params": {"language": "es"},
    "silence_db": -40.0,
    "min_speech_seconds": 0.5,
    "delete_silent_audio": True,
}
CONFIG_TEMPLATE = """# Opciones predeterminadas de stenographer.py.
# Los argumentos pasados por linea de comandos tienen prioridad.
output:
  file: null              # Ruta de salida; null crea <fecha>.ogg.
  format: ogg              # ogg (Opus comprimido) o wav (PCM sin comprimir).

capture:
  folder: reccordings       # Carpeta de grabaciones; relativa al directorio actual o ruta absoluta.
  duration: null           # Duracion en segundos; null graba hasta Ctrl+C. Ej.: 300.
  split_seconds: 300       # Segundos por fichero; 0 desactiva. Ej.: 600 (10 min).
  rate: 48000              # Frecuencia: entre 8000 y 192000 Hz. Ej.: 44100.
  channels: 2              # Canales: 1 (mono) o 2 (estereo).
  chunk_ms: 100             # Bloque de mezcla: 20 a 1000 ms. Ej.: 200.
  latency_ms: 100           # Latencia de captura: 10 a 2000 ms. Ej.: 250.
  mix: auto                 # auto, sum o avg; auto evita saturacion al mezclar.

devices:
  monitors: all             # all, default o none: todas, salida predeterminada o ninguna.
  no_mics: false            # true desactiva microfonos; false los incluye.
  no_speakers: false        # true desactiva salidas; false las incluye.
  include: null             # Regex para incluir dispositivos. Ej.: 'USB|Baseus'.
  exclude: null             # Regex para excluir dispositivos. Ej.: 'HDMI'.
  rescan: 5.0               # Rebuscar dispositivos cada N segundos; 0 desactiva.

backend:
  type: auto                # auto, pipewire o pulse.

transcription:
  folder: transcriptions    # Destino de AAAAMMDD.txt; relativo al directorio actual o ruta absoluta.
  api_endpoint: http://localhost:11434/v1/audio/transcriptions
  api_key: null              # Clave opcional; se envia como Authorization: Bearer.
  model: lfm3-omni           # Modelo esperado por el endpoint.
  prompt: null               # Instrucciones opcionales para transcribir.
  extra_params: '{"language": "es"}' # Campos multipart adicionales en formato JSON.
  silence_db: -40            # Volumen minimo (dBFS) por ventana de 100 ms para considerar voz.
  min_speech_seconds: 0.5    # Segundos minimos con voz para transcribir un audio.
  delete_silent_audio: true  # Borrar audios sin voz o cuya transcripcion quede vacia.
"""
CONFIG_SECTION_KEYS = {
    "output.file": "output", "output.folder": "store_folder",
    "output.format": "format",
    "capture.folder": "store_folder",
    "capture.duration": "duration", "capture.rate": "rate",
    "capture.split_seconds": "split_seconds",
    "capture.channels": "channels", "capture.chunk_ms": "chunk_ms",
    "capture.latency_ms": "latency_ms", "capture.mix": "mix",
    "devices.monitors": "monitors", "devices.no_mics": "no_mics",
    "devices.no_speakers": "no_speakers", "devices.include": "include",
    "devices.exclude": "exclude", "devices.rescan": "rescan",
    "backend.type": "backend",
    "transcription.folder": "transcription_folder",
    "transcription.api_endpoint": "api_endpoint",
    "transcription.api_key": "api_key",
    "transcription.model": "model",
    "transcription.prompt": "prompt",
    "transcription.extra_params": "extra_params",
    "transcription.silence_db": "silence_db",
    "transcription.min_speech_seconds": "min_speech_seconds",
    "transcription.delete_silent_audio": "delete_silent_audio",
}
CONFIG_SECTIONS = {"output", "capture", "devices", "backend", "transcription"}


# --------------------------------------------------------------------------
# utilidades
# --------------------------------------------------------------------------
def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def warn(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] AVISO: {msg}", file=sys.stderr, flush=True)


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} GB"


def human_time(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def run(cmd: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


class BackendError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# dispositivos
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Source:
    """Un dispositivo capturable."""

    key: str            # identificador para el backend (id de nodo o nombre PA)
    kind: str           # "mic" | "speaker"
    name: str           # nombre tecnico
    label: str          # descripcion legible
    sink: str           # para "speaker": nombre del sink al que pertenece
    default: bool = False

    @property
    def kind_label(self) -> str:
        return "microfono" if self.kind == "mic" else "altavoz"


class Backend:
    name = "?"
    tools: tuple[str, ...] = ()

    def available(self) -> bool:
        return all(shutil.which(t) for t in self.tools)

    def missing(self) -> list[str]:
        return [t for t in self.tools if not shutil.which(t)]

    def enumerate(self) -> list[Source]:            # pragma: no cover - interfaz
        raise NotImplementedError

    def record_command(self, src: Source, rate: int, channels: int,
                       latency_ms: int) -> list[str]:  # pragma: no cover
        raise NotImplementedError


class PipeWireBackend(Backend):
    name = "PipeWire"
    tools = ("pw-dump", "pw-record")

    def _dump(self) -> list[dict]:
        try:
            r = run(["pw-dump"])
        except subprocess.TimeoutExpired:
            raise BackendError("pw-dump no responde (servidor PipeWire colgado?)")
        if r.returncode != 0:
            raise BackendError((r.stderr or "pw-dump fallo").strip())
        try:
            return json.loads(r.stdout)
        except json.JSONDecodeError:
            raise BackendError("pw-dump devolvio algo que no es JSON")

    def _default_names(self) -> set[str]:
        """Nombres configurados como origen/destino por defecto."""
        if not shutil.which("pw-metadata"):
            return set()
        try:
            r = run(["pw-metadata", "-n", "default"])
        except Exception:
            return set()
        names: set[str] = set()
        for line in r.stdout.splitlines():
            m = re.search(
                r"key:'default\.audio\.(?:sink|source)'\s+value:'([^']*)'", line)
            if not m:
                continue
            try:
                names.add(json.loads(m.group(1))["name"])
            except Exception:
                pass
        return names

    def enumerate(self) -> list[Source]:
        dump = self._dump()
        defaults = self._default_names()
        out: list[Source] = []
        for obj in dump:
            if obj.get("type") != "PipeWire:Interface:Node":
                continue
            props = (obj.get("info") or {}).get("props") or {}
            mclass = props.get("media.class") or ""
            name = props.get("node.name") or ""
            if not name or not obj.get("id"):
                continue
            label = props.get("node.description") or props.get("node.nick") or name

            if mclass == "Audio/Sink":
                out.append(Source(str(obj["id"]), "speaker", name, label,
                                  name, name in defaults))
            elif mclass == "Audio/Source":
                # Los "*.monitor" que publica pipewire-pulse ya los cubrimos
                # capturando el sink directamente: evita duplicar audio.
                if name.endswith(".monitor"):
                    continue
                out.append(Source(str(obj["id"]), "mic", name, label,
                                  name, name in defaults))
        return out

    def record_command(self, src: Source, rate: int, channels: int,
                       latency_ms: int) -> list[str]:
        cmd = [
            "pw-record",
            "--target", src.key,
            "--raw",
            "--format", "s16",
            "--rate", str(rate),
            "--channels", str(channels),
            "--latency", f"{latency_ms}ms",
        ]
        if src.kind == "speaker":
            # Convierte la captura en una lectura de los puertos monitor del sink.
            cmd += ["-P", "stream.capture.sink=true"]
        cmd.append("-")                     # PCM crudo por stdout
        return cmd


class PulseBackend(Backend):
    name = "PulseAudio"
    tools = ("pactl", "parec")

    def _get(self, what: str) -> str:
        try:
            r = run(["pactl", what])
            return r.stdout.strip() if r.returncode == 0 else ""
        except Exception:
            return ""

    def enumerate(self) -> list[Source]:
        try:
            r = run(["pactl", "list", "sources"])
        except subprocess.TimeoutExpired:
            raise BackendError("pactl no responde")
        if r.returncode != 0:
            raise BackendError((r.stderr or "pactl list sources fallo").strip())

        default_source = self._get("get-default-source")
        default_sink = self._get("get-default-sink")

        out: list[Source] = []
        cur: dict[str, str] = {}

        def flush() -> None:
            name = cur.get("Name")
            if not name:
                return
            desc = cur.get("Description") or name
            monitor_of = cur.get("Monitor of Sink", "").strip()
            if monitor_of:
                out.append(Source(name, "speaker", name, f"Altavoz: {monitor_of}",
                                  monitor_of, monitor_of == default_sink))
            else:
                out.append(Source(name, "mic", name, desc, name,
                                  name == default_source))

        for line in r.stdout.splitlines():
            if line.startswith("Source #"):
                flush()
                cur = {}
                continue
            m = re.match(r"\s*([A-Za-z][A-Za-z ]*?):\s?(.*)$", line)
            if m:
                cur[m.group(1).strip()] = m.group(2).strip()
        flush()
        return out

    def record_command(self, src: Source, rate: int, channels: int,
                       latency_ms: int) -> list[str]:
        return [
            "parec",
            f"--device={src.key}",
            "--raw",
            "--format=s16le",
            f"--rate={rate}",
            f"--channels={channels}",
            f"--latency-msec={latency_ms}",
        ]


def make_backend(choice: str) -> Backend:
    classes = []
    if choice in ("auto", "pipewire"):
        classes.append(PipeWireBackend)
    if choice in ("auto", "pulse"):
        classes.append(PulseBackend)

    problems: list[str] = []
    for cls in classes:
        backend = cls()
        if not backend.available():
            problems.append(f"{backend.name}: faltan {', '.join(backend.missing())}")
            continue
        try:
            backend.enumerate()
        except Exception as exc:                     # servidor caido, sin sesion...
            problems.append(f"{backend.name}: {exc}")
            continue
        return backend

    raise SystemExit(
        "No hay ningun servidor de audio utilizable.\n  "
        + "\n  ".join(problems)
        + "\n\nInstala las utilidades segun tu sistema:\n"
        "  PipeWire   (Debian/Ubuntu): sudo apt install pipewire pipewire-bin\n"
        "  PipeWire   (Arch)         : sudo pacman -S pipewire pipewire-tools\n"
        "  PulseAudio (Debian/Ubuntu): sudo apt install pulseaudio-utils\n"
    )


def choose_sources(all_sources: list[Source], args: argparse.Namespace) -> list[Source]:
    default_sink = next((s.sink for s in all_sources
                         if s.kind == "speaker" and s.default), None)
    chosen: list[Source] = []
    for s in all_sources:
        if s.kind == "mic":
            if args.no_mics:
                continue
        else:
            if args.no_speakers or args.monitors == "none":
                continue
            if args.monitors == "default" and default_sink and s.sink != default_sink:
                continue
        blob = f"{s.label} {s.name}"
        if args.include and not re.search(args.include, blob, re.I):
            continue
        if args.exclude and re.search(args.exclude, blob, re.I):
            continue
        chosen.append(s)
    return chosen


def cmd_list(backend: Backend) -> int:
    sources = backend.enumerate()
    print(f"Backend: {backend.name}   ({len(sources)} dispositivos)\n")
    if not sources:
        print("No se ha encontrado ningun microfono ni ninguna salida.")
        return 0
    print(f"{'TIPO':<11} {'DEF':<4} {'ID':<5} DESCRIPCION")
    for s in sources:
        kind = "microfono" if s.kind == "mic" else "altavoz"
        mark = "*" if s.default else ""
        print(f"{kind:<11} {mark:<4} {s.key:<5} {s.label}")
        print(f"{'':<11} {'':<4} {'':<5}   {s.name}")
    return 0


# --------------------------------------------------------------------------
# escritura WAV tolerante a caidas
# --------------------------------------------------------------------------
class WavWriter:
    """WAV PCM 16 bits que mantiene la cabecera actualizada periodicamente,
    de modo que el fichero sigue siendo legible aunque el proceso muera."""

    def __init__(self, path: str, rate: int, channels: int):
        self.path = path
        self.rate = rate
        self.channels = channels
        self.data_bytes = 0
        self._last_header = 0.0
        self.f = open(path, "wb")
        self._rewrite_header()

    def _rewrite_header(self) -> None:
        block = self.channels * SAMPLE_BYTES
        header = struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF", 36 + self.data_bytes, b"WAVE",
            b"fmt ", 16, 1, self.channels, self.rate,
            self.rate * block, block, 16,
            b"data", self.data_bytes,
        )
        self.f.seek(0)
        self.f.write(header)
        self.f.seek(0, os.SEEK_END)

    def write(self, data: bytes) -> None:
        self.f.write(data)
        self.data_bytes += len(data)
        now = time.monotonic()
        if now - self._last_header >= 2.0:
            self.f.flush()
            self._rewrite_header()
            self._last_header = now

    def close(self) -> None:
        self._rewrite_header()
        self.f.flush()
        self.f.close()


class OggOpusWriter:
    """Codifica PCM s16le a OGG/Opus mientras se graba."""

    def __init__(self, path: str, rate: int, channels: int):
        self.path = path
        self.data_bytes = 0
        self._stderr = tempfile.TemporaryFile()
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "s16le", "-ar", str(rate), "-ac", str(channels),
            "-i", "pipe:0", "-c:a", "libopus", "-b:a", "64k",
            "-f", "ogg", path,
        ]
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                         stdout=subprocess.DEVNULL,
                                         stderr=self._stderr, bufsize=0,
                                         start_new_session=True)
        except OSError as exc:
            self._stderr.close()
            raise RuntimeError("no se pudo iniciar ffmpeg; instálalo para grabar en OGG/Opus") from exc

    def write(self, data: bytes) -> None:
        if self.proc.poll() is not None:
            raise RuntimeError(f"ffmpeg terminó durante la grabación: {self._error()}")
        try:
            self.proc.stdin.write(data)  # type: ignore[union-attr]
            self.data_bytes += len(data)
        except (BrokenPipeError, OSError) as exc:
            raise RuntimeError(f"falló la codificación OGG/Opus: {self._error()}") from exc

    def _error(self) -> str:
        self._stderr.seek(0)
        return self._stderr.read().decode("utf-8", "replace").strip() or "sin más detalles"

    def close(self) -> None:
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
            code = self.proc.wait()
            if code != 0:
                raise RuntimeError(f"ffmpeg no pudo finalizar el OGG/Opus: {self._error()}")
        finally:
            self._stderr.close()


# --------------------------------------------------------------------------
# captura y mezcla
# --------------------------------------------------------------------------
class Capture:
    """Un proceso de grabacion de un dispositivo."""

    def __init__(self, source: Source, backend: Backend, rate: int,
                 channels: int, latency_ms: int, max_buffer: int):
        self.source = source
        self.frames = 0
        self.buf = bytearray()
        self.eof = False
        self._max_buffer = max_buffer
        self._overflow_warned = False
        self._stderr = tempfile.TemporaryFile()
        cmd = backend.record_command(source, rate, channels, latency_ms)
        try:
            self.proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=self._stderr, bufsize=0)
        except OSError as exc:
            self._stderr.close()
            raise RuntimeError(f"no se pudo ejecutar {cmd[0]}: {exc}") from exc
        self.fd = self.proc.stdout.fileno()      # type: ignore[union-attr]
        self.frame_bytes = channels * SAMPLE_BYTES

    def read_available(self) -> None:
        if self.eof:
            return
        try:
            data = os.read(self.fd, READ_SIZE)
        except BlockingIOError:
            return
        except OSError:
            self.eof = True
            return
        if not data:
            self.eof = True
            return
        self.buf += data
        if len(self.buf) > self._max_buffer:
            # Un stream se ha desincronizado: nos quedamos con lo mas reciente.
            del self.buf[: len(self.buf) - self._max_buffer]
            if not self._overflow_warned:
                self._overflow_warned = True
                warn(f"\"{self.source.label}\" va retrasado, se descarta el exceso")

    def take(self, n: int) -> bytes:
        k = min(n, len(self.buf))
        chunk = bytes(self.buf[:k])
        del self.buf[:k]
        self.frames += k // self.frame_bytes
        return chunk

    def stderr_text(self) -> str:
        try:
            self._stderr.seek(0)
            return self._stderr.read().decode("utf-8", "replace").strip()
        except Exception:
            return ""

    def stop(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
        except Exception:
            pass
        for closeable in (self.proc.stdout, self._stderr):
            try:
                if closeable:
                    closeable.close()
            except Exception:
                pass


def mix_chunks(chunks: list[bytes], mode: str) -> bytes:
    """Mezcla trozos PCM s16le del mismo tamano."""
    if not chunks:
        return b""
    if len(chunks) == 1:
        return chunks[0]
    if not any(chunks):                     # todo silencio: atajo rapido
        return b"\x00" * len(chunks[0])

    arrays: list[array.array] = []
    for chunk in chunks:
        a = array.array("h")
        a.frombytes(chunk)
        arrays.append(a)

    if mode == "avg":
        divisor = len(arrays)
    elif mode == "auto":
        active = 0
        for a in arrays:
            if a and max(max(a), -min(a)) >= ACTIVE_PEAK:
                active += 1
        divisor = max(1, active)
    else:                                   # "sum"
        divisor = 1

    acc = arrays[0].tolist()
    for a in arrays[1:]:
        other = a.tolist()
        acc = [x + y for x, y in zip(acc, other)]

    if divisor > 1:
        acc = [v // divisor for v in acc]

    for i, v in enumerate(acc):
        if v > 32767:
            acc[i] = 32767
        elif v < -32768:
            acc[i] = -32768

    return array.array("h", acc).tobytes()


def segment_path(path: str) -> str:
    """Devuelve la ruta con marca de tiempo de una partición posterior."""
    directory, filename = os.path.split(path)
    stem, extension = os.path.splitext(filename)
    prefix = re.sub(r"(?:^|-)\d{8}-\d{6}(?:-\d+)?$", "", stem)
    stamp = time.time()
    while True:
        stamp_text = time.strftime("%Y%m%d-%H%M%S", time.localtime(stamp))
        name = f"{prefix}-{stamp_text}{extension}" if prefix else f"{stamp_text}{extension}"
        candidate = os.path.join(directory, name) if directory else name
        if not os.path.exists(candidate):
            return candidate
        stamp += 1


def start_transcriber(watch_folder: str) -> None:
    """Inicia el monitor en segundo plano; él mismo evita duplicados."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "transcriber.py")
    log_path = os.path.join(watch_folder, "transcriber.log")
    try:
        with open(log_path, "a", encoding="utf-8") as log_file:
            proc = subprocess.Popen(
                [sys.executable, script, "--watch-folder", watch_folder],
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
    except OSError as exc:
        warn(f"no se pudo iniciar transcriber.py: {exc}")
        return
    log(f"Monitor de transcripcion iniciado (PID {proc.pid}); registro: {log_path}")


def record(backend: Backend, args: argparse.Namespace) -> int:
    all_sources = backend.enumerate()
    chosen = choose_sources(all_sources, args)
    if not chosen:
        log("No hay ningun dispositivo que encaje con los filtros.")
        log("Usa --list para ver los disponibles.")
        return 2

    extension = "ogg" if args.format == "ogg" else "wav"
    output_name = args.output or time.strftime(f"%Y%m%d-%H%M%S.{extension}")
    if os.path.isabs(output_name):
        out_path = output_name
    else:
        out_path = os.path.join(os.path.expanduser(args.store_folder), output_name)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    except OSError as exc:
        log(f"No se pudo crear la carpeta de salida para {out_path}: {exc}")
        return 1
    base_path = out_path
    output_files = [out_path]
    channels = args.channels
    rate = args.rate
    chunk_bytes = int(round(rate * args.chunk_ms / 1000.0)) * channels * SAMPLE_BYTES
    chunk_seconds = chunk_bytes / float(rate * channels * SAMPLE_BYTES)
    max_buffer = rate * channels * SAMPLE_BYTES * 2      # 2 s de margen

    log(f"Grabando en {out_path}")
    log(f"{len(chosen)} dispositivos -> {rate} Hz, {channels} canal(es), "
        f"bloques de {args.chunk_ms} ms, mezcla '{args.mix}'")
    for s in chosen:
        log(f"  + {s.kind_label:<10} {s.label}  [{s.name}]")

    stop = {"flag": False}

    def handle_signal(signum, frame):
        stop["flag"] = True

    old_handlers = {}
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        try:
            old_handlers[sig] = signal.signal(sig, handle_signal)
        except (ValueError, OSError):
            pass

    streams: dict[str, Capture] = {}
    writer: WavWriter | OggOpusWriter | None = None
    written = 0                       # muestras por canal escritas
    segment_written = 0
    split_samples = args.split_seconds * rate if args.split_seconds else None
    started = time.monotonic()
    last_status = started
    stats: dict[tuple[str, str], float] = {}

    def drop(key: str, reason: str, quiet: bool = False) -> None:
        stream = streams.pop(key, None)
        if not stream:
            return
        err = stream.stderr_text()
        stream.stop()
        kind, label = stream.source.kind_label, stream.source.label
        key_id = (kind, label)
        stats[key_id] = max(stream.frames / float(rate),
                            stats.get(key_id, 0.0))
        if quiet:
            return
        extra = f" ({reason})" if reason else ""
        if err:
            extra += f": {err.splitlines()[-1][:160]}"
        log(f"  - {kind:<10} {label}{extra}")

    def sync() -> None:
        try:
            current = backend.enumerate()
        except Exception as exc:
            warn(f"no se pudo reescanear dispositivos: {exc}")
            return
        wanted = {s.key: s for s in choose_sources(current, args)}
        # quitar los que ya no existen o cuyo proceso murio
        for key in list(streams):
            if key not in wanted:
                drop(key, "ya no disponible")
            elif streams[key].eof:
                drop(key, "la captura termino")
        # anadir nuevos (por ejemplo un Bluetooth que se conecta despues)
        for key, src in wanted.items():
            if key in streams:
                continue
            try:
                streams[key] = Capture(src, backend, rate, channels,
                                       args.latency_ms, max_buffer)
                log(f"  + {src.kind_label:<10} {src.label}  [{src.name}]")
            except Exception as exc:
                warn(f"no se pudo abrir \"{src.label}\": {exc}")

    try:
        for src in chosen:
            try:
                streams[src.key] = Capture(src, backend, rate, channels,
                                           args.latency_ms, max_buffer)
            except Exception as exc:
                warn(f"no se pudo abrir \"{src.label}\": {exc}")
        if not streams:
            log("No se pudo abrir ningun dispositivo.")
            return 2

        try:
            writer = (OggOpusWriter(out_path, rate, channels)
                      if args.format == "ogg" else WavWriter(out_path, rate, channels))
        except (OSError, RuntimeError) as exc:
            log(f"No se pudo crear el fichero {out_path}: {exc}")
            return 1

        start_transcriber(os.path.dirname(os.path.abspath(out_path)))

        # Pequeno calentamiento: espera a que lleguen los primeros bloques.
        warm_deadline = time.monotonic() + 0.5
        while time.monotonic() < warm_deadline and not stop["flag"]:
            ready = [c for c in streams.values() if len(c.buf) >= chunk_bytes]
            if len(ready) >= len(streams):
                break
            fds = [c.fd for c in streams.values() if not c.eof]
            if not fds:
                break
            r, _, _ = select.select(fds, [], [], 0.05)
            for c in streams.values():
                if c.fd in r:
                    c.read_available()

        deadline = time.monotonic()
        next_scan = time.monotonic() + args.rescan
        limit_samples = int(args.duration * rate) if args.duration else None

        while not stop["flag"]:
            now = time.monotonic()
            timeout = max(0.0, min(deadline - now, chunk_seconds))

            fds = [c.fd for c in streams.values() if not c.eof]
            if fds:
                try:
                    ready, _, _ = select.select(fds, [], [], timeout)
                except InterruptedError:
                    ready = []
                if ready:
                    by_fd = {c.fd: c for c in streams.values()}
                    for fd in ready:
                        stream = by_fd.get(fd)
                        if stream is not None:
                            stream.read_available()
            else:
                time.sleep(timeout)

            now = time.monotonic()
            if now < deadline:
                continue

            # ---- un bloque de audio ----
            parts: list[bytes] = []
            for stream in list(streams.values()):
                data = stream.take(chunk_bytes)
                if len(data) < chunk_bytes:
                    data += b"\x00" * (chunk_bytes - len(data))
                parts.append(data)

            writer.write(mix_chunks(parts, args.mix) or b"\x00" * chunk_bytes)
            block_samples = chunk_bytes // (channels * SAMPLE_BYTES)
            written += block_samples
            segment_written += block_samples

            deadline += chunk_seconds
            if deadline < now - 1.0:            # nos hemos quedado muy atras
                deadline = now

            if limit_samples is not None and written >= limit_samples:
                log("Duracion alcanzada.")
                break

            if split_samples is not None and segment_written >= split_samples:
                writer.close()
                writer = None
                out_path = segment_path(base_path)
                try:
                    writer = (OggOpusWriter(out_path, rate, channels)
                              if args.format == "ogg" else WavWriter(out_path, rate, channels))
                except (OSError, RuntimeError) as exc:
                    log(f"No se pudo crear el siguiente fichero {out_path}: {exc}")
                    return 1
                output_files.append(out_path)
                segment_written = 0
                log(f"Nuevo fichero: {out_path}")

            if args.rescan > 0 and now >= next_scan:
                sync()
                next_scan = now + args.rescan

            if now - last_status >= 60:
                last_status = now
                log(f"grabando... {human_time(written / rate)}, "
                    f"{human_size(writer.data_bytes)}, {len(streams)} dispositivos")

    except KeyboardInterrupt:
        log("Interrumpido por el usuario.")
    finally:
        for key in list(streams):
            drop(key, "", quiet=True)
        if writer is not None:
            writer.close()
        for sig, handler in old_handlers.items():
            try:
                signal.signal(sig, handler)
            except Exception:
                pass

    if writer is None:
        return 2

    elapsed = written / float(rate)
    log("Ficheros cerrados:")
    for path in output_files:
        try:
            output_size = os.path.getsize(path)
        except OSError:
            output_size = writer.data_bytes if path == out_path else 0
        log(f"  {path}: {human_size(output_size)}")
    log(f"Duracion total: {human_time(elapsed)} ({elapsed:.1f} s)")
    if stats:
        log("Audio aportado por dispositivo:")
        for (kind, label), seconds in stats.items():
            log(f"  {kind:<10} {label}: {human_time(seconds)}")
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _parse_config_value(raw: str) -> object:
    value = raw.strip()
    if not value or value in ("null", "~"):
        return None
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    if value[0:1] in ("'", '"'):
        try:
            return ast.literal_eval(value)
        except (SyntaxError, ValueError) as exc:
            raise ValueError(f"cadena YAML no válida: {value}") from exc
    try:
        return float(value) if any(c in value for c in ".eE") else int(value)
    except ValueError:
        return value


def load_config(parser: argparse.ArgumentParser) -> dict[str, object]:
    """Crea y carga la configuración YAML por secciones junto al programa."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), CONFIG_NAME)
    try:
        with open(path, "x", encoding="utf-8") as f:
            f.write(CONFIG_TEMPLATE)
    except FileExistsError:
        pass
    except OSError as exc:
        parser.error(f"no se pudo crear {path}: {exc}")

    config = dict(CONFIG_DEFAULTS)
    section: str | None = None
    try:
        with open(path, encoding="utf-8") as f:
            for line_no, line in enumerate(f, 1):
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if ":" not in stripped:
                    parser.error(f"{CONFIG_NAME}:{line_no}: se esperaba 'clave: valor'")
                key, raw = stripped.split(":", 1)
                key = key.strip()
                raw = raw.split(" #", 1)[0].strip()
                if not raw and not line[0].isspace():
                    if key not in CONFIG_SECTIONS:
                        parser.error(f"{CONFIG_NAME}:{line_no}: sección desconocida '{key}'")
                    section = key
                    continue
                config_key = f"{section}.{key}" if line[0].isspace() and section else key
                # Acepta también las claves planas de versiones anteriores.
                dest = CONFIG_SECTION_KEYS.get(config_key, config_key)
                if dest not in CONFIG_DEFAULTS:
                    parser.error(f"{CONFIG_NAME}:{line_no}: opción desconocida '{config_key}'")
                try:
                    value = _parse_config_value(raw)
                    if dest == "extra_params" and isinstance(value, str):
                        value = json.loads(value)
                except json.JSONDecodeError as exc:
                    parser.error(f"{CONFIG_NAME}:{line_no}: extra_params debe ser un objeto JSON: {exc}")
                except ValueError as exc:
                    parser.error(f"{CONFIG_NAME}:{line_no}: {exc}")
                if not _valid_config_type(dest, value):
                    parser.error(f"{CONFIG_NAME}:{line_no}: valor no válido para '{config_key}'")
                config[dest] = value
    except OSError as exc:
        parser.error(f"no se pudo leer {path}: {exc}")
    return config


def _valid_config_type(key: str, value: object) -> bool:
    if key in ("output", "include", "exclude", "api_key", "prompt"):
        return value is None or isinstance(value, str)
    if key in ("store_folder", "transcription_folder", "api_endpoint", "model"):
        return isinstance(value, str) and bool(value.strip())
    if key == "extra_params":
        return isinstance(value, dict) and all(isinstance(k, str) for k in value)
    if key == "duration":
        return value is None or (isinstance(value, (int, float)) and not isinstance(value, bool))
    if key in ("rate", "channels", "chunk_ms", "latency_ms"):
        return isinstance(value, int) and not isinstance(value, bool)
    if key == "split_seconds":
        return isinstance(value, int) and not isinstance(value, bool)
    if key == "rescan":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if key in ("silence_db", "min_speech_seconds"):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if key in ("no_mics", "no_speakers", "delete_silent_audio"):
        return isinstance(value, bool)
    return isinstance(value, str)


def apply_config(args: argparse.Namespace, config: dict[str, object]) -> None:
    """Usa YAML como base y conserva cualquier valor explícito de CLI."""
    for key, default in CONFIG_DEFAULTS.items():
        cli_value = getattr(args, key, None)
        value = cli_value if cli_value is not None else config[key]
        if key == "duration" and value is not None:
            value = float(value)
        if key == "rescan":
            value = float(value)
        # La plantilla conserva estos valores en YAML; restaura defaults
        # tipados si una clave anulable se deja en null.
        if key == "output" and value is None:
            value = default
        setattr(args, key, value)


def build_parser() -> argparse.ArgumentParser:
    epilog = """\
ejemplos:
  %(prog)s --list
  %(prog)s -o clase.ogg
  %(prog)s --format wav -o clase.wav
  %(prog)s --monitors default        solo la salida por defecto + microfonos
  %(prog)s --no-mics                 solo lo que suena por los altavoces
  %(prog)s --mix avg                 evita saturacion al sumar muchas fuentes
  %(prog)s --include "USB|Baseus"    solo dispositivos que encajen
  %(prog)s --duration 300            graba 5 minutos
  %(prog)s --split-seconds 600       cambia de fichero cada 10 minutos
"""
    p = argparse.ArgumentParser(
        prog="stenographer.py",
        description="Graba todos los microfonos y todo el sonido de salida "
                    "(altavoces) del equipo en un unico fichero OGG/Opus.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=epilog,
    )
    p.add_argument("-o", "--output", metavar="FICHERO",
                   help="fichero de salida (por defecto: AAAAMMDD-HHMMSS.ogg)")
    p.add_argument("--store-folder", default=None, metavar="CARPETA",
                   help="carpeta donde guardar las grabaciones (por defecto: reccordings)")
    p.add_argument("--format", choices=("ogg", "wav"), default=None,
                   help="formato de salida: ogg (Opus comprimido, defecto) o wav")
    p.add_argument("-d", "--duration", type=float, metavar="SEGUNDOS",
                   help="detenerse tras N segundos de grabacion")
    p.add_argument("--split-seconds", type=int, default=None, metavar="SEGUNDOS",
                   help="crear un fichero nuevo cada N segundos (por defecto 300; 0 desactiva)")
    p.add_argument("--rate", type=int, default=None, metavar="HZ",
                   help="frecuencia de muestreo (por defecto 48000)")
    p.add_argument("--channels", type=int, default=None, choices=(1, 2),
                   help="1 = mono, 2 = estereo (por defecto 2)")
    p.add_argument("--chunk-ms", type=int, default=None, metavar="MS",
                   help="tamano de bloque de mezcla (por defecto 100)")
    p.add_argument("--latency-ms", type=int, default=None, metavar="MS",
                   help="latencia pedida a cada captura (por defecto 100)")
    p.add_argument("--mix", choices=("auto", "sum", "avg"), default=None,
                   help="auto: media solo de las fuentes con senal (defecto); "
                        "sum: suma directa; avg: media de todas")
    p.add_argument("--rescan", type=float, default=None, metavar="SEGUNDOS",
                   help="cada cuanto buscar dispositivos nuevos/desconectados "
                        "(0 = no reescanear; por defecto 5)")
    p.add_argument("--monitors", choices=("all", "default", "none"), default=None,
                   help="que salidas capturar: all (defecto), default o none")
    p.add_argument("--no-mics", action="store_true", default=None,
                   help="no capturar microfonos")
    p.add_argument("--no-speakers", action="store_true", default=None,
                   help="no capturar altavoces/salidas")
    p.add_argument("--include", metavar="REGEX",
                   help="solo dispositivos cuyo nombre/descripcion encaje")
    p.add_argument("--exclude", metavar="REGEX",
                   help="excluir dispositivos cuyo nombre/descripcion encaje")
    p.add_argument("--backend", choices=("auto", "pipewire", "pulse"), default=None,
                   help="servidor de audio a usar (por defecto: autodetectar)")
    p.add_argument("--list", action="store_true",
                   help="listar dispositivos y salir")
    p.add_argument("--version", action="version",
                   version=f"%(prog)s {VERSION}")
    return p


def validate(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.format not in ("ogg", "wav"):
        parser.error("format debe ser 'ogg' o 'wav'")
    if args.channels not in (1, 2):
        parser.error("channels debe ser 1 o 2")
    if args.mix not in ("auto", "sum", "avg"):
        parser.error("mix debe ser 'auto', 'sum' o 'avg'")
    if args.monitors not in ("all", "default", "none"):
        parser.error("monitors debe ser 'all', 'default' o 'none'")
    if args.backend not in ("auto", "pipewire", "pulse"):
        parser.error("backend debe ser 'auto', 'pipewire' o 'pulse'")
    if not 8000 <= args.rate <= 192000:
        parser.error("--rate debe estar entre 8000 y 192000")
    if not 20 <= args.chunk_ms <= 1000:
        parser.error("--chunk-ms debe estar entre 20 y 1000")
    if not 10 <= args.latency_ms <= 2000:
        parser.error("--latency-ms debe estar entre 10 y 2000")
    if args.duration is not None and args.duration <= 0:
        parser.error("--duration debe ser mayor que 0")
    if args.split_seconds < 0:
        parser.error("--split-seconds no puede ser negativo")
    if args.rescan < 0:
        parser.error("--rescan no puede ser negativo")
    for pattern in (args.include, args.exclude):
        if pattern:
            try:
                re.compile(pattern)
            except re.error as exc:
                parser.error(f"expresion regular no valida ({pattern}): {exc}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    apply_config(args, load_config(parser))
    validate(parser, args)

    backend = make_backend(args.backend)
    if args.list:
        return cmd_list(backend)
    return record(backend, args)


if __name__ == "__main__":
    sys.exit(main())
