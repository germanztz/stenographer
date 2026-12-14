#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Vigila las grabaciones terminadas y las transcribe mediante una API."""

from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import os
import re
import subprocess
import signal
import tempfile
import time
import uuid
from urllib.parse import urlsplit

from stenographer import load_config

POLL_SECONDS = 2
STABLE_SECONDS = 10
RETRY_SECONDS = 60
AUDIO_EXTENSIONS = {".ogg": "audio/ogg", ".wav": "audio/wav"}
STATE_NAME = ".transcribed.json"


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def form_value(value: object) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def request_transcription(audio_path: str, config: dict[str, object]) -> bytes:
    """Normaliza a WAV mono/16 kHz y la envía en multipart al endpoint."""
    with tempfile.NamedTemporaryFile(suffix=".wav", prefix="stenographer-audio-",
                                     delete=False) as temp:
        upload_path = temp.name
    try:
        try:
            conversion = subprocess.run(
                ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                 "-i", audio_path, "-vn", "-ar", "16000", "-ac", "1",
                 "-c:a", "pcm_s16le", "-f", "wav", upload_path],
                capture_output=True, text=True, timeout=600,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"no se pudo convertir el audio con ffmpeg: {exc}") from exc
        if conversion.returncode != 0:
            detail = conversion.stderr.strip()[-1000:]
            raise RuntimeError(f"ffmpeg no pudo preparar el audio: {detail or 'error desconocido'}")

        endpoint = urlsplit(str(config["api_endpoint"]))
        if endpoint.scheme not in ("http", "https") or not endpoint.hostname:
            raise ValueError("api_endpoint debe ser una URL http:// o https:// válida")

        boundary = "----stenographer-" + uuid.uuid4().hex
        fields = dict(config["extra_params"])
        fields["model"] = config["model"]
        if config["prompt"]:
            fields["prompt"] = config["prompt"]

        body_parts: list[bytes] = []
        for name, value in fields.items():
            if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
                raise ValueError(f"nombre de parámetro multipart no válido: {name!r}")
            part = (f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{form_value(value)}\r\n")
            body_parts.append(part.encode("utf-8"))

        filename = os.path.splitext(os.path.basename(audio_path))[0] + ".wav"
        filename = filename.replace("\\", "_").replace('"', "_")
        file_header = (f"--{boundary}\r\n"
                       f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                       "Content-Type: audio/wav\r\n\r\n").encode("utf-8")
        ending = f"--{boundary}--\r\n".encode("ascii")
        file_size = os.path.getsize(upload_path)
        content_length = (sum(map(len, body_parts)) + len(file_header)
                          + file_size + 2 + len(ending))

        connection_type = (http.client.HTTPSConnection if endpoint.scheme == "https"
                           else http.client.HTTPConnection)
        connection = connection_type(endpoint.hostname, endpoint.port, timeout=600)
        target = endpoint.path or "/"
        if endpoint.query:
            target += "?" + endpoint.query
        try:
            connection.putrequest("POST", target)
            connection.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
            connection.putheader("Content-Length", str(content_length))
            if config["api_key"]:
                connection.putheader("Authorization", f"Bearer {config['api_key']}")
            connection.endheaders()
            connection.send(file_header)
            with open(upload_path, "rb") as audio:
                while chunk := audio.read(1024 * 1024):
                    connection.send(chunk)
            connection.send(b"\r\n")
            for part in body_parts:
                connection.send(part)
            connection.send(ending)

            response = connection.getresponse()
            response_body = response.read()
            if not 200 <= response.status < 300:
                detail = response_body.decode("utf-8", "replace")[:1000]
                raise RuntimeError(f"API devolvió HTTP {response.status}: {detail}")
            return response_body
        finally:
            connection.close()
    finally:
        try:
            os.unlink(upload_path)
        except FileNotFoundError:
            pass


def daily_text_path(transcription_folder: str, timestamp: float) -> str:
    date = time.strftime("%Y%m%d", time.localtime(timestamp))
    return os.path.join(transcription_folder, f"transcription-{date}.txt")


def transcript_line(timestamp: float, transcript: str) -> str:
    stamp = time.strftime("%d/%m/%Y %H:%M", time.localtime(timestamp))
    text = " ".join(transcript.split())
    return f"[{stamp}] {text}\n"


def load_processed(folder: str) -> set[str]:
    path = os.path.join(folder, STATE_NAME)
    try:
        with open(path, encoding="utf-8") as state_file:
            data = json.load(state_file)
    except (OSError, json.JSONDecodeError):
        return set()
    if not isinstance(data, list):
        return set()
    return {item for item in data if isinstance(item, str)}


def save_processed(folder: str, processed: set[str]) -> None:
    path = os.path.join(folder, STATE_NAME)
    temp_path = None
    try:
        os.makedirs(folder, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=folder,
                                         prefix=".transcriber-", suffix=".tmp",
                                         delete=False) as temp:
            temp_path = temp.name
            json.dump(sorted(processed), temp, ensure_ascii=False)
        os.replace(temp_path, path)
        temp_path = None
    except OSError as exc:
        log(f"No se pudo guardar el estado de transcripciones: {exc}")
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)


