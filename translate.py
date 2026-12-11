"""Translate editor prompts locally, preserving quoted text and ambiguous animal names."""
import json, re, subprocess, sys
from pathlib import Path

text = sys.stdin.read().strip()
names = ('ZERO','ONE','TWO','THREE','FOUR','FIVE','SIX','SEVEN','EIGHT','NINE',
         'TEN','ELEVEN','TWELVE','THIRTEEN','FOURTEEN','FIFTEEN','SIXTEEN','SEVENTEEN','EIGHTEEN','NINETEEN')
quoted, animals = [], []

def protect_quote(match):
    if len(quoted) >= len(names):
        raise ValueError('Слишком много цитат в запросе.')
    marker = 'KEEPQUOTETOKEN' + names[len(quoted)]
    quoted.append((marker, match.group(0)))
    return marker

text = re.sub(r'«[^«»]*»|“[^“”]*”|"[^"\n]*"', protect_quote, text)
# The small local LLM regularly confuses moose, deer and unrelated animals.
# Protect only whole-word inflections; words like лосось or лосьон remain untouched.
animal_pattern = re.compile(
    r'(?<!\w)(?:лос[её]н(?:ок|ка|ку|ком|ке|ки|ков|кам|ками|ках)|'
    r'лосят(?:а|ам|ами|ах)?|лосих(?:а|и|е|у|ой|ою|ам|ами|ах)|'
    r'лосин(?:ый|ого|ому|ым|ом|ая|ой|ую|ою|ое|ые|ых|ыми)|'
    r'лось|лося|лосю|лосем|лосём|лосе|лоси|лосей|лосям|лосями|лосях|'
    r'олень|оленя|оленю|оленем|олене|олени|оленей|оленям|оленями|оленях|'
    r'кузнечик(?:а|у|ом|е|и|ов|ам|ами|ах)?)(?!\w)', re.IGNORECASE)

def protect_animal(match):
    if len(animals) >= len(names):
        raise ValueError('Слишком много названий животных в запросе.')
    word = match.group(0).lower()
    if word.startswith('кузнечик'):
        before = match.string[:match.start()]
        plural = word.endswith(('и', 'ов', 'ам', 'ами', 'ах')) or bool(
            re.search(r'(?:\b(?:два|две|три|четыре|[2-4])\s+)$', before, re.IGNORECASE))
        replacement = 'grasshoppers' if plural else 'grasshopper'
    elif word.startswith('лосих'):
        replacement = 'female moose'
    elif word.startswith('лосят'):
        replacement = 'moose calves'
    elif word.startswith(('лосен', 'лосён')):
        before = match.string[:match.start()]
        plural = word.endswith(('ки', 'ков', 'кам', 'ками', 'ках')) or bool(
            re.search(r'(?:\b(?:два|две|три|четыре|[2-4])\s+)$', before, re.IGNORECASE))
        replacement = 'moose calves' if plural else 'moose calf'
    elif word.startswith('олен'):
        replacement = 'deer'
    else:
        replacement = 'moose'
    marker = 'KEEPANIMALTOKEN' + names[len(animals)]
    animals.append((marker, replacement))
    return marker

text = animal_pattern.sub(protect_animal, text)
# A one-word request needs no language model; translating a bare placeholder can drop it.
if len(animals) == 1 and not quoted:
    match = re.fullmatch(r'\s*' + re.escape(animals[0][0]) + r'([.!?]?)\s*', text)
    if match:
        print(json.dumps({'translation': animals[0][1] + match.group(1)}, ensure_ascii=False))
        sys.exit(0)
system = ('Translate the user text from Russian to English faithfully. '
          'Preserve colors, numbers, negations, and placeholders exactly. Output only the translation.')
cmd = [r'C:\AI\Inkling-2-Mini\runtime\llama-completion.exe', '-m',
       str(Path.home() / '.lmstudio/models/mradermacher/oh-dcft-v3.1-claude-3-5-sonnet-20241022-GGUF/oh-dcft-v3.1-claude-3-5-sonnet-20241022.Q4_K_S.gguf'),
       '-ngl', '0', '-t', '6', '--ctx-size', '4096', '--conversation', '--single-turn',
       '--no-display-prompt', '--no-warmup', '--no-perf', '-n', '1536', '--temp', '0',
       '--system-prompt', system, '--prompt', text]
result = subprocess.run(cmd, capture_output=True, encoding='utf-8', errors='replace', timeout=110,
                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
if result.returncode:
    raise RuntimeError('Локальный переводчик не запустился.')
translation = re.sub(r'\s*\[end of text\]\s*$', '', result.stdout.strip()).strip()
for marker, original in quoted + animals:
    if translation.count(marker) != 1:
        raise RuntimeError('Не удалось точно сохранить слова или текст в кавычках при переводе.')
    translation = translation.replace(marker, original)
if not translation:
    raise RuntimeError('Переводчик вернул пустой текст.')
print(json.dumps({'translation': translation}, ensure_ascii=False))
