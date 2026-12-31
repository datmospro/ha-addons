import os
import re
import time
import shutil
import threading
import unicodedata
import requests
import uuid
from copy_conflicts import inspect_files
from verified_copy import prepare_resume, verify_copy, source_identity, remove_resume_metadata
from database import MoveHistory, Movie, CopyJob, CopyQueueControl
from peewee import fn
import json
import datetime
from contextvars import Context
from types import SimpleNamespace
from .config import logger, load_settings, trigger_movies_update_callback
from .notifications import send_telegram_notification

# Global State for Mover
COPY_PROGRESS = {} # {hash: {percent: float, speed: float, status: str}}
STOP_FLAGS = set() # Set of hashes to stop
RESERVED_SPACE = {} # {dest_path: reserved_bytes} - Track space reserved by active copies
COPY_LOCK = threading.RLock()
from contextlib import contextmanager
COPY_CONDITION = threading.Condition(COPY_LOCK)
COPY_WAITING = []
COPY_ACTIVE = set()
COPY_NAMES = {}
RECOVERY_LOCK = threading.RLock()
COPY_JOB_CONTEXT = threading.local()
QUEUE_PAUSED = threading.Event()

def _record_history(**values):
    return MoveHistory.create(copy_job_id=getattr(COPY_JOB_CONTEXT, 'job_id', None), **values)

@contextmanager
def copy_turn(torrent_hash, allow_stopped=False, allow_paused=False):
    """FIFO admission; cancelled waiting jobs leave the queue immediately."""
    admitted = False
    try:
        with COPY_CONDITION:
            COPY_CONDITION.wait_for(lambda: (torrent_hash in STOP_FLAGS and not allow_stopped) or
                                    (not COPY_ACTIVE and COPY_WAITING and COPY_WAITING[0] == torrent_hash and
                                     (not QUEUE_PAUSED.is_set() or allow_paused or torrent_hash in STOP_FLAGS)))
            if not allow_stopped:
                check_copy_cancelled(torrent_hash)
            COPY_WAITING.remove(torrent_hash)
            COPY_ACTIVE.add(torrent_hash)
            COPY_PROGRESS[torrent_hash]['status'] = 'copying'
            admitted = True
        yield
    finally:
        with COPY_CONDITION:
            if torrent_hash in COPY_WAITING:
                COPY_WAITING.remove(torrent_hash)
            if admitted:
                COPY_ACTIVE.discard(torrent_hash)
            COPY_CONDITION.notify_all()
COPY_OUTPUTS = {} # Only files created by the active task may be removed.
COPY_REPLACEMENTS = {} # hash -> [(temporary file, final destination)]
COPY_DIRECTORIES = {}
SPACE_LOCK = threading.Lock() # Thread-safe access to RESERVED_SPACE

def clean_torrent_name(name):
    """
    Extracts the movie title and year from a torrent name.
    Example: "The.Matrix.1999.1080p..." -> "The Matrix", "1999"
    """
    # Regex to find year (19xx or 20xx), allowing dots, spaces, or parentheses
    match = re.search(r'(.*?)[.\s\(](\d{4})[.\s\)]', name)
    if match:
        title = match.group(1).replace('.', ' ').strip()
        year = match.group(2)
        return title, year
    
    # Fallback: Split by common delimiters for tags
    # Split by '[' or '('
    base = re.split(r'[\[\(]', name)[0]
    # Also split by 'WEB', '1080', '720', '4k', '2160' if preceded by space or dot
    base = re.split(r'[.\s](WEB|1080|720|4k|2160)', base, flags=re.IGNORECASE)[0]
    
    title = base.replace('.', ' ').strip()
    return title, None

def sanitize_filename(name):
    """
    Sanitize filename to only include safe characters.
    - Removes leading/trailing spaces
    - Strips disallowed characters: <>:"|?*
    - Path separators (/ and \\)
    - Control characters
    """
    # Remove leading/trailing whitespace
    name = name.strip()
    # Remove disallowed characters
    name = re.sub(r'[<>:"|?*\\/]', '', name)
    # Replace control characters with underscore
    name = ''.join(c if unicodedata.category(c)[0] != 'C' else '_' for c in name)
    # Replace multiple underscores with a single one
    name = re.sub(r'_{2,}', '_', name)
    # Trim leading/trailing underscores
    name = name.strip('_')
    
    # Limit length (Windows has 255 char limit per path component)
    if len(name) > 200:
        name = name[:200].strip()
        
    return name

def sanitize_path_component(name):
    """
    Sanitizes a path component to prevent path traversal attacks.
    
    Only removes security-critical characters:
    - Path traversal sequences (..)
    - Path separators (/ and \\)
    - Null bytes (\\0)
    
    Preserves legitimate special characters like colons (:), hyphens (-), etc.
    that are commonly part of movie titles.
    
    Args:
        name: String to sanitize (e.g., movie title or year)
    
    Returns:
        Sanitized string safe for use as a filesystem path component
    
    Examples:
        "Vengadores: El despertar" -> "Vengadores: El despertar" (unchanged)
        "../../etc/passwd" -> "_.._..._etc_passwd" (path traversal blocked)
        "Movie/Bad/Path" -> "Movie_Bad_Path" (separators removed)
    """
    if not name:
        return ""
    
    # 1. Remove path traversal sequences (replace each .. with _)
    # This converts ../../etc to _.._..._etc
    while '..' in name:
        name = name.replace('..', '_', 1)  # Replace one at a time to avoid issues
    
    # 2. Remove path separators (prevent directory traversal)
    name = name.replace('/', '_').replace('\\', '_')
    
    # 3. Remove null bytes (extremely dangerous)
    name = name.replace('\0', '')
    
    # 4. Limit length (Windows has 255 char limit per path component)
    # Leave margin for " (YYYY)" and file extension
    if len(name) > 200:
        name = name[:200].strip()
    
    return name.strip()

def get_disk_free_space(path):
    """
    Returns available disk space in bytes for the filesystem containing path.
    Works cross-platform (Windows, Linux, macOS).
    
    Args:
        path: Path to check (file or directory)
    
    Returns:
        int: Available space in bytes
    """
    import shutil
    stat = shutil.disk_usage(path)
    return stat.free

def get_dir_size(path):
    """
    Calculate total size of a directory recursively.
    For files, returns file size directly.
    
    Args:
        path: Path to file or directory
    
    Returns:
        int: Total size in bytes
    """
    if os.path.isfile(path):
        return os.path.getsize(path)
    
    total_size = 0
    for dirpath, dirnames, filenames in os.walk(path):
        for filename in filenames:
            filepath = os.path.join(dirpath, filename)
            try:
                if os.path.exists(filepath):
                    total_size += os.path.getsize(filepath)
            except (OSError, PermissionError) as e:
                logger.warning(f"Could not get size of {filepath}: {e}")
                continue
    return total_size

