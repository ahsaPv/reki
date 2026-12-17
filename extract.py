"""
Извлекает эмбеддинги для диапазона треков из манифеста, используя
модель CLAP (LAION) — PyTorch, кроссплатформенно (Windows/Linux).
"""

import argparse
import csv
from app.library_index import fingerprints, verify_chunk
import os
import sys
import time
from pathlib import Path, PurePosixPath

# ВАЖНО: это нужно выставить ДО импорта laion_clap/transformers.
# Иначе transformers на каждый запуск лезет на huggingface.co HEAD-запросом
# проверить, не обновился ли токенизатор facebook/bart-base (используется
# внутри CLAP), даже если он уже есть в локальном кэше. Если прокси/сеть
# недоступны — это превращается в долгие ретраи, хотя сама модель CLAP
# (через model.load_ckpt()) уже давно скачана и лежит локально.
# Передай --online первым запуском, если кэша ещё нет и нужно качать.
if "--online" not in sys.argv:
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

import numpy as np
import laion_clap

# НОВОЕ: Импортируем библиотеки для работы с потоками и памятью
import shutil
import subprocess
import librosa
from concurrent.futures import ThreadPoolExecutor

FFMPEG_BIN = shutil.which("ffmpeg") or "ffmpeg"


def load_manifest(path):
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def remap_path(raw: str, old_prefix: str, new_prefix: str) -> str:
    raw_norm = raw.replace("\\", "/")
    old_norm = old_prefix.replace("\\", "/").rstrip("/")

    if raw_norm.startswith(old_norm):
        suffix = raw_norm[len(old_norm):]
        new_norm = new_prefix.replace("\\", "/").rstrip("/")
        remapped = new_norm + suffix
        if "\\" in new_prefix:
            remapped = remapped.replace("/", "\\")
        return remapped

    return raw


