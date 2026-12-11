import base64
import asyncio
import io
import json
import math
import os
import random
import re
import subprocess
import time
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests
import aiohttp
from PIL import Image, ImageOps, ImageFilter, ImageDraw

ROOT = Path(__file__).parent
INPUT = Path(r'D:\AI\Comify\input')
COMFY = 'http://127.0.0.1:8188'
OUTPUT = Path(r'D:\AI\Comify\output\Qwen-Uncensored')
MASKS = INPUT / 'qwen-simple-masks'
COMPOSITE_LOCK = threading.Lock()
PROGRESS = {}
JOB_CLIENTS = {}
JOB_DISCONNECTED = {}
PROGRESS_LOCK = threading.Lock()
IDEOGRAM_ROOT = Path(r'C:\AI\Ideogram46')
IDEOGRAM_OUTPUT = IDEOGRAM_ROOT / 'editor' / 'output'
IDEOGRAM_INPUT = IDEOGRAM_ROOT / 'editor' / 'input'
IDEOGRAM_JOBS = {}
IDEOGRAM_LOCK = threading.Lock()
IDEOGRAM_ACTIVE = None

def gpu_memory_used_mib():
    """Return total GPU use, including apps outside this editor, when available."""
    try:
        proc = subprocess.run(['nvidia-smi', '--query-gpu=memory.used', '--format=csv,noheader,nounits'],
                              capture_output=True, text=True, timeout=3,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if proc.returncode == 0:
            return int(proc.stdout.strip().splitlines()[0].strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def release_editor_models():
    # The same lock gates Qwen submissions and Ideogram startup in this editor.
    with IDEOGRAM_LOCK:
        if IDEOGRAM_ACTIVE:
            raise ValueError('Сначала дождись завершения Ideogram.')
        try:
            response = requests.get(COMFY + '/queue', timeout=5)
            response.raise_for_status()
            queue = response.json()
            if queue.get('queue_running') or queue.get('queue_pending'):
                raise ValueError('ComfyUI сейчас обрабатывает или ожидает задание. Дождись завершения.')
            before = gpu_memory_used_mib()
            response = requests.post(COMFY + '/free', json={'unload_models': True, 'free_memory': True}, timeout=10)
            response.raise_for_status()
        except (requests.RequestException, json.JSONDecodeError):
            raise ValueError('Не удалось проверить ComfyUI или отправить команду выгрузки.')
        # /free sets a flag handled asynchronously by the ComfyUI worker.
        after = None
        for _ in range(12):
            time.sleep(.5)
            after = gpu_memory_used_mib()
            if before is not None and after is not None and before - after >= 128:
                break
        return {'message': 'Команда выгрузки отправлена.', 'before_mib': before, 'after_mib': after}


def start_progress_listener(client_id, progress_node='14'):
    ready = threading.Event()
    async def listen():
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect('http://127.0.0.1:8188/ws', params={'clientId': client_id}) as ws:
                    ready.set()
                    while True:
                        message = await asyncio.wait_for(ws.receive(), timeout=900)
                        if message.type != aiohttp.WSMsgType.TEXT:
                            if message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR): break
                            continue
                        event = json.loads(message.data)
                        event_type, data = event.get('type'), event.get('data', {})
                        update = None
                        if event_type == 'progress_state':
                            step = data.get('nodes', {}).get(progress_node)
                            if step and step.get('max', 0) >= 1:
                                update = {'phase': 'sampling', 'percent': round(100 * step['value'] / step['max'])}
                        elif event_type == 'executing' and data.get('node') in ('15', '16'):
                            update = {'phase': 'finishing'}
                        if update:
                            with PROGRESS_LOCK: PROGRESS[client_id] = update
                        if event_type in ('execution_success', 'execution_error', 'execution_interrupted'): break
        except Exception:
            pass
        finally:
            ready.set()
    threading.Thread(target=lambda: asyncio.run(listen()), daemon=True).start()
    ready.wait(3)

def node(kind, **inputs):
    return {'class_type': kind, 'inputs': inputs}

def selection_instruction(prompt, full_body=False):
    """Clarify short noun-only requests without changing explicit instructions."""
    text = prompt.strip().rstrip('.!?')
    words = text.split()
    commands = {'add', 'put', 'place', 'make', 'change', 'remove', 'replace', 'delete',
                'turn', 'paint', 'draw', 'create', 'erase', 'keep', 'leave', 'move',
                'insert', 'show', 'increase', 'reduce', 'without', 'no', 'fill',
                'добавь', 'добавить', 'поставь', 'поставить', 'сделай', 'сделать',
                'измени', 'изменить', 'убери', 'убрать', 'удали', 'удалить', 'замени',
                'заменить', 'перекрась', 'нарисуй', 'оставь', 'сохрани', 'не', 'без'}
    properties = {'red', 'blue', 'green', 'yellow', 'white', 'black', 'orange', 'pink', 'purple',
                  'more', 'less', 'bigger', 'smaller', 'brighter', 'darker', 'lighter',
                  'transparent', 'realistic', 'empty', 'clear', 'larger'}
    if not words:
        return prompt
    tokens = re.findall(r"[A-Za-zА-Яа-яЁё]+", text.lower())
    # Do not reinterpret explicit actions or sentences as requests to add something.
    if not tokens or any(token in commands for token in tokens) or re.search(
            r"\b(?:is|are|should|must|has|wearing|holding|wears|stands|standing)\b", text, re.IGNORECASE):
        return prompt
    person = re.search(
        r"\b(?:poet|writer|actor|actress|singer|musician|artist|dancer|politician|"
        r"athlete|soldier|astronaut|scientist|doctor|chef|person|man|woman|girl|boy|"
        r"child|pushkin|поэт(?:а|у|ом|е)?|пушкин(?:а|у|ым|е)?|человек|мужчина|женщина)\b",
        text, re.IGNORECASE)
    if person and len(words) <= 12:
        # Only add historically recognizable details for an otherwise bare Pushkin name;
        # requests with explicit clothing or style are left to the user's description.
        pushkin_names = {'poet', 'russian', 'the', 'alexander', 'alexandr', 'aleksandr',
                         'sergeyevich', 'sergeevich', 'sergeievich', 'pushkin',
                         'поэт', 'русский', 'александр', 'сергеевич', 'пушкин', 'пушкина'}
        pushkin = ('pushkin' in tokens or 'пушкин' in tokens or 'пушкина' in tokens)
        details = (', with dark curly hair and distinctive sideburns, wearing a black '
                   '19th-century tailcoat and a white shirt' if pushkin and set(tokens) <= pushkin_names else '')
        if full_body:
            return (f'Add a realistic full-body figure of {text}{details}, standing fully within the marked area '
                    'with feet on the floor, matching the size, lighting and perspective of the photograph.')
        return f'Add a realistic, recognizable depiction of {text}{details}, fully within the marked area and matching the scene.'
    if (len(words) == 1 and re.fullmatch(r"[A-Za-z][A-Za-z\'-]*", text)
            and words[0].lower() not in commands | properties):
        article = '' if words[-1].lower().endswith('s') else 'a '
        return f'Add {article}{text} in the center of the marked area, fully inside the rectangle.'
    return prompt


def create_job(data):
    prompt = data.get('prompt', '').strip()
    if not prompt or len(prompt) > 4000:
        raise ValueError('Напиши, что изменить на картинке.')
    encoded = data.get('image', '').split(',', 1)[-1]
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) > 20 * 1024 * 1024:
        raise ValueError('Картинка должна быть меньше 20 МБ.')
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(raw)))
    if im.width * im.height > 60_000_000:
        raise ValueError('Картинка слишком большая.')
    im = im.convert('RGBA')
    ratio = max(.25, min(4, im.width / im.height))
    width = max(256, round(math.sqrt(1024 * 1024 * ratio) / 32) * 32)
    height = max(256, round(math.sqrt(1024 * 1024 / ratio) / 32) * 32)
    name = 'qwen-simple-' + uuid.uuid4().hex + '.png'
    INPUT.mkdir(parents=True, exist_ok=True)
    im.save(INPUT / name)
    mask_name = None
    model_image = name
    crop_box = None
    if data.get('mask'):
        mask_raw = base64.b64decode(data['mask'].split(',', 1)[-1], validate=True)
        if len(mask_raw) > 10 * 1024 * 1024:
            raise ValueError('Выделенная область слишком большая.')
        mask = Image.open(io.BytesIO(mask_raw)).convert('RGBA').getchannel('A').point(lambda alpha: 255 if alpha > 8 else 0)
        if mask.width * mask.height > 4_000_000 or not mask.getbbox():
            raise ValueError('Выдели область на картинке.')
        MASKS.mkdir(parents=True, exist_ok=True)
        mask_name = name + '.mask.png'
        mask.save(MASKS / mask_name)
        # Show the model where the selection is. The mask is also used after
        # generation to preserve the original pixels outside that selection.
        full_mask = mask.resize(im.size, Image.Resampling.NEAREST)
        bounds = full_mask.getbbox()
        # A small selected area becomes too tiny when the full photo is sent
        # to the model. Enlarge it together with surrounding context.
        bw, bh = bounds[2] - bounds[0], bounds[3] - bounds[1]
        if bw * bh < im.width * im.height * 0.18 and max(bw, bh) <= min(im.size) / 2.4:
            side = min(min(im.size), max(256, round(max(bw, bh) * 2.4)))
            cx, cy = (bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2
            left = max(0, min(im.width - side, cx - side // 2))
            top = max(0, min(im.height - side, cy - side // 2))
            crop_box = (left, top, left + side, top + side)
            marked = im.crop(crop_box)
            bounds = (bounds[0] - left, bounds[1] - top, bounds[2] - left, bounds[3] - top)
            width = height = 1024
        else:
            marked = im.copy()
        ImageDraw.Draw(marked).rectangle(bounds, outline=(255, 0, 0, 255), width=max(5, round(marked.width / 180)))
        model_image = 'qwen-simple-marked-' + uuid.uuid4().hex + '.png'
        marked.save(INPUT / model_image)
        prompt = ('Edit the area inside the red rectangle according to the instruction below. '
                  'Place the requested change entirely inside the red rectangle. Remove the red rectangle. '
                  'Keep the rest of the picture unchanged. Instruction: ' + selection_instruction(prompt, full_body=bh > bw * 1.35))
    g = {
        '1': node('LoadImage', image=model_image),
        '2': node('JoinImageWithAlpha', image=['1', 0], alpha=['1', 1]),
        '3': node('CLIPLoader', clip_name='qwen3vl_8b_int8_convrot.safetensors', type='qwen_image', device='default'),
        '4': node('VAELoader', vae_name='qwen_image_2.1_vae_bf16.safetensors'),
        '5': node('TextEncodeQwenImage21', clip=['3', 0], vae=['4', 0], prompt=prompt, negative_prompt='', resolution=1024, **{'images.image_1': ['2', 0]}),
        '9': node('EmptyLatentImage', width=width, height=height, batch_size=1),
        '10': node('UNETLoader', unet_name='qwen-image-2.1-step90000-INT8-ConvRot-comfy.safetensors', weight_dtype='default'),
        '11': node('LoraLoaderModelOnly', model=['10', 0], lora_name='chatrlabs-omni-turbo-8step-fp32.safetensors', strength_model=1.0),
        '12': node('QwenImage21Cache', model=['11', 0], device='auto', dtype='default'),
        '13': node('ModelSamplingFlux', model=['12', 0], max_shift=.6935483870967742, base_shift=.5, width=width, height=height),
        '14': node('KSampler', model=['13', 0], positive=['5', 0], negative=['5', 1], latent_image=['9', 0], seed=random.randrange(2**50), steps=8, cfg=1., sampler_name='euler', scheduler='simple', denoise=1.),
        '15': node('VAEDecode', samples=['14', 0], vae=['4', 0]),
        '16': node('SaveImage', images=['15', 0], filename_prefix='Qwen-Uncensored/simple-edit'),
    }
    client_id = data.get('client_id') or uuid.uuid4().hex
    try:
        client_id = uuid.UUID(client_id).hex
    except (ValueError, TypeError, AttributeError):
        raise ValueError('Некорректный идентификатор клиента.')
    start_progress_listener(client_id)
    response = requests.post(COMFY + '/prompt', json={'prompt': g, 'client_id': client_id}, timeout=30)
    response.raise_for_status()
    job = response.json()['prompt_id']
    with PROGRESS_LOCK:
        JOB_CLIENTS[job] = client_id
    if mask_name:
        (MASKS / (job + '.json')).write_text(json.dumps({'source': name, 'mask': mask_name, 'crop': crop_box}), encoding='utf-8')
    return job


def create_upscale_job(data):
    image = decode_editor_image(data.get('image', ''), preserve_alpha=True)
    scale = data.get('scale')
    if type(scale) is not int or scale not in (2, 4):
        raise ValueError('Выбери увеличение в 2 или 4 раза.')
    # The 4x model creates an intermediate image even for 2x output.
    if image.width * image.height * 16 > 40_000_000 or max(image.size) * scale > 8192:
        raise ValueError('Картинка слишком большая для увеличения. Попробуй изображение меньшего размера.')
    name = 'qwen-simple-upscale-' + uuid.uuid4().hex + '.png'
    INPUT.mkdir(parents=True, exist_ok=True)
    image.save(INPUT / name)
    graph = {
        '1': node('LoadImage', image=name),
        '2': node('UpscaleModelLoader', model_name='RealESRGAN_x4plus.safetensors'),
        '3': node('ImageUpscaleWithModel', upscale_model=['2', 0], image=['1', 0]),
    }
    output = ['3', 0]
    if scale == 2:
        graph['4'] = node('ImageScaleBy', image=output, upscale_method='lanczos', scale_by=.5)
        output = ['4', 0]
    graph['16'] = node('SaveImage', images=output, filename_prefix='Qwen-Uncensored/simple-upscale')
    client_id = data.get('client_id') or uuid.uuid4().hex
    try: client_id = uuid.UUID(client_id).hex
    except (ValueError, TypeError, AttributeError): raise ValueError('Некорректный идентификатор клиента.')
    start_progress_listener(client_id, progress_node='3')
    response = requests.post(COMFY + '/prompt', json={'prompt': graph, 'client_id': client_id}, timeout=30)
    response.raise_for_status()
    job = response.json()['prompt_id']
    with PROGRESS_LOCK: JOB_CLIENTS[job] = client_id
    if image.mode == 'RGBA' and image.getchannel('A').getextrema()[0] < 255:
        MASKS.mkdir(parents=True, exist_ok=True)
        (MASKS / ('upscale-' + job + '.json')).write_text(json.dumps({'source': name}), encoding='utf-8')
    return job


def decode_editor_image(data, preserve_alpha=False):
    try:
        raw = base64.b64decode(data.split(',', 1)[-1], validate=True)
        if len(raw) > 20 * 1024 * 1024:
            raise ValueError('Картинка должна быть меньше 20 МБ.')
        image = ImageOps.exif_transpose(Image.open(io.BytesIO(raw)))
        if image.width * image.height > 60_000_000:
            raise ValueError('Картинка слишком большая.')
        return image.convert('RGBA' if preserve_alpha and ('A' in image.getbands() or 'transparency' in image.info) else 'RGB')
    except (ValueError, TypeError):
        raise
    except Exception:
        raise ValueError('Не удалось прочитать картинку.')


GENERATION_SIZES = {'512x512': (512, 512), '512x384': (512, 384),
                    '384x512': (384, 512), '512x288': (512, 288),
                    '288x512': (288, 512)}


def start_ideogram(data):
    global IDEOGRAM_ACTIVE
    prompt = data.get('prompt', '').strip()
    if not prompt or len(prompt) > 4000:
        raise ValueError('Напиши описание до 4000 символов.')
    image = decode_editor_image(data['image']) if data.get('image') else None
    size = data.get('size', '512x512')
    if image is None and (not isinstance(size, str) or size not in GENERATION_SIZES):
        raise ValueError('Выбери доступный размер картинки.')
    if data.get('mask') and image is None:
        raise ValueError('Сначала выбери картинку для выделения.')
    mask = None
    if data.get('mask'):
        raw = base64.b64decode(data['mask'].split(',', 1)[-1], validate=True)
        if len(raw) > 10 * 1024 * 1024:
            raise ValueError('Выделенная область слишком большая.')
        mask = Image.open(io.BytesIO(raw)).convert('RGBA').getchannel('A')
        if mask.width * mask.height > 4_000_000 or not mask.getbbox():
            raise ValueError('Выдели область на картинке.')
    if not (ROOT / 'low_vram.py').is_file():
        raise ValueError('Ideogram не найдена на диске C.')
    with IDEOGRAM_LOCK:
        if IDEOGRAM_ACTIVE:
            raise ValueError('Ideogram уже обрабатывает картинку. Подожди завершения.')
        try:
            queue = requests.get(COMFY + '/queue', timeout=5).json()
            if queue.get('queue_running') or queue.get('queue_pending'):
                raise ValueError('ComfyUI сейчас занят. Дождись завершения задания.')
            requests.post(COMFY + '/free', json={'unload_models': True, 'free_memory': True}, timeout=5).raise_for_status()
        except requests.RequestException:
            raise ValueError('Не удалось проверить ComfyUI. Запусти редактор заново.')
        job = 'ideogram-' + uuid.uuid4().hex
        IDEOGRAM_JOBS[job] = {'state': 'working', 'phase': 'preparing'}
        IDEOGRAM_ACTIVE = job
    def run():
        global IDEOGRAM_ACTIVE
        try:
            IDEOGRAM_INPUT.mkdir(parents=True, exist_ok=True)
            IDEOGRAM_OUTPUT.mkdir(parents=True, exist_ok=True)
            output = IDEOGRAM_OUTPUT / (job + '.png')
            args = [str(IDEOGRAM_ROOT / 'venv' / 'Scripts' / 'python.exe'), '-u', str(ROOT / 'ideogram_runner.py'),
                    '--weights-repo', str(IDEOGRAM_ROOT / 'weights'), '--no-magic-prompt',
                    '--prompt', prompt, '--output', str(output)]
            original = image
            crop_box = None
            if image is None:
                width, height = GENERATION_SIZES[size]
                args += ['--width', str(width), '--height', str(height)]
            else:
                # Enlarge a small selection with nearby context, as in Qwen mode.
                reference = image
                selection = None
                if mask is not None:
                    full_mask = mask.resize(image.size, Image.Resampling.NEAREST)
                    bounds = full_mask.getbbox()
                    bw, bh = bounds[2] - bounds[0], bounds[3] - bounds[1]
                    if bw * bh < image.width * image.height * .18 and max(bw, bh) <= min(image.size) / 2.4:
                        side = min(min(image.size), max(256, round(max(bw, bh) * 2.4)))
                        cx, cy = (bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2
                        left = max(0, min(image.width - side, cx - side // 2))
                        top = max(0, min(image.height - side, cy - side // 2))
                        crop_box = (left, top, left + side, top + side)
                        reference = image.crop(crop_box)
                        full_mask = full_mask.crop(crop_box)
                    selection = full_mask
                # Limit the reference size for the 12 GB GPU.
                scale = min(1.0, 768 / max(reference.size))
                width = max(256, round(reference.width * scale / 16) * 16)
                height = max(256, round(reference.height * scale / 16) * 16)
                if max(width / height, height / width) > 4:
                    if width > height: width = height * 4
                    else: height = width * 4
                ref = reference.resize((width, height), Image.Resampling.LANCZOS)
                if selection is not None:
                    bounds = selection.resize(ref.size, Image.Resampling.NEAREST).getbbox()
                    ImageDraw.Draw(ref).rectangle(bounds, outline=(255, 0, 0), width=max(4, round(ref.width / 180)))
                    args[args.index('--prompt') + 1] = ('Edit the area inside the red rectangle according to the instruction. '
                        'Remove the red rectangle and keep the rest of the picture unchanged. Instruction: ' + selection_instruction(prompt, full_body=(bounds[3] - bounds[1]) > (bounds[2] - bounds[0]) * 1.35))
                ref_path = IDEOGRAM_INPUT / (job + '.png')
                ref.save(ref_path)
                args += ['--reference-image', str(ref_path)]
            env = os.environ.copy()
            env['PYTHONPATH'] = str(IDEOGRAM_ROOT / 'source' / 'ideogram4.6-main' / 'src')
            env['PYTHONUTF8'] = '1'
            env['PYTHONUNBUFFERED'] = '1'
            # /free is asynchronous in ComfyUI; give its idle worker time to unload.
            time.sleep(2)
            process = subprocess.Popen(args, cwd=str(IDEOGRAM_ROOT), env=env, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace',
                                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            log_lines = []
            for line in process.stdout:
                line = line.strip()
                if not line: continue
                log_lines.append(line)
                if line.startswith('IDEOGRAM_STEP:'):
                    step = int(line.split(':', 1)[1].split('/')[0])
                    with IDEOGRAM_LOCK:
                        IDEOGRAM_JOBS[job].update(phase='sampling', percent=min(100, round(step * 100 / 12)))
                elif 'transformer loaded on GPU' in line:
                    with IDEOGRAM_LOCK: IDEOGRAM_JOBS[job].update(phase='sampling')
            code = process.wait()
            (IDEOGRAM_OUTPUT / (job + '.log')).write_text('\n'.join(log_lines), encoding='utf-8')
            if code != 0 or not output.is_file():
                raise RuntimeError('Не удалось запустить Ideogram. Проверь свободную память и попробуй снова.')
            if mask is not None:
                result = Image.open(output).convert('RGB')
                if crop_box:
                    left, top, right, bottom = crop_box
                    patch = result.resize((right - left, bottom - top), Image.Resampling.LANCZOS)
                    result = original.copy()
                    result.paste(patch, (left, top))
                else:
                    result = result.resize(original.size, Image.Resampling.LANCZOS)
                full_mask = mask.resize(original.size, Image.Resampling.LANCZOS).filter(
                    ImageFilter.GaussianBlur(max(2, min(original.size) / 300)))
                Image.composite(result, original, full_mask).save(output)
            with IDEOGRAM_LOCK:
                IDEOGRAM_JOBS[job] = {'state': 'done', 'url': '/ideogram-image?id=' + job,
                                      'filename': job + '.png'}
        except Exception as exc:
            with IDEOGRAM_LOCK: IDEOGRAM_JOBS[job] = {'state': 'error', 'message': str(exc)}
        finally:
            with IDEOGRAM_LOCK: IDEOGRAM_ACTIVE = None
    threading.Thread(target=run, daemon=True).start()
    return job


def composite_selection(job, image):
    metadata = MASKS / (job + '.json')
    if not metadata.exists():
        return image
    name = 'simple-edit-masked-' + job + '.png'
    target = OUTPUT / name
    with COMPOSITE_LOCK:
        if not target.exists():
            settings = json.loads(metadata.read_text(encoding='utf-8'))
            original = Image.open(INPUT / settings['source']).convert('RGBA')
            mask = Image.open(MASKS / settings['mask']).convert('L').resize(original.size, Image.Resampling.LANCZOS)
            mask = mask.filter(ImageFilter.GaussianBlur(max(2, min(original.size) / 300)))
            r = requests.get(COMFY + '/view', params=image, timeout=30)
            r.raise_for_status()
            generated = Image.open(io.BytesIO(r.content)).convert('RGBA')
            crop = settings.get('crop')
            if crop:
                left, top, right, bottom = crop
                generated = generated.resize((right - left, bottom - top), Image.Resampling.LANCZOS)
                full_generated = original.copy()
                full_generated.paste(generated, (left, top))
                generated = full_generated
            else:
                generated = generated.resize(original.size, Image.Resampling.LANCZOS)
            OUTPUT.mkdir(parents=True, exist_ok=True)
            Image.composite(generated, original, mask).save(target)
    return {'filename': name, 'subfolder': 'Qwen-Uncensored', 'type': 'output'}

def preserve_upscale_alpha(job, image):
    metadata = MASKS / ('upscale-' + job + '.json')
    if not metadata.exists():
        return image
    name = 'simple-upscale-alpha-' + job + '.png'
    target = OUTPUT / name
    with COMPOSITE_LOCK:
        if not target.exists():
            source = json.loads(metadata.read_text(encoding='utf-8'))['source']
            alpha = Image.open(INPUT / source).convert('RGBA').getchannel('A')
            response = requests.get(COMFY + '/view', params=image, timeout=30)
            response.raise_for_status()
            result = Image.open(io.BytesIO(response.content)).convert('RGBA')
            result.putalpha(alpha.resize(result.size, Image.Resampling.LANCZOS))
            OUTPUT.mkdir(parents=True, exist_ok=True)
            result.save(target)
    return {'filename': name, 'subfolder': 'Qwen-Uncensored', 'type': 'output'}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def reply(self, status, body, content_type='application/json; charset=utf-8'):
        if isinstance(body, dict): body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        try:
            if url.path == '/': return self.reply(200, (ROOT / 'index.html').read_bytes(), 'text/html; charset=utf-8')
            if url.path == '/favicon.png': return self.reply(200, (ROOT / 'favicon.png').read_bytes(), 'image/png')
            if url.path == '/status':
                job = parse_qs(url.query).get('id', [''])[0]
                identifier = job.removeprefix('ideogram-')
                try: uuid.UUID(identifier)
                except ValueError: raise ValueError('Неверный номер задания')
                if job.startswith('ideogram-'):
                    with IDEOGRAM_LOCK: result = IDEOGRAM_JOBS.get(job)
                    if result is None: return self.reply(404, {'error': 'Задание не найдено.'})
                    return self.reply(200, result)
                try:
                    response = requests.get(COMFY + '/history/' + job, timeout=10)
                    response.raise_for_status()
                    history = response.json().get(job)
                    with PROGRESS_LOCK: JOB_DISCONNECTED.pop(job, None)
                except (requests.RequestException, ValueError):
                    # ComfyUI can stop responding briefly while it loads a large model.
                    with PROGRESS_LOCK:
                        since = JOB_DISCONNECTED.setdefault(job, time.monotonic())
                    if time.monotonic() - since > 300:
                        return self.reply(200, {'state': 'error', 'message': 'ComfyUI долго не отвечает. Проверь редактор и повтори попытку.'})
                    return self.reply(200, {'state': 'working', 'phase': 'reconnecting'})
                if not history:
                    with PROGRESS_LOCK:
                        progress = PROGRESS.get(JOB_CLIENTS.get(job), {})
                    return self.reply(200, {'state': 'working', **progress})
                if history.get('status', {}).get('status_str') != 'success': return self.reply(200, {'state': 'error', 'message': 'Не удалось обработать картинку. Проверь ComfyUI и попробуй ещё раз.'})
                img = composite_selection(job, history['outputs']['16']['images'][0])
                img = preserve_upscale_alpha(job, img)
                return self.reply(200, {'state': 'done', 'url': '/image?' + urlencode(img), 'filename': img['filename']})
            if url.path == '/ideogram-image':
                job = parse_qs(url.query).get('id', [''])[0]
                if not job.startswith('ideogram-') or len(job) != 41 or not all(c in '0123456789abcdef' for c in job[9:]): raise ValueError('Файл недоступен')
                path = IDEOGRAM_OUTPUT / (job + '.png')
                if not path.is_file(): return self.reply(404, {'error': 'Картинка не найдена.'})
                return self.reply(200, path.read_bytes(), 'image/png')
            if url.path == '/image':
                query = parse_qs(url.query)
                params = {k: query.get(k, [''])[0] for k in ('filename', 'subfolder', 'type')}
                if params['type'] != 'output' or params['subfolder'] != 'Qwen-Uncensored' or not params['filename'].startswith(('simple-edit_', 'simple-edit-masked-', 'simple-upscale_', 'simple-upscale-alpha-')) or '/' in params['filename'] or '\\' in params['filename']: raise ValueError('Файл недоступен')
                r = requests.get(COMFY + '/view', params=params, timeout=30); r.raise_for_status()
                return self.reply(200, r.content, r.headers.get('Content-Type', 'image/png'))
            self.reply(404, {'error': 'Не найдено'})
        except Exception as exc:
            self.reply(500, {'error': str(exc)})

    def do_POST(self):
        if self.path not in ('/edit', '/translate', '/upscale', '/free-models'): return self.reply(404, {'error': 'Не найдено'})
        if self.headers.get('X-Qwen-Local') != '1': return self.reply(403, {'error': 'Нет доступа'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length < 30 * 1024 * 1024: raise ValueError('Слишком большой файл')
            body = json.loads(self.rfile.read(length))
            if self.path == '/free-models':
                return self.reply(200, release_editor_models())
            if self.path == '/translate':
                prompt = body.get('prompt', '').strip()
                if not prompt or len(prompt) > 4000: raise ValueError('Напиши описание до 4000 символов.')
                env = os.environ.copy()
                env.update(PYTHONUTF8='1', USE_TF='0', HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1')
                process = subprocess.run([r'C:\Python313\python.exe', str(ROOT / 'translate.py')],
                    input=prompt, text=True, encoding='utf-8', errors='replace', capture_output=True,
                    env=env, timeout=120, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                if process.returncode: raise ValueError('Не удалось перевести запрос. Проверь локальный переводчик.')
                result = json.loads(process.stdout)
                if not result.get('translation', '').strip(): raise ValueError('Переводчик вернул пустой текст.')
                return self.reply(200, result)
            if self.path == '/upscale':
                with IDEOGRAM_LOCK:
                    if IDEOGRAM_ACTIVE: raise ValueError('Ideogram сейчас занята. Дождись завершения.')
                    job = create_upscale_job(body)
                return self.reply(200, {'id': job})
            if body.get('model', 'qwen') == 'ideogram':
                job = start_ideogram(body)
            elif body.get('model', 'qwen') == 'qwen':
                with IDEOGRAM_LOCK:
                    if IDEOGRAM_ACTIVE: raise ValueError('Ideogram сейчас занята. Дождись завершения.')
                    job = create_job(body)
            else: raise ValueError('Неизвестная модель.')
            self.reply(200, {'id': job})
        except Exception as exc:
            self.reply(400, {'error': str(exc)})

if __name__ == '__main__':
    ThreadingHTTPServer(('127.0.0.1', int(os.environ.get('EDITOR_PORT', '8195'))), Handler).serve_forever()