def check_and_reserve_disk_space(source_path, dest_path, safety_buffer_percent=5, min_buffer_mb=500, existing_bytes=0):
    """
    Verifies sufficient disk space and reserves it atomically (thread-safe).
    MUST be paired with release_disk_space_reservation() after copy completes.
    
    Args:
        source_path: Path to source file/directory
        dest_path: Destination directory path
        safety_buffer_percent: Percentage buffer (default 5%)
        min_buffer_mb: Minimum buffer in MB (default 500MB)
    
    Returns:
        tuple: (success: bool, message: str, details: dict)
               details contains: {'required_bytes', 'available_bytes', 'reserved_bytes', 'source_size'}
    
    Side Effects:
        On success: Adds reservation to RESERVED_SPACE global dict
        On failure: No reservation made
    
    Thread Safety:
        Uses SPACE_LOCK to ensure atomic check-and-reserve operation
    """
    global RESERVED_SPACE, SPACE_LOCK
    
    try:
        # 1. Calculate source size
        source_size = get_dir_size(source_path)
        if source_size == 0:
            return False, "El origen está vacío (0 bytes)", {}
        
        # 2. Calculate required space with buffer
        buffer_bytes = max(
            int(source_size * (safety_buffer_percent / 100)),
            min_buffer_mb * 1024 * 1024
        )
        required_bytes = source_size - min(source_size, max(0, existing_bytes)) + buffer_bytes
        
        # 3. Thread-safe check and reserve
        with SPACE_LOCK:
            # Get actual free space on disk
            disk_free = get_disk_free_space(dest_path)
            
            # Calculate total reserved by active copies for this destination
            # Normalize path for consistent comparison
            dest_normalized = os.path.normpath(dest_path)
            total_reserved = RESERVED_SPACE.get(dest_normalized, 0)
            
            # Calculate truly available space
            available_bytes = disk_free - total_reserved
            
            # Check if sufficient
            if required_bytes > available_bytes:
                # Format sizes for error message
                def format_size(bytes_val):
                    gb = bytes_val / (1024**3)
                    if gb >= 1:
                        return f"{gb:.2f}GB"
                    else:
                        mb = bytes_val / (1024**2)
                        return f"{mb:.0f}MB"
                
                message = (
                    f"No hay espacio suficiente en disco. Se necesitan {format_size(required_bytes)} "
                    f"({format_size(source_size - min(source_size, max(0, existing_bytes)))} pendientes + {format_size(buffer_bytes)} de margen), "
                    f"solo hay {format_size(available_bytes)} disponibles"
                )
                
                if total_reserved > 0:
                    message += f", {format_size(total_reserved)} reservados por las copias activas"
                
                return False, message, {
                    'required_bytes': required_bytes,
                    'available_bytes': available_bytes,
                    'reserved_bytes': total_reserved,
                    'source_size': source_size
                }
            
            # Reserve space
            RESERVED_SPACE[dest_normalized] = total_reserved + required_bytes
            
            logger.info(
                f"Space reserved: {required_bytes / (1024**3):.2f}GB for {os.path.basename(source_path)}, "
                f"Total reserved: {RESERVED_SPACE[dest_normalized] / (1024**3):.2f}GB, "
                f"Disk free: {disk_free / (1024**3):.2f}GB"
            )
            
            return True, "Comprobación de espacio correcta", {
                'required_bytes': required_bytes,
                'available_bytes': available_bytes,
                'reserved_bytes': total_reserved,
                'source_size': source_size
            }
            
    except Exception as e:
        logger.error(f"Error al comprobar el espacio en disco: {e}")
        return False, f"Error al comprobar el espacio en disco: {str(e)}", {}

def release_disk_space_reservation(dest_path, reserved_bytes):
    """
    Releases disk space reservation. MUST be called after check_and_reserve_disk_space().
    Safe to call multiple times (idempotent).
    
    Args:
        dest_path: Destination directory path (same as used in check_and_reserve)
        reserved_bytes: Amount of bytes to release (from check_and_reserve return value)
    """
    global RESERVED_SPACE, SPACE_LOCK
    
    if reserved_bytes <= 0:
        return
    
    try:
        with SPACE_LOCK:
            dest_normalized = os.path.normpath(dest_path)
            current_reserved = RESERVED_SPACE.get(dest_normalized, 0)
            
            new_reserved = max(0, current_reserved - reserved_bytes)
            
            if new_reserved == 0:
                # Remove entry if no longer reserved
                RESERVED_SPACE.pop(dest_normalized, None)
            else:
                RESERVED_SPACE[dest_normalized] = new_reserved
            
            logger.info(
                f"Space released: {reserved_bytes / (1024**3):.2f}GB, "
                f"Remaining reserved: {new_reserved / (1024**3):.2f}GB"
            )
    except Exception as e:
        logger.error(f"Error releasing disk space reservation: {e}")

def get_copy_progress():
    with COPY_LOCK:
        waiting = [h for h in COPY_WAITING if h not in STOP_FLAGS]
        active_name = COPY_NAMES.get(next(iter(COPY_ACTIVE), None), '')
        snapshot = {h: dict(progress) for h, progress in list(COPY_PROGRESS.items())}
        for value in snapshot.values():
            value['queue_paused'] = QUEUE_PAUSED.is_set()
        for position, torrent_hash in enumerate(waiting, 1):
            if torrent_hash in snapshot:
                snapshot[torrent_hash].update(queue_position=position, queue_total=len(waiting),
                                              active_copy=active_name)
        return snapshot

def stop_copy(torrent_hash):
    """Persist a manual hold before signalling an active or queued transfer."""
    from .tmdb import SYNC_LOCK
    cleanup_job = None
    with SYNC_LOCK, COPY_LOCK:
        movie = Movie.get_or_none(Movie.torrent_hash == torrent_hash)
        if movie:
            Movie.update(copy_paused=True, copy_pause_reason='manual').where(Movie.torrent_hash == torrent_hash).execute()
        job = CopyJob.get_or_none(CopyJob.torrent_hash == torrent_hash)
        resumable = job and json.loads(job.options_json).get('_verification_required', False)
        # Orphan job: its movie was deleted/ignored and no worker owns it, so
        # nothing will ever consume a stop request; cancel it outright.
        orphan = job and (movie is None or movie.ignored) \
            and torrent_hash not in COPY_ACTIVE and torrent_hash not in COPY_PROGRESS
        if job and (job.state in ('queued', 'running') or (resumable and job.state == 'error')):
            # A saved stop remains pending until its owned temporary files are cleaned.
            state = 'cancelled' if orphan else \
                'running' if resumable or torrent_hash in COPY_ACTIVE or job.state == 'running' else 'cancelled'
            CopyJob.update(state=state, stop_requested=True,
                           updated_at=datetime.datetime.now()).where(CopyJob.id == job.id).execute()
            if resumable and torrent_hash not in COPY_PROGRESS:
                cleanup_job = CopyJob.get_by_id(job.id)
                register_copy_job(cleanup_job)
        active = torrent_hash in COPY_PROGRESS
        if active:
            STOP_FLAGS.add(torrent_hash)
            COPY_CONDITION.notify_all()
        result = bool(movie or active or job)
    if cleanup_job:
        threading.Thread(target=Context().run, args=(run_copy_job, cleanup_job.id), daemon=True).start()
    return result

def wait_for_copy_resume(torrent_hash):
    """Pause at a block boundary without converting pause into cancellation."""
    check_copy_cancelled(torrent_hash)
    started = time.monotonic()
    previous = None
    waited = False
    with COPY_CONDITION:
        while QUEUE_PAUSED.is_set():
            check_copy_cancelled(torrent_hash)
            progress = COPY_PROGRESS.setdefault(torrent_hash, {'status': 'copying'})
            if not waited:
                previous = progress.get('phase')
            progress.update(phase='paused', speed=0)
            waited = True
            COPY_CONDITION.wait(timeout=.1)
        check_copy_cancelled(torrent_hash)
        if waited and torrent_hash in COPY_PROGRESS:
            COPY_PROGRESS[torrent_hash]['phase'] = previous
    return time.monotonic() - started if waited else 0


def set_copy_queue_paused(paused):
    if not isinstance(paused, bool):
        raise ValueError('El estado de pausa debe ser verdadero o falso')
    if paused:
        # An old active receptor cannot honour a pause without deleting its partial.
        with COPY_LOCK:
            active_jobs = list(CopyJob.select().where(CopyJob.torrent_hash.in_(list(COPY_ACTIVE)))) if COPY_ACTIVE else []
        for job in active_jobs:
            options = json.loads(job.options_json)
            if options.get('receptor_enabled'):
                host, port = options.get('receptor_host'), options.get('receptor_port', 8095)
                response = requests.get(f'http://{host}:{port}/ping', timeout=5)
                response.raise_for_status()
                if response.json().get('queue_pause') is not True:
                    raise ValueError('Actualiza y reinicia el receptor a 4.5.13 antes de pausar una copia activa')
    with COPY_CONDITION:
        with CopyQueueControl._meta.database.atomic():
            CopyQueueControl.insert(id=1, paused=paused).on_conflict_replace().execute()
        if paused:
            QUEUE_PAUSED.set()
        else:
            QUEUE_PAUSED.clear()
        COPY_CONDITION.notify_all()
    trigger_movies_update_callback()
    return get_copy_queue_snapshot()


def change_copy_priority(torrent_hash, direction):
    if direction not in ('up', 'down', 'first'):
        raise ValueError('Prioridad no válida')
    with COPY_CONDITION:
        with CopyJob._meta.database.atomic():
            queued = list(CopyJob.select().where((CopyJob.state == 'queued') & (CopyJob.stop_requested == False)).order_by(CopyJob.queue_order, CopyJob.id))
            hashes = [job.torrent_hash for job in queued if job.torrent_hash not in COPY_ACTIVE]
            if torrent_hash not in hashes:
                raise ValueError('Solo se puede cambiar la prioridad de una copia en cola')
            index = hashes.index(torrent_hash)
            target = 0 if direction == 'first' else max(0, index-1) if direction == 'up' else min(len(hashes)-1, index+1)
            hashes.insert(target, hashes.pop(index))
            for order, hash_value in enumerate(hashes, 1):
                CopyJob.update(queue_order=order).where(CopyJob.torrent_hash == hash_value).execute()
        # Restore-running jobs keep precedence; admitted waiting jobs follow saved order.
        movable = set(hashes)
        fixed = [hash_value for hash_value in COPY_WAITING if hash_value not in movable]
        COPY_WAITING[:] = fixed + [hash_value for hash_value in hashes if hash_value in COPY_WAITING]
        COPY_CONDITION.notify_all()
    trigger_movies_update_callback()
    return get_copy_queue_snapshot()