# НОВОЕ: декодируем короткое окно трека, а не весь файл — и делаем это
# так, чтобы decode реально был коротким, а не просто "обрезанным после".
def ffmpeg_extract_clip(path: str, sr: int, offset: float, duration: float) -> np.ndarray:
    """
    Декодирует окно аудио напрямую через ffmpeg-подпроцесс, без
    librosa/audioread.

    КЛЮЧЕВОЕ: -ss и -t стоят ДО -i. Это заставляет ffmpeg сделать
    настоящий быстрый seek по контейнеру и декодировать ТОЛЬКО нужный
    отрезок. Старая связка librosa+audioread для m4a гоняла ffmpeg вообще
    без seek-флагов и вычитывала абсолютно весь декодированный поток,
    обрезая лишнее уже в Python постфактум — поэтому clip-seconds и
    res_type раньше не давали никакого эффекта именно на m4a-файлах: вся
    работа (полный декод трека) уже была сделана до всякой обрезки.

    Заодно ffmpeg сам ресемплит и сводит в моно на уровне C (-ar/-ac) —
    быстрее отдельного вызова librosa.resample в Python.

    path может быть как локальным, так и сетевым (UNC) — ffmpeg открывает
    его напрямую, читая с сети ровно столько, сколько нужно для seek+decode
    этого окна, а не файл целиком.
    """
    cmd = [
        FFMPEG_BIN, "-nostdin", "-v", "error",
        "-ss", str(offset), "-t", str(duration),
        "-i", path,
        "-ac", "1", "-ar", str(sr),
        "-f", "f32le", "pipe:1",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0 or not proc.stdout:
        msg = proc.stderr.decode("utf-8", "ignore").strip()
        raise RuntimeError(msg or "ffmpeg вернул пустой результат")
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def load_and_decode(path: str, clip_seconds: float, clip_offset: float, res_type: str = "soxr_lq"):
    """
    clip_seconds/clip_offset: модели для эмбеддинга нужно всего короткое
    окно звука, а не весь трек — полный decode+resample нескольких минут
    ради этого не нужен и был основным тормозом на CPU.

    Для форматов, которые понимает soundfile (mp3/flac/ogg/wav), читаем
    через librosa напрямую с путём (не bytes!) — soundfile сам умеет
    честный seek по фреймам на диске, читая только нужный кусок файла,
    без загрузки всего файла в память.

    Для .m4a/.aac (soundfile их не декодирует) и вообще при любой другой
    ошибке — идём через ffmpeg_extract_clip с настоящим быстрым seek.
    """
    suffix = Path(path).suffix.lower()

    if suffix != ".m4a":
        try:
            audio, _ = librosa.load(path, sr=48000, offset=clip_offset, duration=clip_seconds, res_type=res_type)
            if audio.size == 0:
                audio, _ = librosa.load(path, sr=48000, duration=clip_seconds, res_type=res_type)
            return audio
        except Exception:
            pass  # неожиданный формат/кодек — пробуем через ffmpeg ниже

    audio = ffmpeg_extract_clip(path, sr=48000, offset=clip_offset, duration=clip_seconds)
    if audio.size == 0:
        audio = ffmpeg_extract_clip(path, sr=48000, offset=0, duration=clip_seconds)
    return audio


def save_chunk(out_path: Path, ids: list, embeddings: list, expected) -> None:
    """
    Атомарно сохраняет накопленный чанк: сначала во временный файл рядом
    с целевым, потом переименовывает поверх него. Так при обрыве прямо
    во время записи (Ctrl+C, вылет питания и т.п.) старый валидный
    .npz не превращается в битый на середине.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(out_path.name + ".tmp.npz")
    np.savez(
        tmp_path,
        ids=np.array(ids, dtype=np.int64),
        fingerprints=np.array([expected[int(tid)] for tid in ids]),
        embeddings=np.stack(embeddings).astype(np.float32),
    )
    os.replace(tmp_path, out_path)


def load_existing_chunk(out_path: Path, expected):
    """
    Если по --out уже лежит .npz (с прошлого прерванного запуска),
    подхватываем то, что уже посчитано, чтобы не гонять эти треки
    по сети и через модель заново.
    """
    if not out_path.exists():
        return [], [], set()
    data = np.load(out_path)
    verify_chunk(data, expected)
    existing_ids = data["ids"].tolist()
    existing_embeddings = list(data["embeddings"])
    print(f"Нашёл существующий {out_path}: {len(existing_ids)} уже готовых треков, продолжаю с них")
    return existing_ids, existing_embeddings, set(existing_ids)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--end", type=int, default=None, help="Не включительно; по умолчанию — до конца")
    ap.add_argument("--out", required=True, help="Куда сохранить чанк (.npz)")
    ap.add_argument("--device", default="cuda", choices=["cuda", "cpu"])
    ap.add_argument("--batch-size", type=int, default=8, help="Сколько файлов грузить в модель за раз")
    # НОВОЕ: Добавляем аргумент для управления потоками (по умолчанию равно размеру батча)
    ap.add_argument("--workers", type=int, default=8, help="Потоки для параллельного скачивания с SMB")
    ap.add_argument(
        "--clip-seconds",
        type=float,
        default=30.0,
        help="Сколько секунд трека декодировать под эмбеддинг (не весь файл — это и есть основной тормоз)",
    )
    ap.add_argument(
        "--clip-offset",
        type=float,
        default=15.0,
        help="С какой секунды начинать окно (чтобы не попасть на тишину/интро в начале трека)",
    )
    ap.add_argument(
        "--res-type",
        default="soxr_lq",
        help="Качество ресемплинга librosa (soxr_lq — быстрее на CPU, soxr_hq — точнее и медленнее)",
    )
    ap.add_argument(
        "--checkpoint-every",
        type=int,
        default=200,
        help="Сохранять .npz на диск каждые N успешно обработанных треков (0 — только в самом конце)",
    )
    ap.add_argument(
        "--online",
        action="store_true",
        help="Разрешить обращения к huggingface.co (нужно для самого первого запуска, "
             "пока токенизатор ещё не в локальном кэше). По умолчанию офлайн.",
    )
    ap.add_argument(
        "--remap-root",
        default=None,
        metavar="OLD|NEW",
        help="Заменить префикс пути из манифеста. Разделитель — символ '|'."
    )
    args = ap.parse_args()

    if shutil.which(FFMPEG_BIN) is None and not os.path.isfile(FFMPEG_BIN):
        ap.error(
            f"ffmpeg не найден ('{FFMPEG_BIN}' не в PATH). Он нужен для декодирования "
            ".m4a/.aac и вообще для быстрого seek-декодирования. Поставь ffmpeg "
            "и убедись, что 'ffmpeg' доступен из командной строки."
        )

    old_prefix, new_prefix = None, None
    if args.remap_root:
        if "|" not in args.remap_root:
            ap.error("--remap-root должен содержать '|' между старым и новым префиксом")
        sep = args.remap_root.index("|")
        old_prefix = args.remap_root[:sep]
        new_prefix = args.remap_root[sep + 1:]
        print(f"Remap путей: '{old_prefix}'  ->  '{new_prefix}'")

    rows = load_manifest(args.manifest)
    expected = fingerprints(rows)
    end = args.end if args.end is not None else len(rows)
    chunk = rows[args.start:end]

    out_path = Path(args.out)
    ids, embeddings, already_done = load_existing_chunk(out_path, expected)
    if already_done:
        before = len(chunk)
        chunk = [r for r in chunk if int(r["id"]) not in already_done]
        print(f"Пропускаю {before - len(chunk)} уже готовых треков, осталось {len(chunk)}")

    if not chunk:
        print("Всё уже посчитано, делать нечего.")
        return

    print(f"Загружаю модель CLAP на {args.device}...")
    model = laion_clap.CLAP_Module(enable_fusion=False, device=args.device)
    model.load_ckpt()

    failed = []
    since_last_checkpoint = 0

    # НОВОЕ: Создаем пул потоков для параллельного чтения
    executor = ThreadPoolExecutor(max_workers=args.workers)

    t0 = time.time()
    interrupted = False
    decode_wait_time = 0.0
    infer_time = 0.0

    def submit_batch(batch_rows):
        paths = [
            remap_path(r["path"], old_prefix, new_prefix) if old_prefix else r["path"]
            for r in batch_rows
        ]
        futures = [
            executor.submit(load_and_decode, p, args.clip_seconds, args.clip_offset, args.res_type)
            for p in paths
        ]
        return batch_rows, paths, futures

    batches = [chunk[i:i + args.batch_size] for i in range(0, len(chunk), args.batch_size)]

    try:
        # Заранее запускаем декодирование самого первого батча
        pending = submit_batch(batches[0]) if batches else None

        for batch_idx, _ in enumerate(batches):
            batch_rows, paths, futures = pending

            # ГЛАВНОЕ: сразу отправляем на декодирование следующий батч,
            # чтобы скачивание+декодирование шло в фоновых потоках, пока
            # GPU ниже занят инференсом текущего батча — раньше это было
            # строго последовательно (decode -> GPU -> decode -> GPU),
            # и GPU почти всё время простаивал.
            if batch_idx + 1 < len(batches):
                pending = submit_batch(batches[batch_idx + 1])

            valid_audios = []
            valid_rows = []

            # Собираем результаты декодирования текущего батча.
            # НОВОЕ: замеряем, сколько реально ждём эти futures — если
            # декодирование уже готово (перекрылось с прошлым инференсом),
            # это время будет близко к нулю; если нет — вот он, тормоз.
            t_decode_start = time.time()
            for row, p, future in zip(batch_rows, paths, futures):
                try:
                    audio_data = future.result()
                    valid_audios.append(audio_data)
                    valid_rows.append(row)
                except Exception as e:
                    print(f"[warn] ошибка скачивания/чтения {p}: {e}")
                    failed.append(row["id"])
            decode_wait_time += time.time() - t_decode_start

            # Если ни один файл из батча не скачался
            if not valid_audios:
                continue

            new_count = 0
            t_infer_start = time.time()
            try:
                # ИЗМЕНЕНО: Используем _from_data, так как файлы уже декодированы в массивы NumPy
                batch_embeddings = model.get_audio_embedding_from_data(x=valid_audios, use_tensor=False)

                # Сохраняем успешные эмбеддинги
                for row, vec in zip(valid_rows, batch_embeddings):
                    ids.append(int(row["id"]))
                    embeddings.append(vec)
                    new_count += 1

            except Exception as e:
                print(f"[warn] батч не прошёл целиком на GPU ({e}), пробую файлы по одному")
                for row, audio in zip(valid_rows, valid_audios):
                    try:
                        vec = model.get_audio_embedding_from_data(x=[audio], use_tensor=False)[0]
                        ids.append(int(row["id"]))
                        embeddings.append(vec)
                        new_count += 1
                    except Exception as e2:
                        print(f"[warn] пропускаю {row['path']} из-за ошибки модели: {e2}")
                        failed.append(row["id"])
            infer_time += time.time() - t_infer_start

            since_last_checkpoint += new_count

            done = batch_idx * args.batch_size + len(batch_rows)
            if done % 50 < args.batch_size:
                elapsed = time.time() - t0
                rate = done / elapsed if elapsed > 0 else 0
                print(
                    f"{done}/{len(chunk)} ({rate:.2f} трек/с) | "
                    f"ждали decode: {decode_wait_time:.1f}с, инференс: {infer_time:.1f}с "
                    f"(из {elapsed:.1f}с прошедших)"
                )

            # НОВОЕ: периодический чекпоинт на диск, чтобы при обрыве
            # не терять уже посчитанные эмбеддинги
            if args.checkpoint_every and since_last_checkpoint >= args.checkpoint_every and ids:
                save_chunk(out_path, ids, embeddings, expected)
                since_last_checkpoint = 0
                print(f"[checkpoint] сохранено {len(ids)} треков в {out_path}")

    except KeyboardInterrupt:
        interrupted = True
        print("\n[!] Получен Ctrl+C, сохраняю то, что успело накопиться...")

    finally:
        # Очищаем пул потоков
        executor.shutdown(wait=False)

    if ids:
        save_chunk(out_path, ids, embeddings, expected)

    status = "прервано пользователем" if interrupted else "готово"
    print(f"{status}: {len(ids)} треков сохранено в {out_path} ({len(failed)} пропущено)")
    if failed:
        print("Пропущенные id:", failed)


if __name__ == "__main__":
    main()