def transcribe_file(audio_path: str, transcription_folder: str,
                    config: dict[str, object],
                    stable_stat: os.stat_result) -> bool:
    """Envía un archivo por multipart y añade la transcripción al fichero diario.

    Devuelve False si el audio cambió mientras se procesaba.
    """
    response_body = request_transcription(audio_path, config)

    try:
        payload = json.loads(response_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        transcript = response_body.decode("utf-8", "replace")
    else:
        transcript = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(transcript, str):
            raise RuntimeError("la respuesta JSON de la API no contiene el campo de texto 'text'")

    current_stat = os.stat(audio_path)
    if (current_stat.st_size, current_stat.st_mtime_ns) != (
            stable_stat.st_size, stable_stat.st_mtime_ns):
        log(f"El audio {audio_path} cambió durante la transcripción; se volverá a esperar a que cierre")
        return False

    os.makedirs(transcription_folder, exist_ok=True)
    text_path = daily_text_path(transcription_folder, stable_stat.st_mtime)
    line = transcript_line(stable_stat.st_mtime, transcript)
    with open(text_path, "a", encoding="utf-8", newline="") as text_file:
        text_file.write(line)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Transcribe grabaciones terminadas mediante la API configurada en stenographer.yaml."
    )
    parser.add_argument("--watch-folder", metavar="CARPETA",
                        help=argparse.SUPPRESS)
    args = parser.parse_args()
    config = load_config(parser)
    store_folder = os.path.abspath(os.path.expanduser(str(config["store_folder"])))
    watch_folder = os.path.abspath(os.path.expanduser(args.watch_folder or store_folder))
    transcription_folder = os.path.abspath(
        os.path.expanduser(str(config["transcription_folder"])))
    try:
        os.makedirs(transcription_folder, exist_ok=True)
    except OSError as exc:
        parser.error(f"no se pudo crear transcription.folder: {exc}")

    try:
        os.makedirs(watch_folder, exist_ok=True)
        lock_file = open(os.path.join(watch_folder, ".transcriber.lock"), "a+")
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log(f"Ya hay un transcriber vigilando {watch_folder}; no se inicia otro")
        return 0
    except OSError as exc:
        parser.error(f"no se pudo iniciar la vigilancia en {watch_folder}: {exc}")

    log(f"Vigilando grabaciones en {watch_folder}")
    log(f"Transcripciones en {transcription_folder}")
    log(f"Endpoint: {config['api_endpoint']}; estabilidad requerida: {STABLE_SECONDS} s")

    processed = load_processed(transcription_folder)
    observed: dict[str, tuple[int, int, float]] = {}
    retry_at: dict[str, float] = {}
    stopping = {"flag": False}

    def request_stop(signum, frame):
        stopping["flag"] = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    while not stopping["flag"]:
        now = time.monotonic()
        current_files: set[str] = set()
        try:
            entries = list(os.scandir(watch_folder))
        except OSError as exc:
            log(f"No se pudo leer {watch_folder}: {exc}")
            time.sleep(POLL_SECONDS)
            continue

        for entry in entries:
            extension = os.path.splitext(entry.name)[1].lower()
            if extension not in AUDIO_EXTENSIONS or not entry.is_file(follow_symlinks=False):
                continue
            audio_path = entry.path
            if audio_path in processed:
                observed.pop(audio_path, None)
                retry_at.pop(audio_path, None)
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if info.st_size == 0:
                observed.pop(audio_path, None)
                retry_at.pop(audio_path, None)
                current_files.add(audio_path)
                continue
            current_files.add(audio_path)
            previous = observed.get(audio_path)
            signature = (info.st_size, info.st_mtime_ns)
            if previous is None or previous[:2] != signature:
                observed[audio_path] = (info.st_size, info.st_mtime_ns, now)
                continue
            if now - previous[2] < STABLE_SECONDS or now < retry_at.get(audio_path, 0):
                continue
            try:
                if transcribe_file(audio_path, transcription_folder, config, info):
                    processed.add(audio_path)
                    save_processed(transcription_folder, processed)
                    log(f"Transcripción guardada: "
                        f"{daily_text_path(transcription_folder, info.st_mtime)}")
                    observed.pop(audio_path, None)
                    retry_at.pop(audio_path, None)
            except Exception as exc:
                log(f"Error al transcribir {audio_path}: {exc}; se reintentará en {RETRY_SECONDS} s")
                retry_at[audio_path] = now + RETRY_SECONDS

        for path in list(observed):
            if path not in current_files:
                observed.pop(path, None)
                retry_at.pop(path, None)
        time.sleep(POLL_SECONDS)
    log("Vigilancia detenida.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