def get_copy_queue_snapshot():
    with COPY_LOCK:
        control = CopyQueueControl.get_or_none(CopyQueueControl.id == 1)
        progress = get_copy_progress()
        active = set(COPY_ACTIVE)
        jobs = list(CopyJob.select().where(CopyJob.state.in_(('queued', 'running'))).order_by(CopyJob.queue_order, CopyJob.id))
        movies = {movie.torrent_hash: movie for movie in Movie.select().where(Movie.torrent_hash.in_([job.torrent_hash for job in jobs]))}
        entries = []
        waiting = 0
        for job in sorted(jobs, key=lambda value: (value.torrent_hash not in active, value.state != 'running', value.queue_order)):
            try:
                payload = json.loads(job.torrent_json)
                if not isinstance(payload, dict):
                    payload = {}
            except (ValueError, TypeError):
                payload = {}
            current = progress.get(job.torrent_hash, {})
            is_active = job.torrent_hash in active
            if not is_active and not job.stop_requested:
                waiting += 1
            size = current.get('file_size', 0)
            copied = current.get('copied_bytes', 0)
            speed = current.get('speed', 0)
            eta = max(0, round((size-copied)/(speed*1024*1024))) if size and speed > 0 and current.get('phase') not in ('paused','verifying','validating_resume') else None
            movie = movies.get(job.torrent_hash)
            entries.append({'torrent_hash': job.torrent_hash, 'title': movie.title if movie else payload.get('name', job.torrent_hash),
                            'torrent_name': payload.get('name', job.torrent_hash), 'active': is_active,
                            'state': 'copying' if is_active else 'queued', 'stop_requested': job.stop_requested,
                            'queue_position': None if is_active or job.stop_requested else current.get('queue_position', waiting),
                            'reorderable': job.state == 'queued' and not is_active and not job.stop_requested,
                            'percent': current.get('percent', 0), 'speed': speed, 'eta_seconds': eta,
                            'phase': current.get('phase'), 'recovering': current.get('recovering', False),
                            'resumed_bytes': current.get('resumed_bytes', 0)})
        recent = []
        for job in CopyJob.select().where(CopyJob.state.in_(('completed','cancelled','error'))).order_by(CopyJob.updated_at.desc()).limit(8):
            try:
                payload = json.loads(job.torrent_json)
                if not isinstance(payload, dict):
                    payload = {}
            except (ValueError, TypeError):
                payload = {}
            recent.append({'torrent_hash': job.torrent_hash, 'title': payload.get('name', job.torrent_hash), 'state': job.state,
                           'message': job.message, 'updated_at': job.updated_at.isoformat()})
        return {'paused': bool(control and control.paused), 'entries': entries, 'recent': recent}


def check_copy_cancelled(torrent_hash):
    if torrent_hash in STOP_FLAGS:
        raise InterruptedError("Copy stopped by user")

def cleanup_copy_outputs(torrent_hash):
    """Delete task-owned files, then its directory only if empty."""
    for path in COPY_OUTPUTS.get(torrent_hash, set()):
        if os.path.isfile(path):
            os.remove(path)
    directory = COPY_DIRECTORIES.get(torrent_hash)
    if directory and os.path.isdir(directory) and not os.listdir(directory):
        os.rmdir(directory)

def copy_with_progress(src, dst, torrent_hash, speed_limit_mbps=0, overwrite=False):
    global COPY_PROGRESS, STOP_FLAGS
    check_copy_cancelled(torrent_hash)
    paused_seconds = [0]
    def cancelled():
        paused_seconds[0] += wait_for_copy_resume(torrent_hash)
    identity = source_identity(src)
    copied = 0
    mode = 'xb'
    COPY_PROGRESS[torrent_hash] = {'percent': 0, 'speed': 0, 'status': 'copying', 'phase': 'validating_resume'}
    if overwrite:
        final_destination = dst
        dst = dst + '.roverr-' + torrent_hash + '.part'
        # Track metadata before reading an existing prefix so Stop also cleans it.
        COPY_OUTPUTS.setdefault(torrent_hash, set()).update((dst, dst + '.json', dst + '.json.tmp'))
        copied, identity = prepare_resume(src, dst, final_destination, torrent_hash, cancelled)
        mode = 'r+b' if os.path.exists(dst) else 'xb'
        COPY_REPLACEMENTS.setdefault(torrent_hash, []).append((dst, final_destination))
    initial_offset = copied
    file_size = identity['size']
    chunk_size = 1024 * 1024 # 1MB chunks
    pause_baseline = paused_seconds[0]
    start_time = time.time()
    last_update = start_time
    
    COPY_PROGRESS[torrent_hash] = {
        'percent': round(copied / file_size * 100, 1) if file_size else 0,
        'speed': 0, 'status': 'copying', 'resumed_bytes': initial_offset, 'file_size': file_size, 'copied_bytes': copied
    }
    
    try:
        with open(src, 'rb') as fsrc, open(dst, mode) as fdst:
            fsrc.seek(initial_offset)
            fdst.seek(initial_offset)
            COPY_OUTPUTS.setdefault(torrent_hash, set()).add(dst)
            while True:
                cancelled()
                # Check for stop signal
                if torrent_hash in STOP_FLAGS:
                    logger.info(f"Copy stopped by user for {torrent_hash}")
                    raise InterruptedError("Copy stopped by user")

                chunk = fsrc.read(chunk_size)
                if not chunk:
                    break
                
                fdst.write(chunk)
                copied += len(chunk)
                with COPY_LOCK:
                    COPY_PROGRESS[torrent_hash].update(percent=round(copied / file_size * 100, 1) if file_size else 100, file_size=file_size, copied_bytes=copied)
                
                # Calculate Progress
                percent = (copied / file_size) * 100 if file_size else 100
                
                # Calculate Speed & Limit
                current_time = time.time()
                elapsed = current_time - start_time - (paused_seconds[0] - pause_baseline)
                if elapsed > 0:
                    speed = ((copied - initial_offset) / 1024 / 1024) / elapsed # MB/s
                else:
                    speed = 0
                
                # Update State (every 0.5s)
                if current_time - last_update > 0.5:
                    COPY_PROGRESS[torrent_hash] = {
                        'percent': round(percent, 1),
                        'speed': round(speed, 2),
                        'status': 'copying', 'resumed_bytes': initial_offset, 'file_size': file_size, 'copied_bytes': copied
                    }
                    last_update = current_time
                
                # Speed Limiting (Distributed)
                if speed_limit_mbps > 0:
                    # Calculate active copies to distribute speed
                    # Use list() to avoid runtime error if dict changes during iteration
                    active_copies = sum(1 for k, v in list(COPY_PROGRESS.items()) if v.get('status') == 'copying')
                    active_copies = max(1, active_copies) # Avoid division by zero
                    
                    effective_limit = speed_limit_mbps / active_copies
                    
                    expected_time = ((copied - initial_offset) / 1024 / 1024) / effective_limit
                    if expected_time > elapsed:
                        sleep_time = expected_time - elapsed
                        deadline = time.monotonic() + sleep_time
                        while time.monotonic() < deadline:
                            cancelled()
                            time.sleep(min(0.1, max(0, deadline - time.monotonic())))
                        
            fdst.flush()
            os.fsync(fdst.fileno())
        COPY_PROGRESS[torrent_hash] = {'percent': 100, 'speed': 0, 'status': 'copying', 'phase': 'verifying', 'resumed_bytes': initial_offset, 'file_size': file_size, 'copied_bytes': copied}
        digest = verify_copy(src, dst, identity, cancelled)
        COPY_PROGRESS[torrent_hash]['sha256'] = digest
            
    except InterruptedError:
        # The operation owns cleanup; propagate cancellation so no success
        # history, notification or later file copy is emitted.
        raise

    except Exception as e:
        logger.error(f"Error copying file: {e}")
        COPY_PROGRESS[torrent_hash] = {
            'percent': 0,
            'speed': 0,
            'status': 'error'
        }
        # Don't delete file on error, maybe user wants to resume? 
        # Actually for now let's leave it.
        raise e

def find_file_in_path(base_path, filename):
    """
    Recursively search for a file in base_path.
    Returns the full path if found, else None.
    """
    if not base_path or not os.path.exists(base_path):
        return None

    # 1. Try direct path first (fastest)
    direct_path = os.path.join(base_path, filename)
    if os.path.exists(direct_path):
        return direct_path
        
    # 2. Recursive search
    for root, dirs, files in os.walk(base_path):
        if filename in files:
            return os.path.join(root, filename)
            
    return None

from .client import get_qb_client

def copy_title_year(torrent, item):
    match = re.search(r"(.+?)\s*\((\d{4})\)", item)
    if match:
        title, year = match[1], match[2]
    else:
        movie = Movie.get_or_none(Movie.torrent_hash == torrent.hash)
        title = (movie.title or '').strip() if movie else ''
        year = str(movie.year or '').strip() if movie else ''
        if not title or not re.fullmatch(r'[0-9]{4}', year):
            raise ValueError('Identifica la película en Roverr para obtener su título y año antes de copiarla.')
    title = sanitize_path_component(title.strip()).strip()
    if not title:
        raise ValueError('El título de la película no permite crear una carpeta de destino.')
    return title, year


def copy_paths(torrent, settings):
    item = os.path.basename(torrent.content_path.replace('\\', '/').rstrip('/'))
    title, year = copy_title_year(torrent, item)
    folder = f"{title} ({year})"
    source_base = settings.get('local_source_path')
    dest_base = settings.get('local_dest_path')
    if not source_base or not dest_base:
        raise ValueError('Source and destination paths are required')
    source = find_file_in_path(source_base, item)
    if not source:
        if not settings.get('receptor_enabled'):
            raise FileNotFoundError(f'Source not found: {item}')
        source = torrent.content_path
    destination = os.path.join(dest_base, folder)
    if os.path.commonpath([os.path.realpath(destination), os.path.realpath(dest_base)]) != os.path.realpath(dest_base):
        raise ValueError('Destination escapes library directory')
    if settings.get('receptor_enabled'):
        for line in settings.get('receptor_path_mapping', '').splitlines():
            if '=' not in line:
                continue
            linux, windows = (value.strip() for value in line.split('=', 1))
            for key, value in [('source', source), ('destination', destination)]:
                if linux and (value == linux or value.startswith(linux.rstrip('/') + '/')):
                    mapped = (windows + value[len(linux):]).replace('/', '\\')
                    if key == 'source':
                        source = mapped
                    else:
                        destination = mapped
    return source, destination, folder

def inspect_torrent_copy(torrent, settings):
    source, destination, folder = copy_paths(torrent, settings)
    if settings.get('receptor_enabled'):
        host, port = settings.get('receptor_host'), settings.get('receptor_port', 8095)
        response = requests.post(f'http://{host}:{port}/inspect', json={
            'source': source, 'destination': destination, 'folder_name': folder
        }, timeout=15)
        if response.status_code == 404:
            raise ValueError('Actualiza y reinicia el receptor del PC para comparar archivos (4.5.4)')
        if response.status_code != 200:
            try:
                message = response.json().get('error', 'Error al comparar los archivos en el receptor')
            except ValueError:
                message = 'El receptor no pudo comparar los archivos'
            raise ValueError(message)
        response.raise_for_status()
        info = response.json()
        if not info.get('verified_resume') or info.get('queue_pause') is not True:
            raise ValueError('Actualiza y reinicia el receptor del PC a 4.5.13 para copiar, pausar y reanudar')
        if not isinstance(info.get('files'), list) or not info.get('fingerprint'):
            raise ValueError('El receptor no devolvió una comparación válida')
        info['location'] = f'Receptor {host}:{port}'
    else:
        info = inspect_files(source, destination, folder)
        info['location'] = 'Home Assistant'
    info['torrent_hash'] = torrent.hash
    info['torrent_name'] = torrent.name
    return info

def commit_copy_outputs(torrent, settings):
    replacements = COPY_REPLACEMENTS.get(torrent.hash, [])
    if not replacements:
        return
    current = inspect_torrent_copy(torrent, settings)
    if current['fingerprint'] != settings['_copy_fingerprint']:
        raise ValueError('Los archivos cambiaron durante la copia. Vuelve a comparar el destino.')
    with COPY_LOCK:
        check_copy_cancelled(torrent.hash)
        for temporary, final in replacements:
            os.replace(temporary, final)
            remove_resume_metadata(temporary)
            COPY_OUTPUTS.get(torrent.hash, set()).discard(temporary)

JOB_OPTION_KEYS = ('receptor_enabled', 'receptor_host', 'receptor_port',
                   'receptor_path_mapping', 'local_source_path', 'local_dest_path',
                   'copy_speed_limit', '_overwrite', '_stage_all', '_copy_fingerprint', '_copy_destinations', '_verification_required', '_copy_attempt_id')

def save_copy_job(torrent, settings):
    """Commit an admission before returning success; never store credentials."""
    payload = {key: getattr(torrent, key) for key in ('hash', 'name', 'content_path', 'progress')}
    options = {key: settings[key] for key in JOB_OPTION_KEYS if key in settings}
    options['receptor_enabled'] = bool(settings.get('receptor_enabled', False))
    with CopyJob._meta.database.atomic():
        order = (CopyJob.select(fn.MAX(CopyJob.queue_order)).scalar() or 0) + 1
        values = dict(queue_order=order, state='queued', stop_requested=False,
                      history_floor=MoveHistory.select(fn.MAX(MoveHistory.id)).scalar() or 0,
                      torrent_json=json.dumps(payload, ensure_ascii=False),
                      options_json=json.dumps(options, ensure_ascii=False), message=None,
                      updated_at=datetime.datetime.now())
        existing = CopyJob.get_or_none(CopyJob.torrent_hash == torrent.hash)
        if existing:
            CopyJob.update(**values).where(CopyJob.id == existing.id).execute()
            return CopyJob.get_by_id(existing.id)
        return CopyJob.create(torrent_hash=torrent.hash, **values)

def register_copy_job(job):
    if job.torrent_hash in COPY_PROGRESS:
        return False
    payload = json.loads(job.torrent_json)
    movie = Movie.get_or_none(Movie.torrent_hash == job.torrent_hash)
    COPY_PROGRESS[job.torrent_hash] = {'percent': 0, 'speed': 0, 'status': 'queued'}
    COPY_WAITING.append(job.torrent_hash)
    COPY_NAMES[job.torrent_hash] = movie.title if movie else payload['name']
    return True

def recover_copy_jobs():
    """Register the old active job first, then all waiting jobs in saved order."""
    launch = []
    with RECOVERY_LOCK, COPY_LOCK:
        control = CopyQueueControl.get_or_none(CopyQueueControl.id == 1)
        if control and control.paused:
            QUEUE_PAUSED.set()
        else:
            QUEUE_PAUSED.clear()
        jobs = sorted(CopyJob.select().where(CopyJob.state.in_(('queued', 'running'))),
                      key=lambda job: (job.state != 'running', job.queue_order))
        for old_job in jobs:
            job = CopyJob.get_by_id(old_job.id)
            if job.state not in ('queued', 'running'):
                continue
            # Never resurrect copies of movies deleted from the panel or
            # ignored: cancel those orphan jobs instead of re-queueing them.
            movie = Movie.get_or_none(Movie.torrent_hash == job.torrent_hash)
            if movie is None or movie.ignored:
                CopyJob.update(state='cancelled', stop_requested=True,
                               message='Película eliminada del panel; tarea de copia cancelada',
                               updated_at=datetime.datetime.now()).where(CopyJob.id == job.id).execute()
                logger.info(f"Cancelled orphan copy job {job.id} ({job.torrent_hash}): movie deleted or ignored")
                continue
            try:
                if register_copy_job(job):
                    launch.append(job.id)
            except Exception as error:
                CopyJob.update(state='error', message=str(error)).where(CopyJob.id == job.id).execute()
                logger.error(f"Cannot restore copy job {job.id}: {error}")
    for job_id in launch:
        threading.Thread(target=Context().run, args=(run_copy_job, job_id), daemon=True).start()
    CopyJob._meta.database.close()
    return len(launch)

def cleanup_remote_partial(torrent, settings):
    _, destination, _ = copy_paths(torrent, settings)
    host, port = settings.get('receptor_host'), settings.get('receptor_port', 8095)
    response = requests.post(f'http://{host}:{port}/cleanup', json={
        'task_id': torrent.hash, 'destination': destination,
        'files': settings.get('_copy_destinations', [])}, timeout=15)
    response.raise_for_status()
    _record_history(torrent_name=torrent.name, source_path='', dest_path=destination,
                    status='cancelled', message='Copia detenida; archivos parciales eliminados')
    trigger_movies_update_callback()
    return True


def recover_remote_copy(torrent, settings):
    """An unreachable receptor is uncertain, not proof that copying stopped."""
    host, port = settings.get('receptor_host'), settings.get('receptor_port', 8095)
    while True:
        COPY_PROGRESS[torrent.hash].update(recovering=True)
        try:
            response = requests.get(f'http://{host}:{port}/status/{torrent.hash}', timeout=5)
            if response.status_code == 404:
                if torrent.hash in STOP_FLAGS and settings.get('_verification_required'):
                    return cleanup_remote_partial(torrent, settings)
                COPY_PROGRESS[torrent.hash]['recovering'] = False
                return False
            response.raise_for_status()
            data = response.json()
            status = data.get('status')
            if torrent.hash in STOP_FLAGS and settings.get('_verification_required') and status != 'copying':
                return cleanup_remote_partial(torrent, settings)
            if torrent.hash in STOP_FLAGS and status == 'copying':
                settings['_copy_attempt_id'] = data.get('attempt_id')
            if settings.get('_copy_attempt_id') and data.get('attempt_id') != settings['_copy_attempt_id']:
                if status == 'copying':
                    check_copy_cancelled(torrent.hash)
                    time.sleep(2)
                    continue
                COPY_PROGRESS[torrent.hash]['recovering'] = False
                return False
            if status == 'not_found':
                COPY_PROGRESS[torrent.hash]['recovering'] = False
                return False
            if status in ('copying', 'done', 'error', 'cancelled'):
                source, _, folder = copy_paths(torrent, settings)
                local_destination = os.path.join(settings['local_dest_path'], folder)
                COPY_PROGRESS[torrent.hash]['recovering'] = False
                _poll_receptor_status(torrent, host, port, source, local_destination,
                                      settings, folder, '')
                return not settings.pop('_remote_lost', False)
            raise ValueError('Receptor returned an unknown copy state')
        except (requests.RequestException, ValueError) as error:
            Movie.update(status_reason=f'Recuperando copia: no se puede confirmar el estado del receptor ({error})').where(Movie.torrent_hash == torrent.hash).execute()
            time.sleep(2)

def finish_copy_job(job, torrent):
    history = MoveHistory.select().where((MoveHistory.torrent_name == torrent.name) &
                                        (MoveHistory.id > job.history_floor) & (MoveHistory.copy_job_id == job.id)).order_by(MoveHistory.id.desc()).first()
    stopped = torrent.hash in STOP_FLAGS or CopyJob.get_by_id(job.id).stop_requested
    if history and history.status in ('success', 'manual'):
        state, message = 'completed', None
        Movie.update(status_reason=None).where(Movie.torrent_hash == torrent.hash).execute()
    elif stopped or (history and history.status == 'cancelled'):
        state, message = 'cancelled', 'Copy stopped by user'
        Movie.update(copy_paused=True, copy_pause_reason='manual').where(Movie.torrent_hash == torrent.hash).execute()
    else:
        state = 'error'
        message = history.message if history else 'La copia terminó sin confirmar el resultado; vuelve a iniciarla'
        if not history:
            _record_history(torrent_name=torrent.name, source_path='', dest_path='',
                               status='error', message=message)
    CopyJob.update(state=state, message=message, updated_at=datetime.datetime.now()).where(CopyJob.id == job.id).execute()

def discard_local_job_temporaries(torrent_hash, settings):
    """Remove only deterministic temporary files owned by this saved job."""
    base = os.path.realpath(settings['local_dest_path'])
    for destination in settings.get('_copy_destinations', []):
        temporary = destination + '.roverr-' + torrent_hash + '.part'
        resolved = os.path.realpath(temporary)
        if os.path.commonpath([base, resolved]) != base or resolved == base:
            raise ValueError('Saved temporary destination escapes library directory')
        removed = os.path.isfile(temporary) or os.path.isfile(temporary + '.json') or os.path.isfile(temporary + '.json.tmp')
        if os.path.isfile(temporary):
            os.remove(temporary)
        remove_resume_metadata(temporary)
        if removed:
            directory = os.path.dirname(temporary)
            if os.path.isdir(directory) and os.path.realpath(directory) != base and not os.listdir(directory):
                os.rmdir(directory)

def run_copy_job(job_id):
    job = CopyJob.get_by_id(job_id)
    torrent_hash = job.torrent_hash
    torrent = None
    settings = {}
    previous_job = getattr(COPY_JOB_CONTEXT, 'job_id', None)
    COPY_JOB_CONTEXT.job_id = job_id
    try:
        torrent = SimpleNamespace(**json.loads(job.torrent_json))
        settings = dict(load_settings(), **json.loads(job.options_json))
        with copy_turn(torrent_hash, allow_stopped=settings.get('receptor_enabled', False) and (job.state == 'running' or settings.get('_verification_required', False)), allow_paused=job.state == 'running' and settings.get('receptor_enabled', False)):
            CopyJob.update(state='running', updated_at=datetime.datetime.now()).where(CopyJob.id == job.id).execute()
            if job.stop_requested:
                STOP_FLAGS.add(torrent_hash)
            while True:
                # A recorded success also covers a crash between final file
                # commit/history and marking the durable job complete.
                recorded = MoveHistory.select().where((MoveHistory.torrent_name == torrent.name) &
                           (MoveHistory.id > job.history_floor) & (MoveHistory.copy_job_id == job.id) & MoveHistory.status.in_(('success', 'manual'))).exists()
                if recorded:
                    break
                if settings.get('receptor_enabled') and recover_remote_copy(torrent, settings):
                    break
                check_copy_cancelled(torrent_hash)
                current = inspect_torrent_copy(torrent, settings)
                if current['fingerprint'] != settings['_copy_fingerprint']:
                    Movie.update(copy_paused=True, copy_pause_reason='conflict').where(Movie.torrent_hash == torrent_hash).execute()
                    _record_history(torrent_name=torrent.name, status='error',
                                       message='Los archivos cambiaron desde que se guardó la cola. Pulsa Copy para comparar.',
                                       source_path=current['source_path'], dest_path=current['destination_path'])
                    break
                process_single_torrent(None, torrent, settings)
                history = MoveHistory.select().where((MoveHistory.torrent_name == torrent.name) &
                                                    (MoveHistory.id > job.history_floor) & (MoveHistory.copy_job_id == job.id)).order_by(MoveHistory.id.desc()).first()
                if settings.pop('_remote_lost', False) or (settings.get('receptor_enabled') and history and history.status == 'receptor_offline'):
                    time.sleep(2)
                    continue
                break
    except InterruptedError:
        if torrent and not settings.get('receptor_enabled'):
            try:
                discard_local_job_temporaries(torrent_hash, settings)
            except OSError as error:
                settings['_cleanup_pending'] = True
                Movie.update(status_reason=f'Limpieza pendiente; se reintentará automáticamente: {error}').where(Movie.torrent_hash == torrent_hash).execute()
    except Exception as error:
        logger.error(f'Persistent copy job {job_id} failed: {error}')
        if torrent:
            _record_history(torrent_name=torrent.name, source_path='', dest_path='', status='error', message=str(error))
        else:
            CopyJob.update(state='error', message=str(error)).where(CopyJob.id == job_id).execute()
    finally:
        if torrent and not settings.get('_cleanup_pending'):
            finish_copy_job(job, torrent)
        COPY_JOB_CONTEXT.job_id = previous_job
        Movie._meta.database.close()
        with COPY_LOCK:
            COPY_PROGRESS.pop(torrent_hash, None)
            COPY_NAMES.pop(torrent_hash, None)
            STOP_FLAGS.discard(torrent_hash)
            COPY_OUTPUTS.pop(torrent_hash, None)
            COPY_DIRECTORIES.pop(torrent_hash, None)
            COPY_REPLACEMENTS.pop(torrent_hash, None)
        trigger_movies_update_callback()

def manual_move(torrent_hash, config_ignored=None, automatic=False, decision=None):
    """
    Manually triggers a move operation for a specific torrent
    """
    logger.info("=" * 80)
    logger.info(f"­ƒôª [MOVE] MANUAL MOVE STARTED - Hash: {torrent_hash[:8]}...")
    logger.info("=" * 80)
    
    settings = load_settings()
    try:
        qb = get_qb_client(settings)
        qb.auth_log_in()
        
        torrents = qb.torrents_info(torrent_hashes=torrent_hash)
        if not torrents:
            return {"success": False, "message": "Torrent no encontrado"}
            
        torrent = torrents[0]
        
        if torrent.progress < 1:
            return {"success": False, "message": "La descarga aún no ha terminado"}
        with COPY_LOCK:
            if torrent_hash in COPY_PROGRESS:
                return {"success": True, "status": "started", "message": "La copia ya está en cola o en curso"}
            saved = CopyJob.get_or_none(CopyJob.torrent_hash == torrent_hash)
            if saved and saved.state in ('queued', 'running'):
                return {"success": True, "status": "started", "message": "La copia espera la recuperación de la cola guardada"}
        inspection = inspect_torrent_copy(torrent, settings)
        action = (decision or {}).get('action')
        if action not in (None, 'overwrite', 'keep'):
            return {"success": False, "message": "La decisión de copia no es válida"}
        stale = decision is not None and decision.get('fingerprint') != inspection['fingerprint']
        if stale or (inspection['conflict'] and action is None):
            if automatic:
                Movie.update(copy_paused=True, copy_pause_reason='conflict').where(Movie.torrent_hash == torrent_hash).execute()
            return {"success": False, "status": "conflict", "comparison": inspection,
                    "message": "Los archivos han cambiado; revisa la comparación" if stale else "El archivo de destino ya existe"}
        if action == 'keep':
            if not inspection['all_destinations_exist']:
                return {"success": False, "message": "Faltan archivos de destino; no se puede marcar como copiada"}
            _record_history(torrent_name=torrent.name, status='manual',
                               message='Existing destination kept by user',
                               source_path=inspection['source_path'],
                               dest_path=os.path.join(settings['local_dest_path'], inspection['folder_name']))
            Movie.update(status='moved_manually', copy_paused=True, copy_pause_reason='manual').where(Movie.torrent_hash == torrent_hash).execute()
            CopyJob.update(state='completed', message='Existing destination kept by user').where(CopyJob.torrent_hash == torrent_hash).execute()
            trigger_movies_update_callback()
            return {"success": True, "status": "marked", "message": "Archivo conservado y película marcada como copiada"}
        settings = dict(settings, _verification_required=True, _copy_attempt_id=uuid.uuid4().hex, _overwrite=action == 'overwrite', _stage_all=True,
                        _copy_fingerprint=inspection['fingerprint'],
                        _copy_destinations=[row['destination']['path'] for row in inspection['files']])
        with COPY_LOCK:
            movie = Movie.get_or_none(Movie.torrent_hash == torrent_hash)
            if automatic and movie and movie.copy_paused:
                return {"success": False, "message": "La copia está detenida hasta que la inicies manualmente"}
            if torrent_hash in COPY_PROGRESS:
                return {"success": True, "status": "started", "message": "La copia ya está en cola o en curso"}
            if not automatic and movie:
                Movie.update(copy_paused=False, copy_pause_reason=None, status_reason=None).where(Movie.torrent_hash == torrent_hash).execute()
            STOP_FLAGS.discard(torrent_hash)
            existing_job = CopyJob.get_or_none(CopyJob.torrent_hash == torrent_hash)
            if existing_job and existing_job.state in ('queued', 'running'):
                return {"success": True, "status": "started", "message": "Copia guardada en la cola persistente"}
            job = save_copy_job(torrent, settings)
            register_copy_job(job)

        threading.Thread(target=Context().run, args=(run_copy_job, job.id), daemon=True).start()

        return {"success": True, "status": "started", "message": f"Procesando {torrent.name} en segundo plano"}
    except Exception as e:
        return {"success": False, "message": str(e)}

def mark_as_moved(torrent_hash, config_ignored=None):
    settings = load_settings()
    try:
        qb = get_qb_client(settings)
        qb.auth_log_in()
        
        torrents = qb.torrents_info(torrent_hashes=torrent_hash)
        if not torrents:
             return {"success": False, "message": "Torrent no encontrado"}
        
        torrent = torrents[0]
        _record_history(torrent_name=torrent.name, status='manual', message="Manually marked as moved", source_path="", dest_path="")
        return {"success": True, "message": "Marcada como copiada"}
    except Exception as e:
        return {"success": False, "message": str(e)}

def staged_allocated_bytes(torrent_hash, settings):
    """Credit only regular files at the saved, contained task-owned paths."""
    if not settings.get('_stage_all'):
        return 0
    base = os.path.realpath(settings['local_dest_path'])
    total = 0
    for destination in settings.get('_copy_destinations', []):
        path = destination + '.roverr-' + torrent_hash + '.part'
        if os.path.commonpath([base, os.path.realpath(path)]) != base or os.path.islink(path):
            raise ValueError('El archivo parcial sale de la biblioteca')
        if os.path.isfile(path):
            total += os.path.getsize(path)
    return total


def process_single_torrent(qb, torrent, settings):
    logger.info(f"Processing: {torrent.name}")
    
    # 2. Check Content Path
    content_path = torrent.content_path
    normalized_path = content_path.replace('\\', '/')
    item_name = os.path.basename(normalized_path.rstrip('/'))
    
    # Determine Source Path
    local_source = settings.get('local_source_path')
    
    if not local_source:
        logger.error("No local_source_path configured in settings.")
        return

    source_path = find_file_in_path(local_source, item_name)
    
    if not source_path:
        receptor_enabled = settings.get('receptor_enabled', False)
        if receptor_enabled:
            source_path = content_path
            logger.info(f"Local file not found in {local_source}, but Receptor is enabled. Falling back to content_path: {content_path}")
        else:
            logger.warning(f"Could not find {item_name} in {local_source}")
            _record_history(torrent_name=torrent.name, status='error', message=f"File not found in {local_source}", source_path="", dest_path="")
            return

    title, year = copy_title_year(torrent, item_name)
    folder_name = f"{title} ({year})"
    
    # Destination Path
    local_dest = settings.get('local_dest_path')
    if not local_dest:
        logger.error("No local_dest_path configured in settings.")
        return

    dest_dir = os.path.join(local_dest, folder_name)
    
    # 5. Security Check: Verify destination is within expected directory
    # This prevents path traversal even if sanitization is bypassed
    try:
        dest_real = os.path.realpath(dest_dir)
        local_real = os.path.realpath(local_dest)
        
        # Ensure dest_real starts with local_real + os.sep) and dest_real != local_real:
        if not dest_real.startswith(local_real + os.sep) and dest_real != local_real:
            logger.error(f"SECURITY: Path traversal attempt detected! Torrent: {torrent.name}")
            logger.error(f"  Expected base: {local_real}")
            logger.error(f"  Attempted path: {dest_real}")
            _record_history(
                torrent_name=torrent.name,
                status='error',
                message="Path traversal attempt blocked by security check",
                source_path=source_path,
                dest_path=""
            )
            return
    except Exception as e:
        logger.error(f"Error in path security check: {e}")
        return
    
    logger.info(f"Destination directory: {dest_dir}")
    
    try:
        limit = settings.get('copy_speed_limit', 10)
        logger.info("=" * 80)
        logger.info(f"­ƒôü [COPY] COPY STARTED")
        logger.info(f"­ƒôü [COPY] Source: {os.path.basename(source_path)}")
        logger.info(f"­ƒôü [COPY] Destination: {os.path.basename(dest_dir)}")
        logger.info("=" * 80)
        
        logger.debug(f"­ƒöº [COPY] Full source path: {source_path}")
        logger.debug(f"­ƒöº [COPY] Full destination path: {dest_dir}")
        logger.debug(f"­ƒöº [COPY] Speed limit: {limit} MB/s")
        
        logger.info(f"Using copy speed limit: {limit} MB/s")
        
        # === RECEPTOR LOGIC (Offloaded Copy) ===
        receptor_enabled = settings.get('receptor_enabled', False)
        if receptor_enabled:
            host = settings.get('receptor_host')
            port = settings.get('receptor_port', 8095)
            
            if not host:
                logger.error("Receptor is enabled but no host is configured.")
                _record_history(torrent_name=torrent.name, status='error', message="Receptor host missing", source_path=source_path, dest_path=dest_dir)
                return
                
            logger.info(f"Receptor is ENABLED. Offloading copy to {host}:{port}")
            try:
                # Apply path mapping if configured
                mapping_str = settings.get('receptor_path_mapping', '')
                receptor_source = source_path
                receptor_dest = dest_dir
                
                if mapping_str:
                    for line in mapping_str.split('\n'):
                        line = line.strip()
                        if '=' in line:
                            linux_path, win_path = line.split('=', 1)
                            linux_path = linux_path.strip()
                            win_path = win_path.strip()
                            if receptor_source.startswith(linux_path):
                                receptor_source = receptor_source.replace(linux_path, win_path, 1).replace('/', '\\')
                            if receptor_dest.startswith(linux_path):
                                receptor_dest = receptor_dest.replace(linux_path, win_path, 1).replace('/', '\\')
                
                logger.info(f"Receptor mapped path: Src: {receptor_source}")
                logger.info(f"Receptor mapped path: Dst: {receptor_dest}")
                
                # 1. Inform the Receptor to start copying
                payload = {
                    "task_id": torrent.hash,
                    "source": receptor_source,
                    "destination": receptor_dest,
                    "folder_name": folder_name,
                    "overwrite": settings.get('_overwrite', False),
                    "stage_all": settings.get('_stage_all', False),
                    "fingerprint": settings.get('_copy_fingerprint'),
                    "attempt_id": settings.get("_copy_attempt_id"),
                    "paused": QUEUE_PAUSED.is_set()
                }
                
                resp = requests.post(f"http://{host}:{port}/copy", json=payload, timeout=5)
                
                if resp.status_code in [200, 202]:
                    data = resp.json()
                    if data.get("status") in ["started", "already_running", "accepted"]:
                        logger.info(f"Receptor accepted copy task for {torrent.hash}")
                        # Update progress tracking so UI shows "copying"
                        COPY_PROGRESS[torrent.hash] = {
                            'percent': 0,
                            'speed': 0,
                            'status': 'copying',
                            'is_receptor': True
                        }
                        # Start background thread to poll Receptor status
                        _poll_receptor_status(torrent, host, port, source_path, dest_dir, settings, title, year)
                        return
                    else:
                        error_msg = data.get("error_msg") or data.get("message") or data.get("error") or "Unknown Receptor Error"
                        logger.error(f"Receptor returned error: {error_msg}")
                        _record_history(torrent_name=torrent.name, status='error', message=f"Receptor: {error_msg}", source_path=source_path, dest_path=dest_dir)
                        return
                else:
                    logger.error(f"Receptor HTTP error: {resp.status_code}")
                    _record_history(torrent_name=torrent.name, status='receptor_offline', message=f"Receptor HTTP {resp.status_code}", source_path=source_path, dest_path=dest_dir)
                    return
            except requests.exceptions.RequestException as e:
                logger.warning(f"Receptor is unreachable ({e}). Marking as waiting for automatic retry.")
                _record_history(torrent_name=torrent.name, status='receptor_offline', message="Receptor unreachable, waiting...", source_path=source_path, dest_path=dest_dir)
                return
        
        # === LOCAL COPY LOGIC (Fallback / Default) ===
        check_copy_cancelled(torrent.hash)
        COPY_DIRECTORIES[torrent.hash] = dest_dir
        os.makedirs(dest_dir, exist_ok=True)
        # If it's a file
        if os.path.isfile(source_path):
            logger.info(f"Source is a file: {source_path}")
            ext = os.path.splitext(item_name)[1]
            new_name = f"{folder_name}{ext}"
            dest_file = os.path.join(dest_dir, new_name)
            
            if not os.path.exists(dest_file) or settings.get('_overwrite', False):
                # Check and reserve disk space BEFORE copying
                success, message, details = check_and_reserve_disk_space(source_path, dest_dir, existing_bytes=staged_allocated_bytes(torrent.hash, settings))
                
                if not success:
                    logger.error(f"Disk space check failed for {torrent.name}: {message}")
                    _record_history(
                        torrent_name=torrent.name,
                        status='error',
                        message=f"Disk space check failed: {message}",
                        source_path=source_path,
                        dest_path=dest_file
                    )
                    return
                
                # Space reserved successfully, proceed with copy
                reserved_bytes = details['required_bytes']
                try:
                    logger.info(f"Copying {source_path} to {dest_file}")
                    copy_with_progress(source_path, dest_file, torrent.hash, limit, overwrite=settings.get('_overwrite', False) or settings.get('_stage_all', False))
                    check_copy_cancelled(torrent.hash)
                    commit_copy_outputs(torrent, settings)
                    _record_history(torrent_name=torrent.name, source_path=source_path, dest_path=dest_file, status='success', message='Contenido completo verificado con SHA-256')
                    trigger_movies_update_callback()
                    
                    # Notify Telegram: Moved
                    if settings.get('telegram_notify_on_move', True):
                        send_telegram_notification(f"­ƒÜÇ <b>Movie Moved to Library</b>\n\n­ƒÄ¼ {title} ({year})\n­ƒôé {dest_file}")

                    # Clear Watchlist if applicable
                    try:
                        movie = Movie.get_or_none(Movie.torrent_hash == torrent.hash)
                        if movie and movie.watchlist:
                            movie.watchlist = False
                            movie.watchlist_expiry = None
                            movie.save()
                            logger.info(f"Removed '{title}' ({year}) from watchlist after successful move")
                    except Exception as wl_err:
                        logger.error(f"Error clearing watchlist for {title}: {wl_err}")
                        
                finally:
                    # ALWAYS release reservation, even if copy fails
                    release_disk_space_reservation(dest_dir, reserved_bytes)

            else:
                logger.info(f"File already exists: {dest_file}")
                _record_history(torrent_name=torrent.name, status='skipped', message="Destination exists", source_path=source_path, dest_path=dest_file)
                trigger_movies_update_callback()
                
        # If it's a directory
        elif os.path.isdir(source_path):
            logger.info(f"Source is a directory: {source_path}")
            
            # Ensure the base directory exists BEFORE checking disk space, as shutil.disk_usage will crash if the directory does not exist yet for directory-based torrents.
            os.makedirs(dest_dir, exist_ok=True)
            
            # Check and reserve disk space BEFORE copying
            success, message, details = check_and_reserve_disk_space(source_path, dest_dir, existing_bytes=staged_allocated_bytes(torrent.hash, settings))
            
            if not success:
                logger.error(f"Disk space check failed for {torrent.name}: {message}")
                _record_history(
                    torrent_name=torrent.name,
                    status='error',
                    message=f"Disk space check failed: {message}",
                    source_path=source_path,
                    dest_path=dest_dir
                )
                return
            
            # Space reserved successfully, proceed with copy
            reserved_bytes = details['required_bytes']
            try:
                video_extensions = ['.mkv', '.mp4', '.avi']
                copied = False
                for root, dirs, files in os.walk(source_path):
                    for file in files:
                        if any(file.lower().endswith(ext) for ext in video_extensions):
                            # Found video
                            src_file = os.path.join(root, file)
                            ext = os.path.splitext(file)[1]
                            new_name = f"{folder_name}{ext}"
                            dest_file = os.path.join(dest_dir, new_name)
                            
                            if not os.path.exists(dest_file) or settings.get('_overwrite', False):
                                logger.info(f"Copying {src_file} to {dest_file}")
                                copy_with_progress(src_file, dest_file, torrent.hash, limit, overwrite=settings.get('_overwrite', False) or settings.get('_stage_all', False))
                                copied = True
                            else:
                                logger.info(f"File already exists: {dest_file}")
                                # Mark as skipped if at least one file exists?
                                # But we might have multiple files.
                                pass
                            
                check_copy_cancelled(torrent.hash)
                if copied:
                    commit_copy_outputs(torrent, settings)
                    _record_history(torrent_name=torrent.name, source_path=source_path, dest_path=dest_dir, status='success', message='Contenido completo verificado con SHA-256')
                    trigger_movies_update_callback()
                    
                    # Notify Telegram: Moved
                    if settings.get('telegram_notify_on_move', True):
                        send_telegram_notification(f"­ƒÜÇ <b>Movie Moved to Library</b>\n\n­ƒÄ¼ {title} ({year})\n­ƒôé {dest_dir}")

                    # Clear Watchlist if applicable
                    try:
                        movie = Movie.get_or_none(Movie.torrent_hash == torrent.hash)
                        if movie and movie.watchlist:
                            movie.watchlist = False
                            movie.watchlist_expiry = None
                            movie.save()
                            logger.info(f"Removed '{title}' ({year}) from watchlist after successful move")
                    except Exception as wl_err:
                        logger.error(f"Error clearing watchlist for {title}: {wl_err}")

                else:
                    logger.warning(f"No video files found in {source_path}")
                    _record_history(torrent_name=torrent.name, status='skipped', message="No video file found in folder", source_path=source_path, dest_path=dest_dir)
                    trigger_movies_update_callback()
                    
            finally:
                # ALWAYS release reservation, even if copy fails
                release_disk_space_reservation(dest_dir, reserved_bytes)
        else:
             logger.error(f"Source path is valid but neither file nor dir? {source_path}")
             _record_history(torrent_name=torrent.name, status='error', message="Invalid source type", source_path=source_path, dest_path="")
             trigger_movies_update_callback()

    except InterruptedError:
        logger.info(f"Copy cancelled for {torrent.name}")
        try:
            cleanup_copy_outputs(torrent.hash)
        except Exception as cleanup_error:
            settings['_cleanup_pending'] = True
            logger.error(f"Cancelled copy cleanup failed: {cleanup_error}")
            _record_history(torrent_name=torrent.name, status='error',
                               message=f"Cancelled copy cleanup failed: {cleanup_error}",
                               source_path=source_path, dest_path=dest_dir)
            trigger_movies_update_callback()
            return
        _record_history(torrent_name=torrent.name, status='cancelled',
                           message="Copy stopped by user", source_path=source_path, dest_path=dest_dir)
        trigger_movies_update_callback()
    except Exception as e:
        if isinstance(e, ValueError):
            cleanup_copy_outputs(torrent.hash)
        logger.error(f"Error moving {torrent.name}: {e}")
        _record_history(torrent_name=torrent.name, status='error', message=str(e), source_path="", dest_path="")
        trigger_movies_update_callback()

def _poll_receptor_status(torrent, host, port, source_path, dest_dir, settings, title, year):
    """
    Background thread to poll the receptor for copy progress and handle completion.
    """
    global COPY_PROGRESS, STOP_FLAGS
    
    url = f"http://{host}:{port}/status/{torrent.hash}"
    stop_url = f"http://{host}:{port}/stop/{torrent.hash}"
    
    logger.info(f"Started polling Receptor for {torrent.hash}")
    
    stop_sent = False
    pause_sent = None
    while True:
        try:
            # Check for stop signal from Roverr UI
            if torrent.hash in STOP_FLAGS and not stop_sent:
                logger.info(f"Sending stop signal to Receptor for {torrent.hash}")
                response = requests.post(stop_url, timeout=5)
                if response.status_code != 404:
                    response.raise_for_status()
                stop_sent = True
                # Keep polling until the remote writer has closed its files
                # and finished cleanup before releasing the transfer slot.
                
            wanted_pause = QUEUE_PAUSED.is_set()
            if not stop_sent and wanted_pause and pause_sent is not True:
                response = requests.post(f'http://{host}:{port}/pause/{torrent.hash}', timeout=5)
                if response.status_code != 404:
                    response.raise_for_status()
                pause_sent = True
            elif not stop_sent and not wanted_pause and pause_sent is True:
                response = requests.post(f'http://{host}:{port}/resume/{torrent.hash}', timeout=5)
                if response.status_code != 404:
                    response.raise_for_status()
                pause_sent = False
            resp = requests.get(url, timeout=3)
            
            if resp.status_code == 200:
                data = resp.json()
                status = data.get("status")
                if settings.get("_copy_attempt_id") and data.get("attempt_id") != settings["_copy_attempt_id"]:
                    settings["_remote_lost"] = True
                    break
                
                if status == "copying":
                    if data.get('phase') == 'paused' and not QUEUE_PAUSED.is_set():
                        response = requests.post(f'http://{host}:{port}/resume/{torrent.hash}', timeout=5)
                        if response.status_code != 404:
                            response.raise_for_status()
                        pause_sent = False
                    COPY_PROGRESS[torrent.hash] = {
                        'percent': data.get("percent", 0),
                        'speed': data.get("speed", 0),
                        'status': 'copying',
                        'is_receptor': True, 'phase': data.get('phase'), 'resumed_bytes': data.get('resumed_bytes', 0), 'file_size': data.get('file_size', 0), 'copied_bytes': data.get('copied_bytes', 0)
                    }
                elif status == "done":
                    if settings.get("_verification_required") and data.get("verified") is not True:
                        _record_history(torrent_name=torrent.name, source_path=source_path, dest_path=dest_dir, status="error", message="El receptor terminó sin confirmar la verificación; revisa el destino antes de marcarlo como copiado")
                        trigger_movies_update_callback()
                        break
                    # Receptor finished copying
                    logger.info(f"Receptor finished copying {torrent.hash}")
                    COPY_PROGRESS[torrent.hash] = {
                        'percent': 100,
                        'speed': 0,
                        'status': 'done',
                        'is_receptor': True
                    }
                    _record_history(torrent_name=torrent.name, source_path=source_path, dest_path=dest_dir, status='success', message='Contenido completo verificado con SHA-256' if data.get('verified') is True else None)
                    trigger_movies_update_callback()
                    
                    # Notify Telegram
                    if settings.get('telegram_notify_on_move', True):
                        send_telegram_notification(f"­ƒÜÇ <b>Movie Moved via Receptor</b>\n\n­ƒÄ¼ {title} ({year})\n­ƒôé {dest_dir}")
                        
                    # Clear Watchlist
                    try:
                        movie = Movie.get_or_none(Movie.torrent_hash == torrent.hash)
                        if movie and movie.watchlist:
                            movie.watchlist = False
                            movie.watchlist_expiry = None
                            movie.save()
                    except Exception as wl_err:
                        logger.error(f"Error clearing watchlist for {title}: {wl_err}")
                        
                    time.sleep(2)
                    if torrent.hash in COPY_PROGRESS:
                        del COPY_PROGRESS[torrent.hash]
                    break
                    
                elif status == "cancelled":
                    _record_history(torrent_name=torrent.name, source_path=source_path,
                                       dest_path=dest_dir, status='cancelled', message="Copy stopped by user")
                    trigger_movies_update_callback()
                    break
                elif status == "error":
                    if torrent.hash in STOP_FLAGS and settings.get("_verification_required"):
                        cleanup_remote_partial(torrent, settings)
                        break
                    # Receptor encountered an error
                    error_msg = data.get("error") or data.get("error_msg") or "Unknown receptor error"
                    logger.error(f"Receptor copy error for {torrent.hash}: {error_msg}")
                    _record_history(torrent_name=torrent.name, status='error', message=f"Receptor Error: {error_msg}", source_path=source_path, dest_path=dest_dir)
                    trigger_movies_update_callback()
                    if torrent.hash in COPY_PROGRESS:
                        del COPY_PROGRESS[torrent.hash]
                    break
                    
                elif status == "not_found":
                     # Task was likely cancelled or cleaned up
                     logger.warning(f"Receptor task not found (cancelled?) for {torrent.hash}")
                     if torrent.hash in COPY_PROGRESS:
                         del COPY_PROGRESS[torrent.hash]
                     break
                
            elif resp.status_code == 404:
                settings['_remote_lost'] = True
                return
            else:
                 logger.warning(f"Receptor status returned {resp.status_code} for {torrent.hash}")
                 
        except Exception as e:
            logger.error(f"Error polling receptor for {torrent.hash}: {e}")
            if torrent.hash in COPY_PROGRESS:
                COPY_PROGRESS[torrent.hash]['recovering'] = True
            
        time.sleep(1) # Poll every 1 second

def test_receptor_connection(host, port):
    """
    Tests connection to the Remote Copy Receptor.
    """
    try:
        url = f"http://{host}:{port}/"
        resp = requests.get(url, timeout=5)
        if resp.status_code == 200:
            data = resp.json()
            if data.get("service") == "Roverr Receptor":
                return True, "Conexión establecida con el receptor de Roverr."
            else:
                return False, "El puerto responde, pero el servicio no es el receptor de Roverr."
        return False, f"El receptor respondió con HTTP {resp.status_code}"
    except requests.exceptions.RequestException as e:
        logger.error(f"Receptor connection test failed: {e}")
        return False, f"No se pudo conectar con {host}:{port}. Comprueba que el receptor esté iniciado."

