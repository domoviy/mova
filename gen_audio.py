#!/usr/bin/env python3
"""
MOVA · TTS Audio Generator (Edge TTS)
- Категорія (cat_lower) строго визначається за префіксом ID.
- Порожні поля повністю ігноруються.
- Маніфест зберігає хеш (текст + голос + швидкість) для кожного файлу:
  дозволяє коректно визначати, чи потрібна перегенерація (змінився текст
  картки або голос у VOICE_MAPPING), а не лише факт існування ключа.
- Миттєвий запис у маніфест за допомогою асинхронного Lock.
- Відображення реального прогресу виконання завдань: [поточний / всього].
"""

import os
import sys
import json
import hashlib
import pathlib
import re
import difflib
import asyncio
import signal
import subprocess

try:
    import edge_tts
except ImportError:
    edge_tts = None

try:
    from mutagen.mp3 import MP3
except ImportError:
    MP3 = None
    # Потрібно: pip install mutagen --break-system-packages
    # Використовується ЛИШЕ для _looks_timing_desynced() нижче — читає
    # реальну тривалість готового mp3-файлу з його заголовків (без
    # ffmpeg, чисто Python). Якщо пакета нема — ця перевірка тихо
    # пропускається (див. коментар у synthesize_speech), решта
    # генерації працює як і раніше.

try:
    import miniaudio
except ImportError:
    miniaudio = None
    # Потрібно для обрізання тиші (типово увімкнене, див. TRIM_COURSES і trim_mp3_silence):
    # декодує mp3 у PCM, щоб знайти, де реально починається й закінчується голос.

if edge_tts:
    # ── Патч вимови Multilingual-голосів (Julia тощо) — ВИМКНЕНО ───
    # Раніше тут підмінявся edge_tts.communicate.mkssml(), щоб обгортати
    # текст у <lang xml:lang="..."> ВСЕРЕДИНІ <voice> — офіційно
    # задокументований (для повного платного Azure Speech API) спосіб
    # вибору мови вимови для Multilingual-голосів (де хардкоджений у
    # бібліотеці xml:lang='en-US' призводив до вимови перших слів з
    # англійською інтонацією).
    #
    # Підтверджено прямим тестом (3 варіанти SSML проти РЕАЛЬНОГО
    # сервера, 2026-10): безкоштовний/неофіційний ендпоінт edge-tts (той
    # самий, що й Read Aloud у браузері Edge — НЕ повний Azure Speech
    # API) мовчки повертає "No audio was received" на БУДЬ-ЯКИЙ запит з
    # <lang> всередині <voice> — незалежно від голосу, а не лише для
    # Multilingual. Патч застосовувався безумовно до кожного запиту, тож
    # ламав 100% генерації, а не лише мультимовні картки Julia.
    #
    # Спрощений варіант (лише підміна xml:lang на кореневому <speak>,
    # БЕЗ внутрішнього <lang>) сервер приймає нормально, але, за тим же
    # тестом і офіційною документацією Azure, цей атрибут — лише
    # обов'язковий за схемою SSML атрибут документа, а не механізм
    # вибору мови вимови: він не вирішує саму проблему акценту на
    # перших словах. Тобто "безпечний, але без ефекту" — додавати його
    # заради самого факту підміни немає сенсу.
    #
    # Рішення: патч повністю прибрано, mkssml лишається оригінальним
    # для ВСІХ голосів. Легкий акцент на перших словах Julia
    # (Multilingual-голос) — відомий нюанс самого edge-tts, не
    # пов'язаний з цим скриптом; пожертвувати цим значно дешевше, ніж
    # втратити генерацію решти ~5200 карток. Якщо колись знадобиться
    # повернутись до цього — офіційний спосіб (Azure docs,
    # speech-synthesis-markup-voice#adjust-speaking-languages) працює
    # лише на повному платному Azure Speech API з API-ключем, не на
    # безкоштовному ендпоінті edge-tts.
    pass

# ── Конфігурація ──────────────────────────────────────────────
WORKERS = int(os.environ.get('TTS_WORKERS', '1'))
DELAY_SEC = float(os.environ.get('TTS_DELAY', '1.2'))
COMMIT_LIMIT = int(os.environ.get('TTS_COMMIT_LIMIT', '20'))
# Скільки разів повторити спробу синтезу одного файлу перед тим, як
# здатись (транзитні збої Edge TTS API/мережі — тимчасовий rate-limit,
# обрив зʼєднання тощо). RETRY_BASE_DELAY — базова пауза перед повтором,
# зростає експоненційно (спроба 2 → ×2, спроба 3 → ×4 і т.д.).
# Було 3 → піднято до 5 (перевірки цілісності стали строгими, транзитним
# мережевим збоям треба більше спроб) → повернуто до 3: на практиці
# більшість реальних збоїв — НЕ транзитні мережеві глюки, а стійка,
# детермінована розбіжність у конкретному тексті (той самий результат
# на кожній спробі підряд, часто ще й повторюється на наступному запуску
# скрипта) — зайві спроби для такого випадку лише витрачають час, не
# змінюючи результат. 3 спроби з експоненційною паузою й далі достатньо
# покривають короткий транзитний збій з'єднання.
RETRY_ATTEMPTS = int(os.environ.get('TTS_RETRY_ATTEMPTS', '3'))
RETRY_BASE_DELAY = float(os.environ.get('TTS_RETRY_BASE_DELAY', '2.0'))
# Таймаут (секунди) на ОДНУ спробу синтезу (весь виклик synthesize_speech,
# включно з websocket-обміном Edge TTS). Без цього await communicate.save()
# міг зависнути НАЗАВЖДИ, якщо Microsoft у стані rate-limit не рве
# з'єднання явно, а просто перестає щось надсилати — тоді ні виняток не
# виникає, ні retry-цикл не спрацьовує, і скрипт стоїть до примусового
# завершення джоби (саме так один прогін провисів 6 годин до ліміту
# GitHub Actions). asyncio.wait_for() нижче перетворює таке зависання на
# звичайний TimeoutError, який далі йде в той самий retry/fail-fast шлях,
# що й будь-яка інша помилка синтезу.
# 10с — а не з запасом (напр. 30с): успішний синтез одного поля триває
# реально одиниці секунд (короткий текст, один websocket-обмін), тож 10с
# — це вже кількаразовий запас на повільну мережу, а не терпиме очікування
# для потенційно "просто повільного" запиту. Цей таймаут — лише запобіжник
# проти зависання, не спосіб дочекатись легітимно повільної відповіді:
# разом з RETRY_ATTEMPTS=3 і CONSECUTIVE_FAILURE_LIMIT нижче гірший випадок
# (суцільні зависання) — це 10с × 3 спроби × кілька завдань до спрацювання
# fail-fast, а не години.
SYNTH_TIMEOUT = float(os.environ.get('TTS_SYNTH_TIMEOUT', '10.0'))
# Додаток до таймауту на кожен символ тексту. Edge TTS віддає аудіо
# потоком приблизно в темпі мовлення, тож довгі поля (task діалогів B2 —
# 400+ символів, ~35с аудіо) фізично не встигали за фіксовані 10с і
# падали з "Синтез не завершився за 10с", хоча з'єднання не зависало.
# 0.05с/символ: картка VOCAB (~40 символів) ≈ 12с, task (~450) ≈ 32с.
SYNTH_TIMEOUT_PER_CHAR = float(os.environ.get('TTS_SYNTH_TIMEOUT_PER_CHAR', '0.05'))


def synth_timeout_for(text):
    return SYNTH_TIMEOUT + len(text or '') * SYNTH_TIMEOUT_PER_CHAR
# Скільки ПОСПІЛЬ повністю провалених завдань (усі RETRY_ATTEMPTS спроб
# невдалі) означають "зупинити прогін" замість "продовжувати й далі".
# Причина: "No audio was received" від Edge TTS у переважній більшості
# випадків — це НЕ проблема конкретного тексту, а rate-limit/блокування
# на рівні IP з боку Microsoft (особливо ймовірно на спільних IP
# GitHub-раннерів). Коли це стається, ВСІ наступні завдання в прогоні
# провалюються тим самим способом — проходити через тисячі з них по
# RETRY_ATTEMPTS спроб з backoff — це витрачені години й даремно
# вичерпаний ліміт джоби. Лічильник обнуляється при першому ж успіху.
# Уже згенероване й записане в manifest.json до цього моменту НЕ
# втрачається — воно закомічене окремими пачками по COMMIT_LIMIT ще під
# час роботи, а фінальний коміт/пуш нижче в main() спрацює і для
# часткового прогону, що зупинився за fail-fast.
CONSECUTIVE_FAILURE_LIMIT = int(os.environ.get('TTS_FAIL_FAST_LIMIT', '10'))
# Ліміт часу (с) на один git-виклик. git_commit_and_push() синхронний і виконується прямо в
# event loop — без ліміту завислий push (мережа/блокування) заморожував би весь скрипт,
# зокрема й обробку сигналу скасування.
GIT_TIMEOUT = float(os.environ.get('TTS_GIT_TIMEOUT', '180'))
# Куди зберігати згенероване аудіо (кожну пачку з COMMIT_LIMIT файлів і фінальний залишок):
#   'r2'   — заливка в Cloudflare R2 через rclone, БЕЗ git (значення за замовчуванням з
#            13.11.2026: аудіо з репозиторію прибрано). Перед генерацією скрипт сам стягує
#            з R2 лише маніфести (r2_pull_manifests);
#   'git'  — коміт + push у репозиторій (старий спосіб, до переносу аудіо в R2);
#   'both' — і коміт, і R2: перехідний період, поки сайт ще віддає аудіо з GitHub Pages.
# Для 'r2'/'both' потрібен rclone з віддаленим сховищем 'r2' (у GitHub Actions — змінні
# RCLONE_CONFIG_R2_*, див. tools/github/sync-audio-r2.yml).
STORAGE = os.environ.get('TTS_STORAGE', 'r2').strip().lower()
if STORAGE not in ('git', 'r2', 'both'):
    raise SystemExit(f"❌ TTS_STORAGE='{STORAGE}': допустимо лише git, r2 або both.")
# Куди в R2 кладеться вміст локальної теки audio/ (той самий шлях, що бачить застосунок:
# https://audio.mova.now/audio/<курс>/...).
R2_DEST = os.environ.get('TTS_R2_DEST', 'r2:mova-audio/audio')
R2_TIMEOUT = float(os.environ.get('TTS_R2_TIMEOUT', '300'))
# Поля, для яких генерується .words.json (таймінг слів для karaoke-
# підсвітки) — рішення на рівні ГЕНЕРАТОРА, не бази: додавати однаковий
# "wordTiming": true в кожен з тисяч записів бази безглуздо (роздуває
# файл, і будь-яка зміна області дії вимагала б масової правки даних).
# Ключ — internal_cat (ті самі значення, які й так вже обчислює main()
# нижче: "vocab", "sprachbau", "redemittel"). Значення — множина полів
# ЦІЄЇ категорії, для яких потрібен таймінг, або None = усі поля
# категорії (використовується для redemittel, чий список полів
# динамічний: q/a/q1/a1/.../q30/a30 — див. redemittel_fields()).
# vocab: term/short/def — усі 3 поля, які користувач чує й читає услід.
# sprachbau: лише "sentence" (повне речення з підставленим значенням
# замість {{BLANK}} — той самий текст, який реально озвучується, див.
# підстановку нижче) — "answer"/"explanation" підсвічувати нема сенсу,
# це короткі підказки, а не текст для читання услід за озвученням.
# Застосовується лише до мов вивчення курсу — PRIMARY_LANG і, якщо є,
# PRIMARY_LANG_1 (SAP: en + de); переклади не підсвічуються. Додати нову
# категорію/поле в область дії підсвітки — один рядок тут.
CATEGORIES_WITH_TIMING = {
    "vocab":       {"term", "short", "def", "def2", "def3", "def4", "def5", "def6", "def7", "def8", "forms"},
    "sprachbau":   {"sentence"},
    "redemittel":  None,
    # Forumsbeitrag (forum_XXX) — той самий принцип, що redemittel:
    # усі поля (task + кожна частина допису), лише PRIMARY_LANG.
    "forum":       None,
    # E-Mail (email_XXX) — той самий принцип, що forum щойно вище:
    # усі поля (mail_boss, mail_client, кожна частина відповіді), лише
    # PRIMARY_LANG. Користувач так само чує й читає услід за
    # озвученням — потрібна karaoke-підсвітка скрізь, а не вибірково.
    "email":       None,
    # Mündliche Prüfung Teil 1 (story_XXX) — той самий принцип, що forum:
    # усі поля (task + кожен блок розповіді), лише PRIMARY_LANG.
    "story":       None,
    # Brief/E-Mail B1 (brief_XXX, var SCHREIBEN) — структурно ідентична
    # forum_XXX (task + parts, один автор card['name']), тому той самий
    # принцип: усі поля, лише PRIMARY_LANG.
    "brief":       None,
    # QUIZ (будь-який курс, де є var QUIZ):
    # запитання й правильна відповідь — клієнт (_quizSpeak в index.html)
    # уже вміє підсвічувати обидва поля, але вмикає karaoke лише коли в
    # маніфесті є позначка таймінгу "+t". Без цього рядка .words.json для
    # квізу не генерувався взагалі — звідси «немає караоке» в LiD.
    # Лише PRIMARY_LANG, як і скрізь.
    "quiz":        {"question", "answer"},
}

def field_wants_timing(internal_cat, field, lang, learn_langs):
    """learn_langs — мови, які в курсі ВИВЧАЮТЬ (PRIMARY_LANG і, якщо є, PRIMARY_LANG_1, див.
    course_learn_langs): караоке потрібне обом. Можна передати й одну мову рядком."""
    if isinstance(learn_langs, str):
        learn_langs = (learn_langs,)
    if lang not in learn_langs:
        return False
    if internal_cat not in CATEGORIES_WITH_TIMING:
        return False
    allowed = CATEGORIES_WITH_TIMING[internal_cat]
    return allowed is None or field in allowed

# Список курсів. Для кожного курсу база лежить у теці "data/<COURSE>/"
# (розбита база, див. load_course_data), а аудіо генерується в
# audio/<COURSE>/... — назва папки аудіо і префікс ключів у
# audio/manifest.json ЗАВЖДИ збігаються з назвою теки бази в data/.
COURSES = [
    'Deutsch-B2-Beruf',
    'Financial-Accounting-Foundations',
    'Deutsch-A1',
    'Deutsch-A2',
    'Deutsch-B1',
    'Deutsch-C1',
    'Leben-in-Deutschland',
    'Deutsch-C1-Beruf',
    'Deutsch-C1-Business',  # курс у розробці (debugOnly): поки лише терміни (spk.term), лише de 100 %
    'Deutsch-C1-Medizin',   # курс у розробці (debugOnly): озвучується лише de 100 % (AUDIO_CONFIG курсу)
    # Курси SAP: дві мови вивчення — основна en (PRIMARY_LANG) і додаткова de (PRIMARY_LANG_1)
    'SAP-Basis',
    'SAP-FI',
    'SAP-CO',
    'SAP-MM',
    'SAP-SD',
    'SAP-PP',
    'SAP-HCM',
    'SAP-Change-Management',
    'SAP-EWM',
    'SAP-SuccessFactors',
]

# ── Перевірка персонажів ПЕРЕД озвученням (усі курси) ─────────────
# Картку слова озвучуємо лише тоді, коли для поля призначено персонажа (spk) і він є в
# characters.js. Інакше файл записався б голосом за замовчуванням, а потім його довелося б
# перегенеровувати (так сталося з Deutsch-C1-Business 30.12.2026). Щойно spk заповнено й data/
# залито — аудіо з'явиться саме. Уже готові файли таких карток не видаляються.
# Новий курс перевіряється сам; виняток — лише курси нижче, де картки БЕЗ spk свідомо
# звучать голосом за замовчуванням, і застосунок показує саме цих дикторів (vocabFieldSpeaker).
SPK_OPTIONAL_COURSES = {'Leben-in-Deutschland'}
SPK_REQUIRED_COURSES = {c for c in COURSES if c not in SPK_OPTIONAL_COURSES}

# var QUIZ (запитання + правильна відповідь) озвучується в КОЖНОМУ курсі,
# де він є: окремого списку курсів більше немає. Курс без QUIZ (або з
# порожнім QUIZ) просто не дає записів квізу — генерувати нічого.

# ── Службові фрази (спільні для всіх курсів) ──────────────────────
# Голосові попередження таймера в симуляціях іспиту й тесті Leben in Deutschland
# («Sie haben noch 5 Minuten.»): застосунок грає їх після звукового сигналу, тож на
# заблокованому телефоні людина чує не лише «пік», а що саме сталося. Лише мова курсу,
# один голос. Файли: audio/_system/<мова>/<ключ>.mp3, маніфест audio/_system/manifest.json
# {"<мова>/<ключ>": "<хеш>"} — застосунок бере хеш як ?v= (новий голос/текст → новий файл
# в обхід кешу). Тека _system не входить у COURSES, тож r2_cleanup_orphans її не чіпає.
# Нова мова курсу — додати її фрази сюди. Голос — TTS_SYSTEM_VOICE_<МОВА> або типовий нижче
# (після вибору дикторки — її голос з characters.js).
SYSTEM_PHRASES = {
    "de": {
        "timer_15min": "Sie haben noch 15 Minuten.",
        "timer_5min":  "Sie haben noch 5 Minuten.",
        "timer_1min":  "Sie haben noch eine Minute.",
        "timer_10sec": "Noch 10 Sekunden.",
        "timer_start": "Bitte beginnen Sie jetzt.",
        "timer_end":   "Die Zeit ist um.",
    },
}
SYSTEM_VOICES = {"de": "de-DE-KatjaNeural"}
SYSTEM_DIR = '_system'

AUDIO_ROOT = pathlib.Path('audio')

def manifest_path(course):
    """Кожен курс має ВЛАСНИЙ audio/<course>/manifest.json замість
    одного спільного audio/manifest.json. Клієнт (index.html) знає
    activeCourse ще до завантаження маніфесту — і йому фізично не
    потрібні хеші всіх інших курсів, лише свій. Один спільний файл
    ріс з кожним курсом і при кожному старті довантажував усе відразу,
    хоча в межах сесії користувач бачить максимум один курс."""
    return AUDIO_ROOT / course / 'manifest.json'

# ── МАНІФЕСТ ПО ШАРДАХ (мова × швидкість) ─────────────────────────────────
# Один монолітний audio/<course>/manifest.json (усі мови й швидкості разом) ріс
# з кожною мовою/швидкістю, а клієнт тягнув його ЦІЛКОМ, хоча користувачу потрібні
# лише хеші вивчуваної мови на ОДНІЙ швидкості (переклад — лише якщо він увімкне
# його озвучення). Тепер:
#   audio/<course>/<lang>/<rate>/manifest.json  — шард: { "<cat>/<id>_<field>": "<hash>[+t]" }
#   audio/<course>/index.json                   — {"v":2,"shards":{"<lang>/<rate>": N, ...}}
# Ключ у шарді КОРОТКИЙ: префікс "<course>/<lang>/<rate>/" і суфікс "_<lang>_<rate>"
# однакові в усьому шарді, тож їх не повторюємо (повний mkey відновлюється з шляху шарда).
# У пам'яті скрипт, як і раніше, оперує ПОВНИМИ mkey — решта коду не змінилась.
SHARD_FILE = 'manifest.json'
INDEX_FILE = 'index.json'

def shard_path(course, lang, rate):
    return AUDIO_ROOT / course / lang / str(rate) / SHARD_FILE

def index_path(course):
    return AUDIO_ROOT / course / INDEX_FILE

def split_mkey(mkey):
    """'<course>/<lang>/<rate>/<cat>/<name>_<lang>_<rate>' → (course, lang, rate, '<cat>/<name>').
    Той самий розбір реалізований у index.html (audioMkeyParts) — формат мусить збігатись."""
    parts = mkey.split('/')
    if len(parts) < 5:
        raise ValueError(f"Некоректний mkey (мало сегментів): {mkey}")
    course, lang, rate, cat = parts[0], parts[1], parts[2], parts[3]
    fname = '/'.join(parts[4:])
    suffix = f"_{lang}_{rate}"
    if not fname.endswith(suffix):
        raise ValueError(f"mkey не закінчується на '{suffix}': {mkey}")
    return course, lang, rate, f"{cat}/{fname[:-len(suffix)]}"

def join_mkey(course, lang, rate, short_key):
    cat, name = short_key.split('/', 1)
    return f"{course}/{lang}/{rate}/{cat}/{name}_{lang}_{rate}"

def _atomic_write_json(path, obj):
    """Запис через тимчасовий файл + os.replace: якщо процес вб'ють посеред запису
    (скасування запуску, SIGKILL), на диску лишиться ЦІЛИЙ попередній файл, а не
    обірваний JSON, який ламав би і клієнт, і наступний запуск скрипта."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    os.replace(tmp, path)

class ManifestStore:
    """Манифест одного курсу: у пам'яті — повні mkey → значення (як було), на диску —
    шарди по мові та швидкості. get() сумісний із dict.get, тож місця перевірки
    existing_value у main() не змінились. set() одразу (атомарно) перезаписує лише
    ОДИН шард — раніше кожен згенерований файл переписував увесь манифест курсу."""
    def __init__(self, course):
        self.course = course
        self.data = {}            # повний mkey → значення
        self.shards = {}          # (lang, rate) → {short_key: значення}
        self._index_counts = {}   # що зараз записано в index.json: "lang/rate" → N
        self.bad_shards = set()   # (lang, rate), чий manifest.json не прочитався (див. r2_cleanup_orphans)
        base = AUDIO_ROOT / course
        if base.exists():
            for path in sorted(base.glob(f'*/*/{SHARD_FILE}')):
                lang, rate = path.parent.parent.name, path.parent.name
                try:
                    with open(path, 'r', encoding='utf-8') as f:
                        shard = json.load(f)
                except Exception as e:
                    print(f"⚠ Шард {path} не прочитано ({e}) — його записи вважаються відсутніми.", flush=True)
                    self.bad_shards.add((lang, rate))
                    continue
                self.shards[(lang, rate)] = dict(shard)
                for short_key, value in shard.items():
                    self.data[join_mkey(course, lang, rate, short_key)] = value
        # Самовідновлення index.json: якщо шард видалили з R2 вручну (напр. зайву теку
        # de/080), стягнутий index.json ще перелічує його, і клієнт шукав би шард, якого
        # нема. Перебудований з наявних шардів індекс, що відрізняється від стягнутого,
        # позначаємо для заливки — навіть якщо генерувати для курсу нічого.
        old_shards = None
        try:
            with open(index_path(course), 'r', encoding='utf-8') as f:
                old_shards = json.load(f).get('shards')
        except Exception:
            pass
        self._sync_index()
        # Так само, якщо index.json у R2 зник зовсім, а шарди є (Deutsch-C1-Beruf, 01.01.2027).
        if self._index_counts and old_shards != self._index_counts and STORAGE != 'git':
            print(f"— [{course}] index.json перебудовано з наявних шардів: {old_shards or 'не було'} → {self._index_counts}", flush=True)
            _R2_PENDING_MANIFESTS.add(_audio_rel(index_path(course)))

    def get(self, mkey, default=None):
        return self.data.get(mkey, default)

    def set(self, mkey, value):
        _, lang, rate, short_key = split_mkey(mkey)
        shard = self.shards.setdefault((lang, rate), {})
        shard[short_key] = value
        self.data[mkey] = value
        _atomic_write_json(shard_path(self.course, lang, rate), shard)
        self._sync_index()

    def remove(self, mkey):
        """Прибирає запис із шарда (поле зникло з картки — див. prune_removed_vocab_fields)."""
        _, lang, rate, short_key = split_mkey(mkey)
        shard = self.shards.get((lang, rate))
        if shard is None or short_key not in shard:
            return False
        del shard[short_key]
        self.data.pop(mkey, None)
        _atomic_write_json(shard_path(self.course, lang, rate), shard)
        self._sync_index()
        return True

    def _sync_index(self):
        """index.json — перелік шардів, які ІСНУЮТЬ. Клієнт за ним розрізняє «шарда нема
        (аудіо такою мовою/швидкістю не існує)» і «шард ще не завантажено». Перезаписуємо
        лише коли змінився склад або кількість ключів."""
        counts = {f"{l}/{r}": len(sh) for (l, r), sh in sorted(self.shards.items()) if sh}
        if (counts or self._index_counts) and counts != self._index_counts:
            _atomic_write_json(index_path(self.course), {"v": 2, "shards": counts})
            self._index_counts = counts

STORES = {}   # course → ManifestStore (заповнюється в main())

# ── Мапінг голосів ────────────────────────────────────────────
# '&' → явне слово мовою тексту (див. clean_text) — Edge TTS ненадійно
# озвучує сам символ, підтверджено ламало синтез (vocab, форум-листи).
AMPERSAND_WORDS = {"de": "und", "en": "and", "uk": "та", "ru": "и"}
# '=' — той самий принцип, що '&', але навпаки за напрямом помилки:
# символ MAE озвучуватись (рівняння на кшталт "Assets = Liabilities +
# Stockholders' Equity" реально мають прозвучати як "Assets EQUALS
# Liabilities..."), просто наш токенізатор його не рахував, тоді як
# Edge TTS таки вимовляє — звідси "отримано БІЛЬШЕ, ніж очікує текст".
# На відміну від '+' (див. clean_text — те чисто нотаційний роздільник,
# тому просто прибирається), тут підставляємо слово, а не видаляємо.
EQUALS_WORDS = {"de": "ist gleich", "en": "equals", "uk": "дорівнює", "ru": "равно"}

VOICE_MAPPING = {
    "vocab": {
        "term":  {"de": "de-DE-KatjaNeural",  "uk": "uk-UA-PolinaNeural", "en": "en-US-AriaNeural",        "ru": "ru-RU-SvetlanaNeural"},
        "short": {"de": "de-DE-ConradNeural", "uk": "uk-UA-OstapNeural",  "en": "en-GB-RyanNeural",        "ru": "ru-RU-DmitryNeural"},
        "def":   {"de": "de-DE-KillianNeural", "uk": "uk-UA-OstapNeural",  "en": "en-US-ChristopherNeural", "ru": "ru-RU-DmitryNeural"},
        # Додаткові приклади до слова (необов'язкові) — той самий голос, що й def.
        "def2":  {"de": "de-DE-KillianNeural", "uk": "uk-UA-OstapNeural",  "en": "en-US-ChristopherNeural", "ru": "ru-RU-DmitryNeural"},
        "def3":  {"de": "de-DE-KillianNeural", "uk": "uk-UA-OstapNeural",  "en": "en-US-ChristopherNeural", "ru": "ru-RU-DmitryNeural"},
        # def4–def8 — до 8 прикладів (напр. «Ich heiße …» усіма персонажами в A1); голос як def.
        "def4":  {"de": "de-DE-KillianNeural", "uk": "uk-UA-OstapNeural",  "en": "en-US-ChristopherNeural", "ru": "ru-RU-DmitryNeural"},
        "def5":  {"de": "de-DE-KillianNeural", "uk": "uk-UA-OstapNeural",  "en": "en-US-ChristopherNeural", "ru": "ru-RU-DmitryNeural"},
        "def6":  {"de": "de-DE-KillianNeural", "uk": "uk-UA-OstapNeural",  "en": "en-US-ChristopherNeural", "ru": "ru-RU-DmitryNeural"},
        "def7":  {"de": "de-DE-KillianNeural", "uk": "uk-UA-OstapNeural",  "en": "en-US-ChristopherNeural", "ru": "ru-RU-DmitryNeural"},
        "def8":  {"de": "de-DE-KillianNeural", "uk": "uk-UA-OstapNeural",  "en": "en-US-ChristopherNeural", "ru": "ru-RU-DmitryNeural"}
    },
    "sprachbau": {
        "sentence":    {"de": "de-DE-ConradNeural", "uk": "uk-UA-OstapNeural",  "en": "en-US-GuyNeural",   "ru": "ru-RU-DmitryNeural"},
        "answer":      {"de": "de-DE-AmalaNeural",  "uk": "uk-UA-PolinaNeural", "en": "en-GB-SoniaNeural", "ru": "ru-RU-SvetlanaNeural"},
        "explanation": {"de": "de-DE-AmalaNeural",  "uk": "uk-UA-PolinaNeural", "en": "en-GB-SoniaNeural", "ru": "ru-RU-SvetlanaNeural"},
        # Дистрактори — варіанти відповіді того ж завдання, що й answer,
        # тож той самий голос на кожній мові (справедливе порівняння
        # "звучання" варіантів). Озвучуються лише мовою PRIMARY_LANG, але
        # таблиця має всі 4 голоси — якщо PRIMARY_LANG колись зміниться,
        # код не впаде через відсутній ключ.
        "distractors": {"de": "de-DE-AmalaNeural",  "uk": "uk-UA-PolinaNeural", "en": "en-GB-SoniaNeural", "ru": "ru-RU-SvetlanaNeural"}
    },
    "redemittel": {
        "q": {"de": "de-DE-KatjaNeural",  "uk": "uk-UA-PolinaNeural", "en": "en-US-JennyNeural",       "ru": "ru-RU-SvetlanaNeural"},
        "a": {"de": "de-DE-KillianNeural", "uk": "uk-UA-OstapNeural",  "en": "en-US-ChristopherNeural", "ru": "ru-RU-DmitryNeural"},
        # 'task' (dlg_task в index.html) — контекст ПЕРЕД діалогом,
        # НЕ репліка жодного з двох співрозмовників (q/a) — окремий,
        # третій голос, щоб на слух було очевидно "це не репліка", а
        # вступ/умова завдання.
        "task": {"de": "de-DE-FlorianMultilingualNeural", "uk": "uk-UA-OstapNeural", "en": "en-GB-RyanNeural", "ru": "ru-RU-DmitryNeural"}
    },
    # Forumsbeitrag (forum_XXX) — один автор на весь допис (не 2 ролі,
    # як у redemittel q/a). Голос шукаємо СПЕРШУ за card.name (id
    # персонажа з characters.js, той самий принцип, що name_q/name_a
    # у redemittel, — див. resolve_character_voice нижче); цей запис
    # тут — лише запасний варіант, якщо персонажа не вдалось знайти
    # (картка ще без name, чи для потрібної мови його не описано).
    "forum": {
        "post": {"de": "de-DE-KatjaNeural", "uk": "uk-UA-PolinaNeural", "en": "en-US-JennyNeural", "ru": "ru-RU-SvetlanaNeural"}
    },
    # Mündliche Prüfung Teil 1 (story_XXX) — усна розповідь ОДНІЄЇ
    # людини (не 2 ролі) — той самий принцип, що forum щойно вище:
    # голос шукаємо СПЕРШУ за card.name (id персонажа з characters.js),
    # цей запис — лише запасний варіант.
    "story": {
        "post": {"de": "de-DE-FlorianMultilingualNeural", "uk": "uk-UA-OstapNeural", "en": "en-US-ChristopherNeural", "ru": "ru-RU-DmitryNeural"}
    },
    # Brief/E-Mail B1 (brief_XXX, var SCHREIBEN) — структурно ідентична
    # forum_XXX (один автор card['name'] на весь лист, а не 2 ролі),
    # тому той самий принцип: голос шукаємо СПЕРШУ за card.name, цей
    # запис — лише запасний варіант, якщо персонажа не вдалось знайти.
    "brief": {
        "post": {"de": "de-DE-KatjaNeural", "uk": "uk-UA-PolinaNeural", "en": "en-US-JennyNeural", "ru": "ru-RU-SvetlanaNeural"}
    },
    # E-Mail (email_XXX) — на відміну від forum (один автор на весь
    # допис), тут природно ТРИ різні "голоси": керівник (mail_boss),
    # клієнт-скаржник (mail_client) і автор відповіді (parts, той самий
    # принцип, що forum — card['name'], персонаж із characters.js).
    # mail_boss/mail_client тепер МАЮТЬ власне поле "name" (id персонажа
    # з characters.js, та сама конвенція, що card['name']) — голос для
    # них резолвиться через resolve_character_voice() (див. нижче по
    # коду), щоб відповідати фактичній статі/особі автора листа.
    # Мапінг нижче — лише ЗАПАСНИЙ варіант: для старих карток без
    # "name" або коли вказаного персонажа ще нема в characters.js для
    # потрібної мови. У цьому запасному випадку головне — щоб два
    # листи звучали ПОМІТНО різними голосами між собою і від голосу
    # автора відповіді нижче (а не відповідність статі — звідси й
    # фіксовані "чужі" голоси per-поле).
    "email": {
        "mail_boss":   {"de": "de-DE-ConradNeural", "uk": "uk-UA-OstapNeural",  "en": "en-US-GuyNeural",   "ru": "ru-RU-DmitryNeural"},
        "mail_client": {"de": "de-DE-AmalaNeural",  "uk": "uk-UA-PolinaNeural", "en": "en-GB-SoniaNeural", "ru": "ru-RU-SvetlanaNeural"},
        # Запасний голос автора ВІДПОВІДІ (parts), якщо card['name'] не
        # резолвиться через characters.js — той самий принцип, що
        # forum.post вище.
        "reply":       {"de": "de-DE-KatjaNeural",  "uk": "uk-UA-PolinaNeural", "en": "en-US-JennyNeural", "ru": "ru-RU-SvetlanaNeural"}
    },
    # Grammatik-Trainer (gram_* картки) — слова, що показуються на кнопках
    # відповіді (правильний варіант + дистрактори). Той самий голос для
    # всіх слів (справедливе порівняння звучання варіантів), як і в
    # sprachbau.distractors — озвучуються лише мовою PRIMARY_LANG.
    "gram": {
        "word": {"de": "de-DE-AmalaNeural", "uk": "uk-UA-PolinaNeural", "en": "en-GB-SoniaNeural", "ru": "ru-RU-SvetlanaNeural"}
    }
}

# QUIZ: запитання звучить ТИМ САМИМ голосом, що vocab.term, а правильна
# відповідь — тим самим, що vocab.short. Посилаємось на ті самі словники,
# а не дублюємо назви голосів: змінили голос term/short — квіз зміниться разом.
VOICE_MAPPING["quiz"] = {
    "question": VOICE_MAPPING["vocab"]["term"],
    "answer":   VOICE_MAPPING["vocab"]["short"],
}

# Пул дистракторів Grammatik-Trainer — ТОЧНА копія GRAM_DISTRACTOR_POOL
# з index.html (buildGramCards). Тримати синхронізовано вручну: якщо
# в index.html зʼявляється нова тема "закритого класу" або міняється
# список слів теми — треба продублювати зміну і тут, інакше для нових
# слів аудіо просто не згенерується.
GRAM_DISTRACTOR_POOL = {
    "wortstellung":                      ["weil", "obwohl", "wenn", "während", "nachdem", "bevor", "sobald", "da"],
    "negation":                          ["nicht", "kein", "keine", "nie", "niemand", "nichts", "ohne"],
    "konnektoren_zweiteilig":            ["sowohl", "weder", "zwar", "je", "entweder"],
    "es_pronomen":                       ["das", "dies", "man", "sie"],
    "indefinitpronomen":                 ["jemand", "niemand", "jeder", "etwas", "nichts", "einige", "alle", "manche"],
    "relativsatz_wer":                   ["wen", "wem", "wessen", "wie"],
    "konnektoren_infinitiv":             ["ohne", "anstatt", "statt", "um"],
    "waehrend_genitiv_praeposition":     ["während", "aufgrund", "trotz", "angesichts", "infolge", "wegen", "bezüglich", "unterhalb"],
    "vergleichssaetze_als_wie_je_desto": ["als", "wie", "je", "obwohl", "weil", "während", "bevor"],
    "textzusammenhang":                  ["allerdings", "dennoch", "jedoch", "trotzdem", "daher", "deshalb", "folglich", "außerdem"],
    "praepositionen_nomen_verb_adjektiv": ["an", "auf", "bei", "für", "mit", "nach", "über", "um", "von", "vor", "zu"],
}

GRAM_ANSWER_RE = re.compile(r'<g>(.*?)</g>')


def build_gram_card(item, primary_lang):
    """Відтворює buildGramCards() з index.html: правильна відповідь +
    ДЕТЕРМІНОВАНИЙ (без Math.random) вибір до 4 дистракторів — перші
    слова пулу теми (GRAM_DISTRACTOR_POOL), крім самої відповіді, у
    порядку, в якому їх записано в пулі. Це навмисно збігається з
    JS-версією: card.distractors там більше не рандомізується щосесії,
    тож 'gram_<id>_answer' / 'gram_<id>_distractors_N' стабільно
    відповідають тим самим словам — так само, як card.id+field у
    SPRACHBAUSTEINE. Якщо міняєте цю логіку тут — змініть і в
    buildGramCards() в index.html, інакше pregen-аудіо розійдеться
    з тим, що показує клієнт.

    Повертає {"card_id","answer","distractors"} або None, якщо клієнт
    таку картку не будує (відкритий клас теми / багатослівний маркер /
    <3 дистракторів).
    """
    gram_topic = item.get("gram")
    if not gram_topic:
        return None
    pool = GRAM_DISTRACTOR_POOL.get(gram_topic)
    if not pool:
        return None  # тема "відкритого класу" — Grammatik-Trainer її не показує

    def_field = item.get("def")
    text = def_field.get(primary_lang) if isinstance(def_field, dict) else None
    if not text:
        return None

    m = GRAM_ANSWER_RE.search(text)
    if not m:
        return None
    answer_word = re.sub(r'</?b>', '', m.group(1)).strip()
    if not answer_word or len(answer_word.split()) > 1:
        return None  # MVP: лише однослівні маркери

    distractors = [w for w in pool if w.lower() != answer_word.lower()][:4]
    if len(distractors) < 3:
        return None  # недостатньо дистракторів — картка не будується клієнтом

    return {
        "card_id": f"gram_{item['id']}",
        "answer": answer_word,
        "distractors": distractors,
    }


def collect_gram_words(raw_items, primary_lang):
    """Унікальні слова, що зʼявляються на кнопках Grammatik-Trainer
    (відповідь + дистрактори), зібрані з УСІХ карток курсу. Тут — саме
    дедуплікація: пул однієї теми (GRAM_DISTRACTOR_POOL) — це лише
    4-11 слів, а використовує його кожна VOCAB-картка цієї теми
    (десятки карток). Без дедуплікації кожна картка штампує ОКРЕМИЙ
    файл під те саме слово (gram_<id1>_answer, gram_<id2>_distractors_1,
    ...) — сотні майже ідентичних mp3 замість кількох десятків слів на
    тему. Дистрактори тепер детерміновані (build_gram_card, без
    Math.random), тож безпечно озвучити кожне слово ОДИН РАЗ і
    посилатись на нього з будь-якої картки за текстом слова.

    ДЕДУПЛІКАЦІЯ БЕЗ УРАХУВАННЯ РЕГІСТРУ (.lower() як ключ) — і це не
    косметика, а причина давнього бага "ті самі 56 файлів постійно
    перегенеруються": те саме слово-конектор у реченні природно
    трапляється і з великої літери (на початку речення — 'Allerdings'),
    і з малої (в середині — 'allerdings'), а в GRAM_DISTRACTOR_POOL
    (тут, у Python) слова завжди записані малими. Раніше words був
    звичайним case-sensitive set() — 'Allerdings' і 'allerdings'
    потрапляли туди як ДВА різні елементи, slugify_word() зводив обидва
    до ОДНОГО й того самого файлу (gram_word_allerdings_de_100), але
    кожен зі своїм текстом → своїм content_hash. Обидва проходили через
    okremі asyncio-таски, що писали в manifest.json під той самий mkey
    — хто з них завершувався ОСТАННІМ (а порядок завершення паралельних
    мережевих запитів до Edge TTS не гарантований), той і "вигравав" цей
    прогін. Наступного прогону програний варіант знову не збігався з
    manifest і йшов у CHANGED — і так безкінечно, два варіанти
    "боролися" за один mkey щоразу. Перший-по-порядку варіант (за
    порядком items у базі) тепер лишається канонічним завжди — і write
    в manifest.json стабілізується raз і назавжди.
    """
    words = {}  # lower() -> перша (за порядком items) форма слова
    for item in raw_items:
        card = build_gram_card(item, primary_lang)
        if not card:
            continue
        for w in [card["answer"]] + card["distractors"]:
            key = w.lower()
            if key not in words:
                words[key] = w
    return set(words.values())


def slugify_word(word):
    """Файлобезпечний, читабельний ідентифікатор слова для імені файлу.
    МАЄ давати той самий результат, що й slugifyGramWord() в index.html —
    інакше клієнт шукатиме не ту назву файлу."""
    slug = word.strip().lower()
    slug = re.sub(r'[^a-zäöüßа-яіїєёʼ0-9]+', '_', slug, flags=re.IGNORECASE)
    slug = slug.strip('_')
    return slug or hashlib.sha256(word.encode('utf-8')).hexdigest()[:8]

def get_voice_id(category, sub_type, lang):
    try:
        return VOICE_MAPPING[category][sub_type][lang]
    except KeyError:
        fallbacks = {"de": "de-DE-KatjaNeural", "uk": "uk-UA-PolinaNeural", "en": "en-US-AriaNeural", "ru": "ru-RU-SvetlanaNeural"}
        return fallbacks.get(lang, "de-DE-KatjaNeural")

def resolve_character_voice(characters_list, stored_id, target_lang):
    """Персонажа в картці dlg_XXX задано ОДНИМ id певної мови (напр.
    card['name_q'] = 'de_w_julia'), а генерувати аудіо треба на кожну
    мову картки (de/en/uk/ru). Конвенція id — '<lang>_<персонаж>'
    (de_w_julia, en_w_julia, uk_w_julia, ru_w_julia — той самий
    персонаж, 4 записи в CHARACTERS, по одному на мову). Тож беремо
    суфікс після мовного префікса ('w_julia') і шукаємо в CHARACTERS
    запис '<target_lang>_<той самий суфікс>' — так одна й та сама
    "людина" звучить відповідним голосом незалежно від того, якою
    мовою зараз озвучується репліка.

    Повертає edge_tts-голос або None, якщо персонажа для потрібної
    мови не знайдено (тоді викликач сам вирішує запасний варіант)."""
    if not stored_id or not characters_list:
        return None
    parts = stored_id.split('_', 1)
    if len(parts) != 2:
        return None
    persona_suffix = parts[1]  # напр. 'w_julia'
    target_id = f"{target_lang}_{persona_suffix}"
    for c in characters_list:
        if c.get("id") == target_id:
            return c.get("edge_tts")
    # Персонажа для цієї мови ще не описано в CHARACTERS (курс поки не
    # додав переклад) — пробуємо буквально заданий id, якщо його мова
    # раптом і так збігається з потрібною.
    for c in characters_list:
        if c.get("id") == stored_id and c.get("lang") == target_lang:
            return c.get("edge_tts")
    return None

def resolve_narrator_voice(characters_list, lang):
    """Голос дикторки мови lang: запис characters.js з role "narrator" (напр. de_narrator).
    None — для цієї мови дикторки нема, викликач бере голос із VOICE_MAPPING."""
    for c in characters_list or []:
        if c.get("role") == "narrator" and c.get("lang") == lang and c.get("edge_tts"):
            return c.get("edge_tts")
    return None

def redemittel_fields(item):
    """Впорядкований список полів-реплік ОДНІЄЇ картки dlg_XXX: 'task'
    (контекст ПЕРЕД діалогом, dlg_task у index.html — не належить
    жодному з двох співрозмовників) першим, далі — базові q/a завжди
    присутні, потім — за наявності в даних — q1/a1, q2/a2, ... доки в
    картці є хоч одне з полів наступного номера. Точна копія логіки
    _dlgCardTurns()/units-побудови в index.html — тримати
    синхронізовано, інакше pregen-аудіо розійдеться з тим, які репліки
    показує клієнт. Порожній per-мова текст 'task' (типово в картках
    без вступу) природно відсіюється нижче за загальним чеком
    порожнього тексту — не треба перевіряти тут."""
    turns = ['q', 'a']
    n = 1
    while n <= 30 and (f'q{n}' in item or f'a{n}' in item):
        if f'q{n}' in item: turns.append(f'q{n}')
        if f'a{n}' in item: turns.append(f'a{n}')
        n += 1
    # Диктор: слова (narrator_<репліка>) і запитання про зміст (ask_<репліка>) стоять ПЕРЕД
    # названою реплікою; голос — той самий, що в task (див. main()). Полів нема — нічого не додаємо.
    # goal — друга половина завдання (окремий файл, той самий голос); tips не озвучуємо.
    fields = ['task'] + (['goal'] if 'goal' in item else [])
    for t in turns:
        for prefix in ('narrator_', 'ask_'):
            if prefix + t in item: fields.append(prefix + t)
        fields.append(t)
    return fields

def forum_fields(item):
    """Впорядкований список полів-'реплік' ОДНІЄЇ картки forum_XXX:
    'task' (умова/тема допису — озвучується так само, як dlg_task у
    redemittel) першим, далі — role кожного елемента item['parts'] у
    тому порядку, в якому вони й так записані в базі (anrede,
    einleitung, meinung, pro, kontra, vorschlag, schluss, name). Точна
    відповідність _frmCardsToUnits()/FRM_ROLE_LABELS в index.html —
    тримати синхронізовано, інакше pregen-аудіо розійдеться з тим, що
    показує клієнт.

    ⚠️ Одна з ролей у parts буквально зветься "name" (підпис під
    дописом, напр. "Anna") — НЕ плутати з card['name'] на рівні картки
    (id персонажа-автора з characters.js, напр. "de_w_anna"). Саме тому
    forum_XXX, на відміну від redemittel, НЕ переливається в generic
    "field_obj = item.get(field)"-цикл нижче (там 'name' резолвився б
    у card['name'] замість тексту репліки-підпису) — обробляється
    окремою гілкою (див. internal_cat == "forum" у main())."""
    # Лист у новому форматі: task — ситуація, goal — завдання; tips (пункти) не озвучуємо
    fields = ['task'] + (['goal'] if item.get('goal') else [])
    for part in item.get('parts') or []:
        role = part.get('role') if isinstance(part, dict) else None
        if role:
            fields.append(role)
    return fields

def forum_field_text(item, field):
    """Текст (мовний dict {de,en,uk,ru}) для поля картки forum_XXX —
    'task' читається з item['task'] напряму, будь-яке інше поле
    шукається за role серед item['parts']. Повертає {} якщо не
    знайдено (виклик коду тоді просто нічого не генерує для нього).
    'role' — службовий ключ самого part-об'єкта, не мова, тому явно
    виключений з результату (інакше цикл нижче спробував би озвучити
    буквальний рядок ролі, напр. 'anrede', як "текст мовою role")."""
    if field in ('task', 'goal'):
        return item.get(field) or {}
    for part in item.get('parts') or []:
        if isinstance(part, dict) and part.get('role') == field:
            return {k: v for k, v in part.items() if k != 'role'}
    return {}

STORY_EXAMINER_PERSONA_ID = "de_w_nina"
# Фіксований голос "екзаменатора" для запитань Mündliche Prüfung —
# Teil 1 (як у var STORY_TASK.questions, так і у var STORY[].customQA[].q).
# de_w_nina — повторне використання наявного персонажа (не новий запис
# у characters.js): жіночий голос, максимальний контраст із de_m_david
# (голос розповідача STORY), і найменш "зайнятий" серед жіночих голосів
# в існуючих діалогах курсу. Той самий id для ВСІХ тем/прикладів —
# екзаменатор один і той самий, на відміну від розповідача (card['name']),
# який може відрізнятись від картки до картки.

def story_task_fields(item):
    """var STORY_TASK — умова завдання на ОДНУ тему (8 тем у B2).
    Озвучуються лише questions[] (стандартизовані запитання
    екзаменатора) — topic/task/tips лишаються текстом без аудіо, той
    самий принцип, що й 'task' у story_fields() нижче."""
    fields = []
    for q in item.get('questions') or []:
        qid = q.get('id') if isinstance(q, dict) else None
        if qid:
            fields.append(qid)
    return fields

def story_task_field_text(item, field):
    for q in item.get('questions') or []:
        if isinstance(q, dict) and q.get('id') == field:
            return {k: v for k, v in q.items() if k != 'id'}
    return {}

def story_fields(item):
    """Mündliche Prüfung — Teil 1 (var STORY). На відміну від forum_fields()
    вище, 'task' (умова завдання) сюди НЕ входить — тепер він взагалі
    живе в іншій картці (var STORY_TASK), не тут. Окрім parts[] (сама
    усна розповідь), сюди входять:
      - answers[]  — відповіді розповідача на СТАНДАРТИЗОВАНІ запитання
                     екзаменатора (qId відповідає questions[].id у
                     відповідній картці var STORY_TASK з тим самим
                     topicNum) — голос той самий, що й parts (наратор).
      - customQA[] — індивідуальні запитання+відповіді ЛИШЕ до цього
                     конкретного прикладу (не переюзаються іншими
                     прикладами тієї ж теми, на відміну від answers[]) —
                     кожен запис дає ДВА поля: власне запитання (голос
                     екзаменатора) і відповідь (голос наратора). Див.
                     story_field_persona() нижче — саме тому voice для
                     "story" тепер залежить від КОНКРЕТНОГО field, а не
                     єдиний на всю картку, як було раніше."""
    fields = []
    for part in item.get('parts') or []:
        role = part.get('role') if isinstance(part, dict) else None
        if role:
            fields.append(role)
    for a in item.get('answers') or []:
        qid = a.get('qId') if isinstance(a, dict) else None
        if qid:
            fields.append(qid)
    for i, qa in enumerate(item.get('customQA') or [], start=1):
        if isinstance(qa, dict):
            if qa.get('q'): fields.append(f"cqa{i}_q")
            if qa.get('a'): fields.append(f"cqa{i}_a")
    return fields

def story_field_text(item, field):
    for part in item.get('parts') or []:
        if isinstance(part, dict) and part.get('role') == field:
            return {k: v for k, v in part.items() if k != 'role'}
    for a in item.get('answers') or []:
        if isinstance(a, dict) and a.get('qId') == field:
            return {k: v for k, v in a.items() if k != 'qId'}
    m = re.match(r'^cqa(\d+)_([qa])$', field)
    if m:
        idx, which = int(m.group(1)), m.group(2)
        custom = item.get('customQA') or []
        if 1 <= idx <= len(custom) and isinstance(custom[idx-1], dict):
            return custom[idx-1].get(which) or {}
    return {}

def story_field_persona(item, field):
    """Яким голосом озвучувати КОНКРЕТНЕ поле картки var STORY: голос
    розповідача (card['name']) для parts[]/answers[]/customQA[].a, або
    фіксований голос екзаменатора для customQA[].q. Questions у самій
    var STORY_TASK завжди йдуть голосом екзаменатора без цієї функції
    (там єдиний тип поля на всю картку — окрема гілка в main())."""
    if field.endswith('_q') and re.match(r'^cqa\d+_q$', field):
        return STORY_EXAMINER_PERSONA_ID
    return item.get("name")

def eml_fields(item):
    """Впорядкований список полів-'реплік' ОДНІЄЇ картки email_XXX —
    той самий принцип, що forum_fields() щойно вище, лише замість
    одного 'task' тут ДВА вступні листи ('mail_boss' — пересилка від
    керівника, 'mail_client' — сам лист-скарга клієнта), далі — role
    кожного елемента item['parts'] (anrede, bezugnahme, entschuldigung,
    grund, loesung, grussformel, unterschrift). Точна відповідність
    _emlCardsToUnits()/EML_ROLE_LABELS в index.html — тримати
    синхронізовано, інакше pregen-аудіо розійдеться з тим, що показує
    клієнт."""
    fields = ['mail_boss', 'mail_client']
    for part in item.get('parts') or []:
        role = part.get('role') if isinstance(part, dict) else None
        if role:
            fields.append(role)
    return fields

def eml_field_text(item, field):
    """Текст (мовний dict {de,en,uk,ru}) для поля картки email_XXX —
    той самий принцип, що forum_field_text() щойно вище. 'mail_boss'/
    'mail_client' читаються з відповідного top-level об'єкта картки
    напряму (там, окрім de/en/uk/ru, є ще службові 'von'/'betreff' —
    не мовні ключі, тож нешкідливі: викликач бере лише item[primary_lang]
    напряму, а не ітерує всі ключі об'єкта). Будь-яке інше поле
    шукається за role серед item['parts'], як і у forum."""
    if field == 'mail_boss':
        return item.get('mail_boss') or {}
    if field == 'mail_client':
        return item.get('mail_client') or {}
    for part in item.get('parts') or []:
        if isinstance(part, dict) and part.get('role') == field:
            return {k: v for k, v in part.items() if k != 'role'}
    return {}

def quiz_correct_answer(item):
    """Мовний dict ({de,en,uk,ru,correct:True}) правильної відповіді картки
    з var QUIZ — перший запис answers[] з correct:true. Службовий ключ
    'correct' мовою не є: викликач відсіює його перевіркою `lang in audio_config`.
    Порожній dict, якщо правильної відповіді в картці немає."""
    for a in item.get('answers') or []:
        if isinstance(a, dict) and a.get('correct'):
            return a
    return {}

def clean_text(text, lang=None):
    if not text:
        return ""
    if isinstance(text, list):
        text = ", ".join(text)

    # '&' — ПІДТВЕРДЖЕНО ламав синтез Edge TTS раніше (vocab: довелось
    # вручну міняти в самій базі). Судячи з усього, рушій не завжди
    # коректно озвучує сам символ (SSML його лише XML-екранує в
    # '&amp;', вимова лишається на розсуд рушія) — і сусіднє слово може
    # "губитися" з потоку WordBoundary-подій (саме це і трапилось у
    # трьох email_XXX mail_client з назвами компаній на кшталт "Nadel &
    # Faden"). Замінюємо на явне слово ДО відправки в TTS — надійніший
    # фікс, ніж толерувати розбіжність постфактум: прибирає причину, а
    # не просто приховує симптом.
    if '&' in text:
        amp_word = AMPERSAND_WORDS.get(lang, 'und')
        text = re.sub(r'\s*&\s*', ' ' + amp_word + ' ', text)

    if '=' in text:
        eq_word = EQUALS_WORDS.get(lang, 'equals')
        text = re.sub(r'\s*=\s*', ' ' + eq_word + ' ', text)

    # '+' — той самий клас проблеми, що '&' щойно вище, лише в ІНШИЙ бік:
    # Edge TTS, судячи з усього, озвучує сам символ як слово "Plus" —
    # WordBoundary-подій виявляється БІЛЬШЕ, ніж очікує токенізатор (не
    # менше, як у випадку з '&'), напр. "sich schützen (vor + Dat.)" —
    # очікуємо 4 токени, Edge дає 5. У базі курсу '+' — ЛИШЕ граматична
    # позначка (напр. "vor + Dat." = "прийменник vor керує давальним
    # відмінком"), а не математичний плюс, тож на відміну від '&' тут
    # не підставляємо слово — просто прибираємо символ повністю.
    # '+' одразу після відкриваючої дужки, без пробілу перед ним, як
    # "(+ дат. пад.)" (uk/ru/en-переклади граматичних приміток; у
    # німецькому "der Umgang mit + Dativ" такого немає — там '+' і так
    # оточений пробілами з обох боків, загальне правило нижче впорається
    # саме). Загальне правило \s*\+\s* → ' ' тут дало б "( дат. пад.)" —
    # вставило пробіл МІЖ дужкою і текстом, якого не було в оригіналі:
    # дужка "відокремлюється" від решти, і Edge TTS, судячи з усього,
    # озвучує цю відокремлену дужку як фантомне зайве слово (звідси
    # "отримано 5, очікує 4"). Тому цей випадок — ОКРЕМО, ДО загального
    # правила: "(+ " → "(" без жодного зайвого пробілу.
    if '(+' in text:
        text = re.sub(r'\(\+\s*', '(', text)

    if '+' in text:
        text = re.sub(r'\s*\+\s*', ' ', text)

    # <br> позначає розрив між реченнями/думками — для TTS це має бути
    # пауза, а не пробіл, тому переводимо в крапку ДО видалення інших тегів.
    # Якщо перед <br> вже стоїть розділовий знак (. ! ?…), крапку не дублюємо.
    text = re.sub(r'\s*<br\s*/?>\s*', '<<BR>>', text, flags=re.IGNORECASE)
    text = re.sub(r'(?<=[.!?…])<<BR>>', ' ', text)
    text = text.replace('<<BR>>', '. ')

    # <g>/<b>/<r> — лише граматична/смислова розмітка, вміст залишається,
    # самі теги-обгортки прибираємо без заміни на пробіл. <r> — маркер
    # стандартних фраз (Redemittel) у діалогах; для TTS це звичайний
    # текст, лише на клієнті він підсвічується кольором.
    text = re.sub(r'</?g>', '', text)
    text = re.sub(r'</?b>', '', text)
    text = re.sub(r'</?r>', '', text)

    # Будь-які інші теги, які могли залишитись, — прибираємо як раніше.
    text = re.sub(r'<[^>]+>', ' ', text)
    text = text.replace('\n', ' ').replace('\r', ' ')
    text = text.replace('/', ' ')
    text = re.sub(r'\s+', ' ', text).strip()
    # Прибираємо можливий пробіл перед крапкою, що утворився після <br>.
    text = re.sub(r'\s+\.', '.', text)
    return text

def compute_content_hash(cleaned_text, voice, rate):
    """Хеш від (очищений текст + голос + швидкість).
    Зміна тексту картки АБО зміна голосу в VOICE_MAPPING дають інший хеш —
    і тільки тоді файл вважається застарілим і йде на перегенерацію."""
    payload = f"{cleaned_text}|{voice}|{rate}"
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:10]

# Суфікс, яким позначається в manifest.json той факт, що для файлу вже
# згенеровано .words.json (таймінг слів), а не лише сам mp3. Замість
# окремого стану "чи є таймінг" на диску (дорога перевірка файлової
# системи на тисячах записів) кодуємо це прямо у значенні manifest —
# порівняння "очікуване значення vs збережене" тоді саме по собі виявляє
# і зміну контенту (CHANGED), і старий запис без таймінгу (TIMING-BACKFILL),
# без жодного stat()-виклику. TTS_BACKFILL_TIMINGS більше не потрібен:
# бекфіл старих файлів (mp3 без .words.json) стається сам собою на
# найближчому звичайному прогоні, щойно для їхньої категорії/мови
# want_timing стає True.
TIMED_SUFFIX = "+t"

# Суфікс "+c" (cut): у mp3 обрізано тишу на початку й у кінці (trim_mp3_silence),
# а .words.json зсунуто на вирізаний початок. Стоїть ПЕРЕД "+t" ("<hash>+c+t"):
# застосунок перевіряє таймінг через v.slice(-2) === '+t', тож "+t" має лишатися
# в кінці. Запис без "+c" у курсі/категорії з увімкненим обрізанням — старий файл
# із паузами: генератор перегенерує його (TRIM), а застосунок до того часу
# грає його як раніше. Значення змінюється лише для реально перегенерованого
# файлу, тож користувачі заново завантажують тільки його.
TRIMMED_SUFFIX = "+c"

def manifest_value(content_hash, want_timing, trimmed=False):
    """Значення, що пишеться в manifest.json для ключа: content_hash,
    доповнений позначкою TRIMMED_SUFFIX (тишу обрізано) і TIMED_SUFFIX,
    якщо для цього файлу мав бути (і, відповідно, вже є) згенерований
    .words.json."""
    return (f"{content_hash}"
            f"{TRIMMED_SUFFIX if trimmed else ''}"
            f"{TIMED_SUFFIX if want_timing else ''}")

def manifest_hash_part(value):
    """Витягує чистий content_hash зі значення manifest.json — незалежно
    від того, чи позначений він TIMED_SUFFIX. Завдяки цьому старий запис
    (закомічений до появи таймінгу, тому без суфіксу) з тим самим хешем,
    що й зараз, коректно розпізнається як 'контент не змінився, просто
    таймінгу ще бракує' — а не як 'CHANGED', що змусило б перегенерувати
    сам mp3 без потреби."""
    if value is None:
        return None
    if value.endswith(TIMED_SUFFIX):
        value = value[:-len(TIMED_SUFFIX)]
    if value.endswith(TRIMMED_SUFFIX):
        value = value[:-len(TRIMMED_SUFFIX)]
    return value


# ── Обрізання тиші на початку й у кінці mp3 ─────────────────────────────
# Edge TTS дає ~0,2 с тиші перед голосом і 0,4–1,2 с після (залежно від
# голосу й швидкості). На коротких словах це помітно і на слух, і на хвилі
# («еквалайзері») у вправі на вимову. Тишу вирізаємо цілими mp3-кадрами —
# без перекодування, тобто без втрати якості й без ffmpeg.
#
# Типово обрізаємо ВСЕ аудіо: усі курси, усі категорії (слова, квізи, діалоги,
# Sprachbausteine, Schreiben, Mündliche Prüfung, Grammatik-Trainer, службові фрази).
# Звузити можна змінними TTS_TRIM_COURSES / TTS_TRIM_CATS (через кому; "all" — усі),
# вимкнути — TTS_TRIM_COURSES=none. Паузу між репліками діалогу й між полями
# картки робить сам застосунок (V.pause, «Пауза» в налаштуваннях), тож обрізана
# тиша в кінці файлу її не прибирає.
TRIM_COURSES = {c.strip() for c in os.environ.get('TTS_TRIM_COURSES', 'all').split(',') if c.strip() and c.strip() != 'none'}
TRIM_CATS = {c.strip() for c in os.environ.get('TTS_TRIM_CATS', 'all').split(',') if c.strip()}
# Скільки тиші лишати перед першим і після останнього звуку голосу (с).
# Початок: ще +2 «розгінні» кадри (TRIM_PRIME_FRAMES), тож фактично ~0,08–0,1 с.
TRIM_LEAD_KEEP = float(os.environ.get('TTS_TRIM_LEAD', '0.03'))
TRIM_TAIL_KEEP = float(os.environ.get('TTS_TRIM_TAIL', '0.15'))
# Кожен кадр Edge-mp3 бере частину своїх даних із попередніх кадрів («бітовий
# резервуар», до 255 байт ≈ 2 кадри). Тому перед першим потрібним кадром
# лишаємо 2 кадри тиші: декодер на них «розганяється» (видає тишу), а голос
# далі декодується повністю.
TRIM_PRIME_FRAMES = 2
# Поріг «голосу»: частка від найгучнішого вікна 5 мс. Низький, щоб тихі
# приголосні на краях слова (f, h, s) не прийняти за тишу.
TRIM_REL_THRESHOLD = 0.01
TRIM_ABS_THRESHOLD = 30          # у семплах int16 — шум кодування нижче за це
# Після обрізання енергія голосу має зберегтися щонайменше на стільки; інакше
# файл лишаємо як був (краще пауза, ніж зрізаний звук).
TRIM_MIN_ENERGY_KEPT = 0.97

def trim_wanted(course, internal_cat):
    """Чи обрізати тишу у файлах цього курсу й категорії (див. TRIM_COURSES)."""
    if not TRIM_COURSES or ('all' not in TRIM_CATS and internal_cat not in TRIM_CATS):
        return False
    return 'all' in TRIM_COURSES or course in TRIM_COURSES

# ── Голоси персонажів для карток слів (VOCAB) ──────────────────
# Для курсів із TTS_VOICES_COURSES (через кому або "all") поля VOICED_FIELDS мовою курсу
# (PRIMARY_LANG) озвучуються голосом ПЕРСОНАЖА, ПРИЗНАЧЕНОГО КАРТЦІ полем spk, — у ЗВИЧАЙНОМУ
# файлі <id>_<поле>_<мова>_<швидкість>.mp3 (схема з 16.12.2026: один файл на поле, без дубля
# голосом за замовчуванням). Змінився spk — змінився голос, отже й хеш: файл перегенерується
# під тією самою назвою. Хто читає файл, застосунок бере з card.spk (vocabFieldSpeaker).
# Стара схема (до 16.12.2026) мала окремі варіанти <id>_<поле>-<персонаж>_<мова>_<швидкість>.mp3
# (персонаж — id без мовного префікса: de_w_anna → w_anna) поруч зі звичайним файлом. Перехід:
#   • якщо варіант потрібного персонажа вже є в маніфесті з тим самим значенням — його mp3 і
#     .words.json КОПІЮЮТЬСЯ під звичайну назву без нового синтезу (run_voice_copies);
#   • варіант прибирається, щойно звичайний файл став актуальним (prune_stale_voice_variants);
#   • поки звичайний файл ще старий (голос за замовчуванням), варіант лишається — застосунок
#     (vocabVoiceVariant) грає його, тож голос і персонаж на екрані збігаються весь час.
#
# Поле картки spk (схема з 27.11.2026, план .claude/plans/audio-voices-plan.md):
#   spk: {term: 'de_w_julia', def: 'de_m_max'} — term читає Julia (а з нею forms і short:
#        одна людина називає слово й пояснює його), приклад def — Max; def2…def8 — свої ключі.
#   spk: 'de_w_julia'                 — один персонаж на всі поля картки.
#   spk: 'w' / 'm' / список           — лише ці персонажі (стара схема; генерує кожного зі списку).
#   Немає spk (або для поля нічого не призначено) — звичайний файл голосом за замовчуванням
#   (VOICE_MAPPING), як раніше.
#   Кілька персонажів на поле (список, 'w'/'m') — файл один, читає перший із них.
# Персонажа можна писати з мовним префіксом чи без (de_w_anna = w_anna) — схема мовно-нейтральна.
VOICES_COURSES = {c.strip() for c in os.environ.get('TTS_VOICES_COURSES', '').split(',') if c.strip()}
VOICED_FIELDS = tuple(f.strip() for f in os.environ.get('TTS_VOICES_FIELDS', 'term,forms,short,def,def2,def3,def4,def5,def6,def7,def8').split(',') if f.strip())
VOICE_VARIANT_SEP = '-'
_SPK_WARNED = set()

def voices_wanted(course):
    return bool(VOICES_COURSES) and ('all' in VOICES_COURSES or course in VOICES_COURSES)

def course_speakers(characters_list, lang):
    """[(suffix, edge_tts, gender)] персонажів мови lang у порядку characters.js."""
    out = []
    for c in characters_list or []:
        if c.get("role") == "narrator":
            continue   # дикторка — не персонаж, карток VOCAB не читає
        cid, voice = c.get("id") or "", c.get("edge_tts")
        if c.get("lang") != lang or not voice or not cid.startswith(lang + "_"):
            continue
        out.append((cid[len(lang) + 1:], voice, c.get("gender") or ""))
    return out

def card_speakers(item, field, speakers, lang):
    """Персонажі, якими озвучувати поле картки: лише ті, кого призначено в spk.
    Нічого не призначено — [] (поле звучить голосом за замовчуванням, без варіантів)."""
    spk = item.get("spk")
    if isinstance(spk, dict):
        spk = spk.get(field, spk.get("term") if field in ("forms", "short") else None)
    if spk is None or spk == "" or spk == []:
        return []
    wanted = spk if isinstance(spk, list) else [spk]
    by_suffix = {s[0]: s for s in speakers}
    out, bad = [], []
    for w in wanted:
        w = str(w).strip()
        if w in ("w", "m"):
            out += [s for s in speakers if s[2] == w and s not in out]
            continue
        suffix = w[len(lang) + 1:] if w.startswith(lang + "_") else w
        if suffix in by_suffix:
            if by_suffix[suffix] not in out:
                out.append(by_suffix[suffix])
        else:
            bad.append(w)
    if bad and (item.get("id"), field) not in _SPK_WARNED:
        _SPK_WARNED.add((item.get("id"), field))
        print(f"⚠ {item.get('id')}: spk {bad} — такого персонажа мови {lang} немає в characters.js.", flush=True)
    # Помилка в spk (персонажа нема в characters.js) — без варіантів: звучить голос за замовчуванням.
    return out

def card_field_voice(item, field, speakers, lang):
    """(suffix, edge_tts) персонажа, що читає поле картки, або None (spk не призначено —
    голос за замовчуванням). Один файл на поле: при кількох персонажах — перший."""
    sp = card_speakers(item, field, speakers, lang)
    return (sp[0][0], sp[0][1]) if sp else None

def spk_blocks_field(course, item, field, spk_voice):
    """True — поле картки поки НЕ озвучувати: персонажа не призначено (курс із
    SPK_REQUIRED_COURSES) або призначено, але його голосу не знайдено (нема в characters.js,
    курсу нема в TTS_VOICES_COURSES). Голос за замовчуванням тут був би чужим для персонажа."""
    if spk_voice or field not in VOICED_FIELDS:
        return False
    if course in SPK_REQUIRED_COURSES:
        return True
    spk = item.get("spk")
    if isinstance(spk, dict):
        spk = spk.get(field, spk.get("term") if field in ("forms", "short") else None)
    return bool(spk)

_MP3_BITRATES_V2_L3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
_MP3_SAMPLE_RATES = {2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}  # MPEG-2 / MPEG-2.5

def _mp3_frames(data):
    """Межі кадрів mp3 як [(зсув, розмір)] і частота дискретизації.
    Лише MPEG-2/2.5 Layer III без ID3 — саме такі файли дає Edge TTS
    (24 кГц, 48 кбіт/с, моно). Для будь-чого іншого — None (файл не чіпаємо)."""
    frames, i, sr = [], 0, None
    while i + 4 <= len(data):
        b0, b1, b2 = data[i], data[i + 1], data[i + 2]
        if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
            return None
        ver, layer = (b1 >> 3) & 3, (b1 >> 1) & 3
        bri, sri, pad = b2 >> 4, (b2 >> 2) & 3, (b2 >> 1) & 1
        if layer != 1 or ver not in _MP3_SAMPLE_RATES or sri == 3 or not _MP3_BITRATES_V2_L3[bri]:
            return None
        cur_sr = _MP3_SAMPLE_RATES[ver][sri]
        if sr is None:
            sr = cur_sr
        elif cur_sr != sr:
            return None
        size = 72000 * _MP3_BITRATES_V2_L3[bri] // cur_sr + pad
        if i + size > len(data):
            break                       # неповний останній кадр — відкидаємо
        frames.append((i, size))
        i += size
    return (frames, sr) if frames else None

def _speech_bounds(pcm, sr):
    """(початок, кінець) голосу в секундах за гучністю вікнами по 5 мс, або None."""
    win = max(1, sr // 200)
    rms = []
    for s in range(0, len(pcm) - win + 1, win):
        chunk = pcm[s:s + win]
        rms.append((sum(x * x for x in chunk) / win) ** 0.5)
    if not rms:
        return None
    th = max(max(rms) * TRIM_REL_THRESHOLD, TRIM_ABS_THRESHOLD)
    active = [k for k, v in enumerate(rms) if v > th]
    if not active:
        return None
    return active[0] * win / sr, (active[-1] + 1) * win / sr

def _energy(pcm, sr, t0=0.0, t1=None):
    a = max(0, int(t0 * sr))
    b = len(pcm) if t1 is None else min(len(pcm), int(t1 * sr))
    return sum(x * x for x in pcm[a:b])

def trim_mp3_silence(path):
    """Обрізає тишу на початку й у кінці mp3 (цілими кадрами, без перекодування).
    Повертає, на скільки секунд зсунувся початок (на це треба зсунути таймінг
    слів), або 0.0, якщо файл не змінено."""
    data = pathlib.Path(path).read_bytes()
    parsed = _mp3_frames(data)
    if not parsed:
        print(f"⚠️  Обрізання тиші: невідомий формат mp3 — {path} лишено як є.", flush=True)
        return 0.0
    frames, sr = parsed
    frame_dur = 576 / sr                # MPEG-2/2.5 Layer III: 576 семплів на кадр
    pcm = miniaudio.decode(data, output_format=miniaudio.SampleFormat.SIGNED16,
                           nchannels=1, sample_rate=sr).samples
    bounds = _speech_bounds(pcm, sr)
    if not bounds:
        return 0.0
    onset, offset = bounds
    n = len(frames)
    drop = max(0, int((onset - TRIM_LEAD_KEEP) / frame_dur) - TRIM_PRIME_FRAMES)
    # +1 кадр: декодер добудовує кінець кадру разом із наступним (перекриття MDCT).
    end = min(n, int((offset + TRIM_TAIL_KEEP) / frame_dur) + 2)
    if end - drop < 1 or (drop == 0 and end >= n):
        return 0.0
    first_off = frames[drop][0]
    last_off, last_size = frames[end - 1]
    trimmed = data[first_off:last_off + last_size]

    # Контроль: голос після обрізання має бути на місці повністю.
    new_pcm = miniaudio.decode(trimmed, output_format=miniaudio.SampleFormat.SIGNED16,
                               nchannels=1, sample_rate=sr).samples
    kept = _energy(new_pcm, sr) / max(1, _energy(pcm, sr, onset, offset))
    if kept < TRIM_MIN_ENERGY_KEPT:
        print(f"⚠️  Обрізання тиші: після обрізання лишилось {kept:.1%} енергії голосу — {path} лишено як є.", flush=True)
        return 0.0
    pathlib.Path(path).write_bytes(trimmed)
    return drop * frame_dur

def _error_snippet(text, pos, context=80):
    """Фрагмент тексту навколо позиції помилки json.loads (pos —
    символьний офсет від початку рядка, що передавався в json.loads)."""
    start = max(0, pos - context)
    end = min(len(text), pos + context)
    snippet = text[start:end].replace('\n', '⏎')
    marker_pos = pos - start
    return f"{snippet}\n{' ' * marker_pos}^-- тут"


def _single_to_double_quoted_values(s):
    """Конвертує 'значення' (одинарні лапки) на "значення" (подвійні) —
    ЛИШЕ в позиції значення (одразу після ':', тобто property value),
    а не будь-де в тексті. Так апострофи всередині вже ПОДВІЙНОлапкових
    рядків картки (напр. "ім'я") лишаються недоторканими — цей regex їх
    навіть не бачить, він шукає конкретно ':' + одинарні лапки."""
    def repl(m):
        inner = m.group(1)
        inner = inner.replace("\\'", "'")   # \' → ' (розекранування)
        inner = inner.replace('"', '\\"')   # а вже наявні " екрануємо
        return ': "' + inner + '"'
    return re.sub(r":\s*'((?:[^'\\]|\\.)*)'", repl, s)


_JS_NUMBER_RE = re.compile(r'-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?')
_JS_IDENT_RE = re.compile(r'[A-Za-z_$][\w$]*')
_JS_KEY_COLON_RE = re.compile(r'\s*:')


def _js_literal_to_json(src):
    r"""Посимвольний перетворювач JS-літералу масиву/об'єкта на JSON. Це
    ТРЕТІЙ, останній fallback у _parse_js_array_blocks — він підхоплює все,
    що не змогли ні строгий json.loads, ні regex-нормалізація.

    Розуміє те, що валідне в JS, але не в JSON:
      - рядки в ОДИНАРНИХ лапках ВСЮДИ — і як значення об'єкта, і як елементи
        масиву (['all_001','all_002'] — саме це ламало масив LESSONS: старий
        regex міняв лапки лише одразу після ':', а в масивах не чіпав);
      - ключі об'єктів без лапок ({id:'x'});
      - коментарі // та /* */ (розпізнаються лише ПОЗА рядками, тож 'http://'
        усередині тексту не псується);
      - кому перед ']' або '}';
      - escape-послідовності: \' \" \n \xHH \uXXXX \u{...}.
    Кидає ValueError з позицією, якщо зустріла щось, чого JSON не передає
    (напр. посилання на змінну на кшталт CHARACTER_AVATARS.x)."""
    out = []
    i, n = 0, len(src)
    while i < n:
        ch = src[i]
        if ch.isspace():
            i += 1
            continue
        if src.startswith('//', i):
            j = src.find('\n', i)
            i = n if j == -1 else j + 1
            continue
        if src.startswith('/*', i):
            j = src.find('*/', i + 2)
            if j == -1:
                raise ValueError(f"незакритий коментар /* на позиції {i}")
            i = j + 2
            continue
        if ch in '"\'':
            quote = ch
            start = i
            i += 1
            body = []
            while True:
                if i >= n:
                    raise ValueError(f"незакритий рядок, що починається на позиції {start}")
                c = src[i]
                if c == quote:
                    i += 1
                    break
                if c == '\\':
                    i += 1
                    if i >= n:
                        raise ValueError(f"обірваний escape-символ у кінці тексту (рядок з позиції {start})")
                    e = src[i]
                    if e == 'u':
                        if src[i + 1:i + 2] == '{':
                            j = src.index('}', i)
                            body.append(json.dumps(chr(int(src[i + 2:j], 16)))[1:-1])
                            i = j + 1
                        else:
                            body.append('\\u' + src[i + 1:i + 5])
                            i += 5
                    elif e == 'x':
                        body.append('\\u00' + src[i + 1:i + 3])
                        i += 3
                    elif e in 'ntrbf':
                        body.append('\\' + e)
                        i += 1
                    elif e == 'v':
                        body.append('\\u000b')
                        i += 1
                    elif e == '0':
                        body.append('\\u0000')
                        i += 1
                    elif e in '\r\n':
                        # продовження рядка через backslash + перенос — нічого не додає
                        if e == '\r' and src[i + 1:i + 2] == '\n':
                            i += 1
                        i += 1
                    else:
                        body.append(json.dumps(e)[1:-1])   # \' \" \\ \/ та будь-який інший символ
                        i += 1
                elif c == '"':
                    body.append('\\"')
                    i += 1
                elif ord(c) < 0x20:
                    body.append(json.dumps(c)[1:-1])
                    i += 1
                else:
                    body.append(c)
                    i += 1
            out.append('"' + ''.join(body) + '"')
            continue
        m = _JS_NUMBER_RE.match(src, i)
        if m and (ch.isdigit() or ch in '-.'):
            token = m.group(0)
            i = m.end()
            out.append(json.dumps(token) if _JS_KEY_COLON_RE.match(src, i) else token)
            continue
        m = _JS_IDENT_RE.match(src, i)
        if m:
            ident = m.group(0)
            i = m.end()
            if _JS_KEY_COLON_RE.match(src, i):
                out.append(json.dumps(ident))
            elif ident in ('true', 'false', 'null'):
                out.append(ident)
            elif ident == 'undefined':
                out.append('null')
            else:
                raise ValueError(f"невідомий токен '{ident}' на позиції {i - len(ident)} — "
                                 f"це посилання на змінну/вираз, а не літерал")
            continue
        if ch in '}]':
            if out and out[-1] == ',':
                out.pop()          # кома перед закриваючою дужкою
            out.append(ch)
            i += 1
            continue
        if ch in '{[,:':
            out.append(ch)
            i += 1
            continue
        raise ValueError(f"неочікуваний символ {ch!r} на позиції {i}")
    return ''.join(out)


def _parse_js_array_blocks(content, file_path, skip_vars=(), only_vars=None):
    """Спільна логіка розбору 'var/let/const/export NAME = [...]' блоків
    з тексту JS-файлу — використовується і для файлів курсів
    (раніше — load_js_database), і для спільного characters.js
    (load_characters_file). Повертає список (var_name, items) — items
    це вже розпарсений Python-список словників.

    Спершу строгий json.loads(); якщо не вдалось (людяний JS-стиль з
    нелапкованими ключами об'єкта і/або одинарними лапками у значеннях)
    — fallback-нормалізація. Обидва варіанти прибирають // та /* */
    коментарі і trailing comma перед парсингом."""
    blocks = re.findall(r'(?:var|let|const|export)\s+(\w+)\s*=\s*(\[.*?\])\s*(;|\n\n|var|let|const|export|$)', content, re.DOTALL)

    if not blocks:
        print(f"⚠ У файлі {file_path} regex не знайшов жодного блоку виду "
              f"'var/let/const/export NAME = [...]'. Файл або порожній, "
              f"або має нестандартну структуру — перевір вручну.", flush=True)

    results = []
    for var_name, array_content, _ in blocks:
        # skip_vars — масиви, які цьому викликачу не потрібні: не парсимо їх
        # взагалі (не засмічуємо лог помилками про дані, які генератор усе
        # одно ігнорує, напр. LESSONS/CATS у gen_audio).
        if var_name in skip_vars:
            continue
        # only_vars — навпаки, парсимо ЛИШЕ ці масиви (characters.js містить ще
        # CSS і код малювання персонажів — масиви, що не є даними).
        if only_vars is not None and var_name not in only_vars:
            continue
        clean_array = re.sub(r'//.*', '', array_content)
        clean_array = re.sub(r'/\*.*?\*/', '', clean_array, flags=re.DOTALL)
        clean_array = re.sub(r',\s*([\]\}])', r'\1', clean_array)

        try:
            items = json.loads(clean_array)
            if isinstance(items, list):
                results.append((var_name, items))
        except json.JSONDecodeError as e_strict:
            # Деякі масиви (наприклад SPRACHBAUSTEINE) написані в "людяному"
            # JS-стилі з нелапкованими ключами об'єкта ({id:"x"} замість
            # {"id":"x"}) і/або одинарними лапками у значеннях (значення
            # {"id":'NVV'} замість {"id":"NVV"} — саме так була написана
            # CATS у Deutsch-B2-Beruf.js/Financial-Accounting-Foundations.js,
            # через що весь масив падав ЦІЛКОМ) — валідний JS, невалідний
            # JSON. Застосовуємо нормалізацію ЛИШЕ як fallback, коли
            # строгий парсинг провалився: масиви з текстом, що містить
            # двокрапки/апострофи всередині ПОДВІЙНОлапкових рядкових
            # значень (DIALOGE тощо), уже парсяться строгим json.loads()
            # вище і НІКОЛИ не доходять до цього regex.
            e_fallback = None
            normalized = None
            try:
                normalized = re.sub(r'([{,]\s*)([a-zA-Z_]\w*)\s*:', r'\1"\2":', clean_array)
                normalized = _single_to_double_quoted_values(normalized)
                items = json.loads(normalized)
                if isinstance(items, list):
                    results.append((var_name, items))
                continue
            except Exception as e:
                e_fallback = e

            # Третій fallback — посимвольний перетворювач JS -> JSON (див.
            # _js_literal_to_json). Працює з СИРИМ текстом масиву (не з
            # clean_array: той уже пройшов через грубе вирізання //-коментарів).
            try:
                items = json.loads(_js_literal_to_json(array_content))
                if isinstance(items, list):
                    results.append((var_name, items))
                continue
            except Exception as e_js:
                print(f"\n❌ Не вдалося розпарсити масив '{var_name}' у файлі {file_path}.", flush=True)
                print(f"   Строгий парсинг:   {e_strict.msg} (рядок {e_strict.lineno}, колонка {e_strict.colno})", flush=True)
                if isinstance(e_fallback, json.JSONDecodeError):
                    print(f"   Fallback-парсинг:  {e_fallback.msg} (рядок {e_fallback.lineno}, колонка {e_fallback.colno})", flush=True)
                    print(f"   Фрагмент навколо помилки fallback-парсингу:", flush=True)
                    print(f"   ...{_error_snippet(normalized, e_fallback.pos)}...", flush=True)
                else:
                    print(f"   Fallback-парсинг:  {type(e_fallback).__name__}: {e_fallback}", flush=True)
                print(f"   JS-парсер:         {type(e_js).__name__}: {e_js}\n", flush=True)
    return results


# Спільний файл персонажів (характери діалогів — однакові для ВСІХ
# курсів, тепер винесені з кожного окремого "<COURSE>.js" в один
# "characters.js" поруч зі скриптом; index.html теж завантажує його
# окремо і кешує між курсами — див. loadCharactersScript() там).
CHARACTERS_FILE = pathlib.Path('characters.js')

def load_characters_file(file_path=CHARACTERS_FILE):
    """Завантажує CHARACTERS ОДИН РАЗ зі спільного файлу (а не з кожного
    курсу окремо, як було раніше). Якщо файл відсутній — повертає []
    і виводить попередження; генерація діалогів тоді просто відкотиться
    на дефолтний голос ролі з VOICE_MAPPING (той самий фолбек, що й
    завжди був для персонажа, якого не знайдено)."""
    if not file_path.exists():
        print(f"⚠ Спільний файл персонажів '{file_path}' не знайдено — "
              f"аудіо діалогів озвучиться дефолтними голосами ролі "
              f"(VOICE_MAPPING), без персональних edge_tts-голосів.", flush=True)
        return []
    with open(file_path, 'r', encoding='utf-8') as f:
        content = f.read()

    # Кожен запис CHARACTERS посилається на аватарку через
    # CHARACTER_AVATARS.<ключ> (щоб не дублювати важкі base64-рядки по
    # 4 рази на персонажа — одна аватарка на 4 мовні записи). У браузері
    # це звичайна JS-змінна, яка резолвиться сама; для ЦЬОГО парсера
    # (він читає файл як майже-JSON, JS не виконує) таке посилання —
    # непарсибельний токен, через який весь масив CHARACTERS раніше
    # падав ЦІЛКОМ (і генерація діалогів відкочувалась на 0 персонажів).
    # gen_audio.py аватарки не використовує (лише id/lang/edge_tts для
    # підбору голосу) — тож просто прибираємо поле "avatar": ... з
    # тексту перед парсингом, замість того щоб резолвити саме значення.
    content = re.sub(r',?\s*"avatar"\s*:\s*CHARACTER_AVATARS\.\w+', '', content)

    for var_name, items in _parse_js_array_blocks(content, file_path, only_vars=("CHARACTERS",)):
        if var_name == "CHARACTERS":
            return items
    print(f"⚠ У файлі '{file_path}' не знайдено var CHARACTERS.", flush=True)
    return []


# Бази курсів читаються з розбитих файлів data/<COURSE>/ (результат split-course.js, ті самі,
# що завантажує застосунок), а не з монолітного "<COURSE>.js" — на сервері повних баз немає:
#   core.json        — globals (PRIMARY_LANG, AUDIO_CONFIG, CATS, LESSONS, QUIZ, FORMS, …) + order
#   all.json         — усі колекції (VOCAB, DIALOGE, …): основна мова + структура
#   all.<lang>.json  — переклади однією мовою, вирівняні за індексом (null = нічого)
# Склеюємо всі мови назад — так само, як mergeInto() у index.html (MovaCourse). Значення в JSON
# уже «чисті» (split-course.js виконує файл курсу у vm), тож коментарі в AUDIO_CONFIG і людяний
# JS-синтаксис масивів тут більше не заважають.
DATA_ROOT = pathlib.Path('data')

def course_data_dir(course):
    return DATA_ROOT / course

def _merge_lang_side(target, side):
    """Накладає sidecar перекладу на базу НА МІСЦІ (масиви — за індексом)."""
    if side is None or target is None:
        return
    if isinstance(target, list):
        for i in range(min(len(target), len(side))):
            if side[i] is not None and isinstance(target[i], (dict, list)):
                _merge_lang_side(target[i], side[i])
        return
    for k, sv in side.items():
        if isinstance(sv, (dict, list)) and isinstance(target.get(k), (dict, list)):
            _merge_lang_side(target[k], sv)
        else:
            target[k] = sv

def load_course_data(course):
    """Повертає (audio_config, raw_items, primary_lang) курсу з data/<course>/.
    raw_items — усі елементи з id з колекцій all.json і масивів core.globals,
    крім CATS/LESSONS/CHARACTERS; кожен із "_fallback_var" = назва масиву."""
    d = course_data_dir(course)
    with open(d / 'core.json', 'r', encoding='utf-8') as f:
        core = json.load(f)
    with open(d / 'all.json', 'r', encoding='utf-8') as f:
        colls = json.load(f)
    for lang in core.get('langs', {}).get('others', []):
        side_file = d / f'all.{lang}.json'
        if side_file.exists():
            with open(side_file, 'r', encoding='utf-8') as f:
                _merge_lang_side(colls, json.load(f))

    g = core.get('globals', {})
    primary_lang = g.get('PRIMARY_LANG') or 'de'
    config = g.get('AUDIO_CONFIG')
    # Немає або порожній AUDIO_CONFIG — курс НЕ озвучуємо. Раніше тут підставлявся дефолт
    # «усі мови, de 100+080», і застаріла база на сервері (AUDIO_CONFIG = {}) запустила
    # тисячі непотрібних завдань (de 080, en/uk/ru). Краще нічого, ніж зайві години генерації.
    if not isinstance(config, dict) or not config:
        print(f"⚠ Курс '{course}': AUDIO_CONFIG у core.json нема або порожній — курс НЕ озвучую. "
              f"Задайте AUDIO_CONFIG у базі курсу й залийте свіжу data/{course}/.", flush=True)
        config = {}

    # QUIZ, FORMS, SB_CATS, REGIONS, EXAM_SIM лежать у core.globals, решта — в all.json.
    for name, value in g.items():
        if isinstance(value, list) and name not in colls:
            colls[name] = value

    raw_items = []
    for var_name, items in colls.items():
        # CHARACTERS — у спільному characters.js (load_characters_file); CATS/LESSONS не озвучуються.
        if var_name in ("CATS", "LESSONS", "CHARACTERS") or not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict) and "id" in item:
                item["_fallback_var"] = var_name
                raw_items.append(item)

    return config, raw_items, primary_lang

# Мови, які ПОКИ ЩО не озвучуємо в жодному курсі, навіть якщо вони є в AUDIO_CONFIG.
# en — рішення власника 27.12.2026: англійські голоси персонажів ще не вибрано. Коли будуть
# вибрані (characters.js, en_…), прибрати 'en' звідси — англійська згенерується сама.
# Уже згенеровані файли цією мовою лишаються як є. Разово змінити: TTS_SKIP_LANGS='' (через кому).
SKIP_LANGS = {l.strip() for l in os.environ.get('TTS_SKIP_LANGS', 'en').split(',') if l.strip()}

def course_learn_langs(course, primary_lang, audio_config):
    """(learn_langs, forms_lang) курсу з core.json.
    learn_langs — мови, які вивчають і які курс озвучує: PRIMARY_LANG, а за нею PRIMARY_LANG_1
    (курси з двома мовами, напр. SAP: en + de). Обидві звучать голосами персонажів і мають
    караоке; решта мов — переклади.
    forms_lang — мова поля forms (FORMS_LANG; у звичайних курсах її нема — тоді PRIMARY_LANG)."""
    with open(course_data_dir(course) / 'core.json', 'r', encoding='utf-8') as f:
        g = json.load(f).get('globals', {})
    alt = g.get('PRIMARY_LANG_1')
    learn = [primary_lang]
    if alt and alt != primary_lang and alt in audio_config:
        learn.append(alt)
    return learn, (g.get('FORMS_LANG') or primary_lang)

def load_library_say(course):
    """Речення сцен Бібліотеки «де це на малюнку» (поле say у library/<курс>.js, генератор
    tools/library/build-library.js): [(card_id, field, item)]. card_id — item['id'] або перша картка частини,
    field — item['f'] або 'say-<id сцени>' (f мають частини зі спільною карткою й слова інших курсів: у кожного
    речення свій файл). Застосунок (libPlay('say') в index.html) шукає файл <card_id>_say-<сцена>_<мова>_<шв>.mp3.
    Курс без LIBRARY_FILE або файл, що не читається як JSON (анатомія Medizin — свій генератор), — порожньо."""
    try:
        with open(course_data_dir(course) / 'core.json', 'r', encoding='utf-8') as f:
            lf = json.load(f).get('globals', {}).get('LIBRARY_FILE')
    except (OSError, ValueError):
        return []
    if not lf or not pathlib.Path(lf).exists():
        return []
    src = pathlib.Path(lf).read_text(encoding='utf-8')
    try:
        start = src.index('window.LIBRARY = ') + len('window.LIBRARY = ')
        lib = json.loads(src[start:src.rstrip().rindex(';')])
    except ValueError:
        print(f"⚠ [{course}] {lf}: не JSON — речення сцен не озвучую.", flush=True)
        return []
    out = []
    # Жіночі форми карток людей (tools/library/fem.js): <id>_fem_<мова>_<шв>.mp3 — жінка на сцені звучить «die Verkäuferin»
    for card_id, item in (lib.get('fem') or {}).items():
        out.append((card_id, 'fem', item))
    for col in lib.get('collections', []):
        for sc in col.get('items', []):
            for part, item in (sc.get('say') or {}).items():
                ids = (sc.get('parts') or {}).get(part) or []
                if not isinstance(item, dict):
                    continue
                card_id = item.get('id') or (ids[0] if ids else None)
                if card_id:
                    out.append((card_id, item.get('f') or 'say-' + sc['id'], item))
    return out

def _tokenize_like_frontend(text):
    """Токенізація ТОЧНО як wrapWordsForHighlight() в index.html
    (WORD_RE = /[\\p{L}\\p{N}'-]+/gu — літери, цифри, апостроф, ДЕФІС;
    жодної пунктуації, жодних самостійних тире-пауз). Раніше тут був
    наївний re.findall(r"\\S+", ...) (розбиття за пробілами) — і він
    рахував СИСТЕМАТИЧНО БІЛЬШЕ "слів", ніж є насправді: розділові знаки,
    приліплені до слова ("Firma,"), і особливо самостійне тире-паузу
    ("–", U+2013 EN DASH, часто оточене пробілами з обох боків) — усе це
    Edge TTS не озвучує як окреме "слово" і, відповідно, НЕ створює під
    це WordBoundary-подію. М'який поріг допустимості (0.85) раніше
    маскував цю розбіжність, не даючи побачити РЕАЛЬНІ обриви — картка з
    одним тире-паузою й одним обірваним словом посередині виглядала
    так само "майже повною", як картка без жодної проблеми.

    `\\w` у Python (за замовчуванням, без re.ASCII) вже покриває Unicode-
    літери/цифри — еквівалент \\p{L}\\p{N} з невеликою різницею
    (додатково матчить '_', що в природному тексті курсу не трапляється,
    отже не впливає на результат).

    ⚠️ Один нюанс, який регекс сам по собі НЕ покриває: EN DASH ('–',
    U+2013) справді не матчиться (це не '-' символ класу, а інший
    юнікод-символ) — але ЗВИЧАЙНИЙ ASCII-дефіс ('-', U+002D), коли він
    стоїть САМ ПО СОБІ між пробілами як пунктуаційна пауза ("ist -
    diese"), матчиться, бо '-' явно є символом класу [\\w'-]+ — і стає
    ОКРЕМИМ токеном-"словом" з одного символу. Edge TTS такий
    самостійний дефіс так само не озвучує (не створює під нього
    WordBoundary-подію) — тому цей "фантомний" токен систематично
    зсував очікувану кількість на +1 і викликав хибне 'обірвано' на
    картках з таким дефісом (dlg_031/034/039/040_a8 — 'ist -
    diese'/'Lebenslauf - das' і т.п.), попри повністю справний файл.
    Фільтруємо ПІСЛЯ findall: токен лишається, лише якщо після
    видалення дефісів з нього щось лишилось (реальні слова з дефісом,
    внутрішнім чи кінцевим, як 'EDV-' чи 'CO2-Ausstoßes', проходять
    без змін — там після strip('-') лишається текст)."""
    tokens = re.findall(r"[\w'-]+", text, re.UNICODE)
    return [t for t in tokens if t.strip('-')]


def _norm_word(w):
    """Нормалізація слова для ЗМІСТОВНОГО порівняння (не для підрахунку
    токенів — токенізація лишається в _tokenize_like_frontend). Прибирає
    все, крім літер/цифр/апострофа/дефіса, і додатково — це критично —
    ОБРІЗАЄ дефіс НА КРАЯХ слова ('-' на початку чи в кінці), лишаючи
    лише ВНУТРІШНІЙ (з'єднувальний, як у "CO2-Ausstoßes"). Причина:
    в базі трапляється еліптична німецька конструкція "EDV- und
    Sprachkenntnissen" (спільний суфікс для двох слів) — токен "EDV-"
    із дефісом на кінці лишається графічним прийомом, який НЕ
    вимовляється; WordBoundary від Edge TTS для цього слова повертає
    "EDV" (без дефіса). Якщо порівнювати "edv-" з "edv" напряму — вони
    НЕ рівні попри те, що це те саме слово, і раніше саме це давало
    хибне "обірвано" навіть при точному збігу кількості токенів
    (форум-картка forum_008: 28 отримано = 28 очікується, і все одно
    падало)."""
    w = re.sub(r"[^\w'-]", "", w, flags=re.UNICODE)
    w = w.strip("-'")
    return w.lower()


PERCENT_WORDS = {"prozent", "percent", "відсоток", "відсотки", "відсотків", "процент", "процента", "процентов"}


def _looks_truncated(cleaned_text, boundary_words):
    """Перевірка ЦІЛІСНОСТІ потоку Edge TTS — не плутати з перевіркою
    ВИМОВИ (це недосяжно без ASR, і скрипт цього свідомо не робить, див.
    коментар над synthesize_speech).

    Причина, чому це взагалі потрібно: у бібліотеці edge-tts цикл
    "async for received in websocket" у Communicate.__stream() просто
    МОВЧКИ завершується, якщо з'єднання обірветься ДО отримання
    "turn.end" — виняток кидається лише тоді, коли не надійшло ЖОДНОГО
    аудіобайту (NoAudioReceived). compute_content_hash() рахується з
    (текст, голос, швидкість) — жодного з них обрив не змінює, тож без
    цієї перевірки обірваний файл назавжди лишався б у manifest.json як
    "валідний" і ніколи більше не перегенерувався б.

    ⚠️ ДРУГА ІТЕРАЦІЯ цієї перевірки (перша — м'який поріг ratio≥0.85 —
    пропускала втрату ОДНОГО слова ПОСЕРЕДИНІ фрази; друга — "БУДЬ-ЯКА
    розбіжність послідовності = обрив", нуль толерантності) виявилась
    ЗАНАДТО суворою і на РЕАЛЬНИХ даних: живий прогін показав 100%-но
    ВІДТВОРЮВАНІ (не випадкові — однакова розбіжність на кожній з 5
    спроб) "хибні обриви". Причина — Edge TTS сегментує WordBoundary-
    події НЕ завжди 1:1 з наївною токенізацією за пробілами/дефісами:
      • "75 km", "800 Kilometern" (число + одиниця виміру) — Edge інколи
        звітує як МЕНШЕ подій, ніж окремих написаних токенів (об'єднує).
      • Складне слово може навпаки розбитись на БІЛЬШЕ подій, ніж один
        токен (протилежний напрямок).
      • "EDV-" (дефіс на КРАЮ токена, еліптична конструкція) — та сама
        кількість токенів, але дефіс на кінці "з'їдається" при вимові
        (виправлено окремо в _norm_word).

    Тому тепер — НЕ "будь-яка розбіжність = обрив", а ЗМІСТОВНЕ
    порівняння кожного НЕ-збіжного відрізка вирівнювання
    (difflib.SequenceMatcher): якщо ОБ'ЄДНАНИЙ (конкатенований) нормалізо-
    ваний текст очікуваних токенів на цьому відрізку ДОСЛІВНО збігається
    з об'єднаним текстом реально отриманих токенів — це просто ІНША
    сегментація Edge TTS (число+одиниця злилися в одну подію, чи
    навпаки розбились), а НЕ втрата змісту, і не карається. А ось якщо
    об'єднаний текст РІЗНИЙ (тобто слово справді зникло чи спотворилось,
    а не просто інакше розбите на токени) — це вже реальний обрив.

    Це вирішує головну задачу (ловить слово, загублене ПОСЕРЕДИНІ фрази
    — концентрація об'єднаного тексту миттєво покаже нестачу символів),
    залишаючись стійким до легітимних відмінностей сегментації Edge."""
    expected = _tokenize_like_frontend(cleaned_text)
    if not expected:
        return False
    if not boundary_words:
        # Голос без підтримки WordBoundary (рідкість, але буває) —
        # перевірити нічим, не караємо хибним "обірвано".
        return False

    # Edge TTS інколи звітує КІЛЬКА слів однією подією — число разом із
    # сусідами: "50 Prozent", "von 10 Prozent", "als 50 Prozent" (живий
    # прогін 2026-11-28, mq_k7m4_16, zar_009). Без розбиття за пробілами
    # кінець фрази не збігався з текстом і справний файл відкидався як
    # "обірваний" на всіх 3 спробах. Розбиваємо такі події на слова.
    boundary_words = [p for w in boundary_words for p in str(w).split()]

    expected_norm = [_norm_word(w) for w in expected]
    got_norm = [_norm_word(w) for w in boundary_words]

    sm = difflib.SequenceMatcher(None, expected_norm, got_norm, autojunk=False)
    opcodes = sm.get_opcodes()

    # ТРЕТЯ ІТЕРАЦІЯ (2026-11-10): обрив потоку фізично губить лише КІНЕЦЬ
    # аудіо — слова посередині при цьому не зникають. Живий прогін показав
    # стабільні (однакові на кожній спробі) розбіжності ПОСЕРЕДИНІ фрази при
    # повністю збіжному кінці: цитати в одинарних лапках ('Uns ist ...'),
    # номери й дати в листах (AN-2026-057, "30. April", Nr. 2026-1183) —
    # Edge TTS звітує такі місця іншими подіями/формами. Тому: якщо останні
    # слова тексту збіглися з останніми отриманими подіями — це НЕ обрив
    # (на обрив "метадані є, аудіо нема" є окрема перевірка turn.end, на
    # розсинхрон аудіо — _looks_timing_desynced). Розбіжність посередині
    # лише виводимо в лог для діагностики.
    TAIL_WORDS = 2
    last = opcodes[-1] if opcodes else None
    tail_ok = (
        last is not None and last[0] == 'equal'
        and last[2] == len(expected_norm) and last[4] == len(got_norm)
        and (last[2] - last[1]) >= min(TAIL_WORDS, len(expected_norm))
    )
    if tail_ok:
        diffs = [(expected[i1:i2], boundary_words[j1:j2])
                 for tag, i1, i2, j1, j2 in opcodes if tag != 'equal']
        if diffs:
            shown = '; '.join(f"{' '.join(e) or '∅'} → {' '.join(g) or '∅'}" for e, g in diffs[:4])
            print(f"   ℹ️  Кінець фрази збігся, розбіжність лише посередині (не обрив): {shown}", flush=True)
        return False

    for tag, i1, i2, j1, j2 in opcodes:
        if tag == 'equal':
            continue
        # .replace('-', '') — порівнюємо ЗМІСТ, а не запис: дефіс сам по
        # собі ніколи не озвучується (ні внутрішній, як "Buddy-Person"/
        # "E-Mails", ні крайовий — той вже обрізає _norm_word). Якщо Edge
        # TTS розбиває "Buddy-Person" на 2 події ("Buddy"+"Person"), об'єд-
        # наний очікуваний токен лишається "buddy-person", а отриманий —
        # "buddyperson"; без .replace('-', '') рядки НІКОЛИ не збігаються
        # і легітимна інша сегментація хибно карається як "обрив".
        # Слово "відсоток", яке Edge TTS може звітувати окремою подією
        # для символу "%" ("5%" → "5" + "Prozent"), у тексті не записане
        # словом — тож на відрізку розбіжності його не рахуємо.
        expected_joined = ''.join(w for w in expected_norm[i1:i2] if w not in PERCENT_WORDS).replace('-', '')
        got_joined = ''.join(w for w in got_norm[j1:j2] if w not in PERCENT_WORDS).replace('-', '')
        if expected_joined == got_joined and (expected_joined or j2 > j1):
            # Той самий зміст, лише інша сегментація (об'єднання/поділ
            # токенів Edge TTS) — нічого не загублено.
            continue
        return True
    return False


def _looks_timing_desynced(words, audio_duration_sec):
    """Друга, ОКРЕМА перевірка цілісності — ловить інший тип обриву, ніж
    _looks_truncated() вище. Там перевіряється, чи прийшли ВСІ слова
    (кількість + останнє слово збігається з текстом) — це ловить обрив
    самого потоку/тексту. А буває інакше: усі слова прийшли коректно,
    ТЕКСТ повний — але останнє слово в WordBoundary-метаданих отримує
    'end', що суттєво РОЗХОДИТЬСЯ з РЕАЛЬНОЮ тривалістю готового
    mp3-файлу. У застосунку karaoke-підсвітка орієнтується саме на ці
    'end'-мітки — тож слідкування розходиться зі звуком.

    ⚠️ АСИМЕТРИЧНА толерантність — напрями РІЗНІ за небезпечністю:

    1) audio_duration < last_end (аудіо КОРОТШЕ за заявлений таймінг) —
       НЕБЕЗПЕЧНИЙ випадок: WordBoundary-канал (текстові повідомлення)
       і аудіобінарник ідуть ОКРЕМИМИ повідомленнями одного вебсокета, і
       Azure явно встигає надіслати метадані слів РАНІШЕ за відповідний
       аудіобайт — тобто при обриві з'єднання посеред фрази цілком реально
       отримати ПОВНИЙ (чи майже повний) список WordBoundary-подій, які
       заявляють, що фраза триває, скажімо, 9с, — а РЕАЛЬНЕ аудіо обірване
       на 6с. _looks_truncated() це НЕ ловить (кількість/останнє слово в
       метаданих збігаються з текстом!). Тут тримаємо ЖОРСТКИЙ поріг.

    2) audio_duration > last_end (аудіо ДОВШЕ за заявлений таймінг) —
       БЕЗПЕЧНИЙ, ЗВИЧНИЙ випадок: Edge TTS майже завжди додає невелику
       технічну паузу/затухання ПІСЛЯ останнього слова, яка не потрапляє
       у WordBoundary-таймінг. Емпірично (прогін forumsbeitrag,
       de-DE-KatjaNeural/FlorianMultilingualNeural/SeraphinaMultilingualNeural)
       цей "хвіст" стабільно ~0.85-0.9с на звичайних репліках і трохи
       більший (~1.0-1.3с) на дуже коротких (single-word) — причому
       АБСОЛЮТНО ІДЕНТИЧНИЙ на кожній із 5 повторних спроб одного файлу,
       що виключає випадковий мережевий глюк і підтверджує: це штатна
       поведінка рушія, не обрив. У застосунку це виглядає щонайбільше
       як коротка пауза перед кнопкою "Далі" — не як обрив слова
       посередині. Тримаємо тут ЩЕДРИЙ поріг, щоб не відхиляти валідні
       файли пачками.
    """
    if not words or audio_duration_sec is None:
        return False
    last_end = words[-1].get('end')
    if last_end is None:
        return False

    gap = audio_duration_sec - last_end
    if gap < 0:
        # Аудіо коротше за таймінг — потенційний обрив, поріг жорсткий.
        tolerance = max(0.6, 0.05 * audio_duration_sec)
    else:
        # Аудіо довше за таймінг — типова технічна пауза в кінці,
        # поріг щедрий (fixed 2.0с + запас на дуже короткі репліки).
        tolerance = max(2.0, 0.15 * audio_duration_sec)

    return abs(gap) > tolerance


def _stream_reached_turn_end(communicate, max_ssml_bytes=4000):
    """НАЙАВТОРИТЕТНІШИЙ сигнал з усіх трьох перевірок у цьому файлі —
    не евристика (кількість слів/тривалість), а власне підтвердження
    ПРОТОКОЛУ Azure, що потік дійсно завершився штатно.

    Чому попередні дві перевірки (_looks_truncated/_looks_timing_desynced)
    можуть пропустити обрив: WordBoundary-метадані (текстові повідомлення
    вебсокета) і аудіобайти (бінарні повідомлення того ж вебсокета) — це
    ДВА ОКРЕМІ потоки повідомлень в одному з'єднанні. Судячи з усього,
    Azure встигає надіслати метадані слів РАНІШЕ за відповідний
    аудіобайт — тобто при обриві з'єднання посеред фрази цілком реально
    отримати ПОВНИЙ список WordBoundary-подій (усі слова, останнє слово
    збігається з текстом, кінцевий таймінг виглядає правдоподібно), а
    РЕАЛЬНЕ аудіо при цьому обірване. Обидві попередні перевірки в такому
    разі мовчки проходять.

    edge-tts (Communicate.__stream(), приватний метод) сам знає точний
    момент завершення — сервер надсилає окреме службове повідомлення
    "Path:turn.end", і ЛИШЕ в цій гілці викликається self.__compensate_offset(),
    яка переносить communicate.state['chunk_audio_bytes'] у
    ['cumulative_audio_bytes']. Ніде більше в бібліотеці ці поля не
    зачіпаються. Тобто ПІСЛЯ .save():
      - якщо turn.end дійшов -> cumulative_audio_bytes > 0 (за умови, що
        аудіо взагалі було — інакше .save() впав би сам з NoAudioReceived)
      - якщо НЕ дійшов (з'єднання обірвалось РАНІШЕ) -> cumulative_audio_bytes
        лишається 0, попри те що якісь байти аудіо й слова могли прийти

    Публічного API для цього прапорця в edge-tts нема — читаємо
    напряму з communicate.state (звичайний dict, не name-mangled метод,
    тому значно безпечніше за монкіпатч самого __stream()). Це той
    самий принцип, про який згадувалось: "відповідь сервера, яка
    підтверджує успіх" — тут вона в буквальному сенсі є.

    max_ssml_bytes: ця перевірка коректна лише коли текст поміщається в
    ОДИН SSML-чанк (бібліотека ділить текст на шматки по 4096 байт —
    Communicate.__init__, split_text_by_byte_length). У нашому випадку
    (окремі речення Forumsbeitrag/Dialogue/Vocab, максимум кілька сотень
    символів) це завжди один чанк, але про всяк випадок явно перевіряємо
    довжину SSML-тексту (не мовою символів, байтами — кирилиця/умлаути
    важать більше за ASCII).

    Повертає True (turn.end підтверджено), False (НЕ підтверджено —
    обрив) або None (текст надто довгий, кілька SSML-чанків — надійно
    перевірити не можемо, викликач тоді просто пропускає цю перевірку,
    не блокуючи файл через неї)."""
    partial_text = communicate.state.get('partial_text', b'')
    text_bytes = len(partial_text) if isinstance(partial_text, bytes) \
        else len(str(partial_text).encode('utf-8'))
    if text_bytes > max_ssml_bytes:
        return None
    return communicate.state.get('cumulative_audio_bytes', 0) > 0


async def synthesize_speech(text, voice, rate_str, output_path, want_timing=False, trim=False):
    """Генерація аудіо через Edge TTS — з ТРЬОМА незалежними рівнями
    перевірки цілісності (кожен ловить свій клас обриву з'єднання,
    жоден не є надлишковим):

    1. _stream_reached_turn_end() — НАЙАВТОРИТЕТНІША: власне підтвердження
       протоколу Azure (службове повідомлення "turn.end"), а не здогад за
       даними. Ловить обрив ПІСЛЯ того, як усі WordBoundary-метадані вже
       встигли дійти, але АУДІО — ні (метадані й аудіобайти йдуть
       окремими повідомленнями того самого вебсокета).
    2. _looks_truncated() — кількість WordBoundary-подій і останнє слово
       звірені з текстом. Ловить обрив ДО того, як усі метадані встигли
       дійти (класичний "потік урвався за кілька слів до кінця").
    3. _looks_timing_desynced() — 'end'-мітка останнього слова звірена з
       РЕАЛЬНОЮ тривалістю готового mp3 (через mutagen). Ловить розсинхрон
       в ОБИДВА боки: аудіо триває довше за таймінг (untracked хвіст) АБО
       таймінг заявляє довшу тривалість, ніж є в аудіо насправді.

    WordBoundary-події (позиція+тривалість/текст КОЖНОГО слова в
    аудіопотоці) запитуються ЗАВЖДИ, незалежно від want_timing — не лише
    заради karaoke-таймінгу (той самий принцип, що Read Aloud у браузері
    Edge), а й тому, що це необхідний вхід для перевірок 2 і 3 вище. За
    замовчуванням бібліотека віддає лише SentenceBoundary — потрібно явно
    попросити boundary="WordBoundary".

    want_timing=True — .words.json зберігається як сайдкар-файл поруч з
    аудіо (для karaoke-підсвітки в застосунку): список [{word, start,
    end}], start/end — у СЕКУНДАХ (offset/duration від Edge TTS приходять
    у тіках по 100 наносекунд — TICKS_PER_SECOND=10_000_000 — ділимо на 1e7).
    want_timing=False — ті самі WordBoundary-події отримуємо й перевіряємо,
    але .words.json НЕ пишемо (категорії поза CATEGORIES_WITH_TIMING його
    не потребують) — невеликий додатковий трафік метаданих ціною захисту
    від тихого обриву того самого файлу.

    Обірваний синтез (будь-яка з трьох перевірок) кидає RuntimeError —
    це ПОТРАПЛЯЄ в уже наявний retry-цикл worker_task (видаляє частковий
    файл, повторює спробу з експоненційною паузою), тож жодних змін у
    worker_task не знадобилось.

    Порожній words.json (для дуже коротких текстів/голосів без підтримки
    boundary) — не помилка: фронтенд просто не підсвічує в такому випадку.
    """
    if not edge_tts:
        raise RuntimeError("Пакет 'edge-tts' не встановлено.")
    rate_val = int(rate_str)
    sign = "+" if rate_val >= 100 else "-"
    diff = abs(rate_val - 100)
    edge_rate = f"{sign}{diff}%"

    communicate = edge_tts.Communicate(text, voice, rate=edge_rate, boundary="WordBoundary")
    # save() з metadata_fname пише JSONL (по одному WordBoundary-об'єкту на
    # рядок) — це вбудований, вже перевірений шлях бібліотеки, безпечніший
    # за ручний обхід communicate.stream(). Тимчасовий файл видаляємо після
    # того, як переклали дані у власний компактний .words.json (чи просто
    # звірили на цілісність, якщо want_timing=False).
    raw_meta_path = pathlib.Path(str(output_path) + '.meta.jsonl')
    await communicate.save(str(output_path), str(raw_meta_path))

    # ПЕРША й найавторитетніша перевірка — власне підтвердження протоколу
    # Azure (turn.end), а не здогад за словами/тривалістю. Див. докладний
    # коментар біля _stream_reached_turn_end() вище: САМЕ ЦЕЙ клас обриву
    # (метадані слів дійшли повністю, а аудіобінарник — ні, бо це різні
    # повідомлення того самого вебсокета) попередні дві перевірки не
    # ловлять взагалі, тож ставимо цю проверку ПЕРШОЮ, до будь-якого
    # аналізу самих words.
    turn_end_ok = _stream_reached_turn_end(communicate)
    if turn_end_ok is False:
        raw_meta_path.unlink(missing_ok=True)
        raise RuntimeError(
            "Потік Edge TTS не дійшов до turn.end (сервер НЕ підтвердив "
            "завершення фрази) — файл, судячи з усього, обірваний "
            "(можливо, вже ПІСЛЯ того, як усі WordBoundary-метадані "
            "встигли прийти) і не буде збережений."
        )

    words = []
    if raw_meta_path.exists():
        try:
            with open(raw_meta_path, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        meta = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if meta.get('type') != 'WordBoundary':
                        continue
                    # Подія без жодної літери/цифри (самостійний "-", "%",
                    # "%-" тощо). Edge TTS інколи звітує такий шматок окремою
                    # WordBoundary-подією — напр. "5%-Hürde" дає 3 події
                    # замість 2, і _looks_truncated() хибно бачив "обрив"
                    # (LiD lid_121/123/127). Токенізатор фронтенду такий
                    # шматок теж не вважає словом, тож у таймінгу він лише
                    # заважав би вирівнюванню підсвітки.
                    if not _norm_word(meta.get('text', '')):
                        continue
                    words.append({
                        'word':  meta['text'],
                        'start': round(meta['offset'] / 10_000_000, 3),
                        'end':   round((meta['offset'] + meta['duration']) / 10_000_000, 3),
                    })
        finally:
            raw_meta_path.unlink(missing_ok=True)

    if _looks_truncated(text, [w['word'] for w in words]):
        expected_n = len(_tokenize_like_frontend(text))
        raise RuntimeError(
            f"Обірваний потік Edge TTS: отримано {len(words)} слів-подій, "
            f"текст очікує {expected_n} — файл, судячи з усього, "
            f"обрізаний і не буде збережений."
        )

    if want_timing:
        # Друга перевірка — вже ПІСЛЯ того, як текст визнано повним
        # (_looks_truncated вище пройшла). Тут ловимо інший випадок:
        # текст і аудіо повні, але останнє слово в таймінгу закінчується
        # суттєво РАНІШЕ за фактичний кінець mp3-файлу (розсинхрон
        # WordBoundary-метаданих і аудіопотоку на довших фразах — див.
        # _looks_timing_desynced() вище). Читаємо реальну тривалість
        # готового mp3 через mutagen (без ffmpeg).
        #
        # Якщо mutagen не встановлено (MP3 is None) — перевірку тихо
        # пропускаємо: краще згенерувати без цієї гарантії, ніж впасти
        # через відсутню опціональну залежність.
        if MP3 is not None and words:
            try:
                audio_duration = MP3(str(output_path)).info.length
            except Exception:
                # Пошкоджений/нечитаний mp3 — це само по собі підозріло
                # (файл щойно записаний тим самим Edge TTS), тож теж
                # трактуємо як обрив і йдемо на retry.
                raise RuntimeError(
                    "Не вдалося прочитати тривалість щойно згенерованого "
                    "mp3 (mutagen) — файл, судячи з усього, пошкоджений "
                    "і не буде збережений."
                )
            if _looks_timing_desynced(words, audio_duration):
                raise RuntimeError(
                    f"Розсинхрон таймінгу: останнє слово закінчується на "
                    f"{words[-1]['end']:.2f}с, а аудіофайл триває "
                    f"{audio_duration:.2f}с — підсвітка в застосунку "
                    f"зупинилася б раніше за звук, файл не буде збережений."
                )

    # Обрізання тиші — ПІСЛЯ всіх перевірок цілісності (вони звіряють таймінг
    # з ОРИГІНАЛЬНИМ файлом). Таймінг слів зсуваємо на вирізаний початок.
    if trim:
        shift = trim_mp3_silence(output_path)
        if shift:
            for w in words:
                w['start'] = round(max(0.0, w['start'] - shift), 3)
                w['end'] = round(max(0.0, w['end'] - shift), 3)

    if want_timing:
        timing_path = pathlib.Path(str(output_path)).with_suffix('.words.json')
        with open(timing_path, 'w', encoding='utf-8') as f:
            json.dump(words, f, ensure_ascii=False)


def git_commit_and_push(count):
    """Комітить+пушить поточний stage (якщо є що), і В БУДЬ-ЯКОМУ РАЗІ
    намагається допушити будь-які МІСЦЕВІ коміти, що ще не в origin —
    напр. якщо попередній виклик закомітив, а push тоді не пройшов: без
    цього такий "застряглий" коміт ніколи більше не пушився б і губився
    б разом з ефемерним runner'ом по завершенню джоби. Падає (raise) при
    остаточній невдачі — щоб зіпсований прогон одразу було видно як ❌ в
    GitHub Actions, а не тихо втрачати дані щоразу.
    """
    subprocess.run(["git", "add", "audio/"], check=True, timeout=GIT_TIMEOUT)
    status = subprocess.run(["git", "diff", "--staged", "--quiet"], timeout=GIT_TIMEOUT)
    if status.returncode != 0:
        msg = f"🎙 TTS Audio Update: +{count} files [skip ci]"
        subprocess.run(["git", "commit", "-m", msg], check=True, timeout=GIT_TIMEOUT)
        print(f"--- [Git Bot] Закомічено пачку з {count} файлів ---", flush=True)

    # Незалежно від того, чи саме ЦЕЙ виклик щось закомітив — допушуємо
    # будь-які локальні коміти, яких ще нема в origin (напр. лишились
    # непушнутими з попереднього виклику, де commit пройшов, а push — ні).
    ahead = subprocess.run(
        ["git", "rev-list", "@{u}..HEAD", "--count"],
        capture_output=True, text=True, timeout=GIT_TIMEOUT
    )
    if ahead.returncode == 0 and ahead.stdout.strip() not in ("", "0"):
        push_result = subprocess.run(["git", "push"], timeout=GIT_TIMEOUT)
        if push_result.returncode != 0:
            print("--- [Git Bot] Push відхилено, пробуємо pull --rebase і повторити ---", flush=True)
            subprocess.run(["git", "pull", "--rebase"], check=True, timeout=GIT_TIMEOUT)
            subprocess.run(["git", "push"], check=True, timeout=GIT_TIMEOUT)
        print("--- [Git Bot] Запушено ---", flush=True)

# ── Cloudflare R2 (TTS_STORAGE = r2 | both) ─────────────────────
# Заливаємо лише файли ПОТОЧНОЇ пачки (список шляхів, --files-from-raw + --no-traverse), а не
# всю теку audio/: у бакеті сотні тисяч об'єктів, і перебирати їх на кожну пачку з 20 файлів
# було б повільно. Порядок — спершу mp3/.words.json, потім маніфести: маніфест ніколи не
# посилається на файл, якого ще немає в R2. Списки очищаються лише після успішної заливки —
# невдала спроба повториться з наступною пачкою або у фінальному збереженні.
_R2_PENDING_FILES = set()       # шляхи відносно AUDIO_ROOT (mp3 і .words.json)
_R2_PENDING_DELETES = set()     # шляхи відносно AUDIO_ROOT — видалити з R2 (prune_removed_vocab_fields)
_R2_PENDING_MANIFESTS = set()   # шляхи відносно AUDIO_ROOT (manifest.json шардів, index.json)

def _audio_rel(path):
    return pathlib.Path(path).relative_to(AUDIO_ROOT).as_posix()

def r2_mark_generated(file_path):
    """Запам'ятовує щойно згенерований mp3 (і його .words.json, якщо є) для заливки в R2."""
    if STORAGE == 'git':
        return
    p = pathlib.Path(file_path)
    for f in (p, p.with_suffix('.words.json')):
        if f.exists():
            _R2_PENDING_FILES.add(_audio_rel(f))

def r2_mark_manifests(course, mkey):
    if STORAGE == 'git':
        return
    _, lang, rate, _ = split_mkey(mkey)
    for f in (shard_path(course, lang, rate), index_path(course)):
        if f.exists():
            _R2_PENDING_MANIFESTS.add(_audio_rel(f))

def _r2_timeout_for(n):
    """Час на одну заливку/видалення: TTS_R2_TIMEOUT вистачає на пачку з 20 файлів, а для
    тисяч файлів (копії варіантів голосів, масове прибирання) — ~0,1 с на файл зверху."""
    return max(R2_TIMEOUT, 60 + 0.1 * n)

def _rclone_copy_list(rel_paths, cache_control):
    if not rel_paths:
        return
    import tempfile
    with tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False, encoding='utf-8') as f:
        f.write('\n'.join(sorted(rel_paths)) + '\n')
        list_file = f.name
    try:
        subprocess.run([
            "rclone", "copy", str(AUDIO_ROOT), R2_DEST,
            "--files-from-raw", list_file, "--no-traverse", "--checksum",
            "--transfers", "32" if len(rel_paths) > 200 else "8",
            "--retries", "3", "--low-level-retries", "10",
            "--header-upload", f"Cache-Control: {cache_control}",
        ], check=True, timeout=_r2_timeout_for(len(rel_paths)))
    finally:
        os.unlink(list_file)

def _rclone_delete_list(rel_paths):
    if not rel_paths:
        return
    import tempfile
    with tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False, encoding='utf-8') as f:
        f.write('\n'.join(sorted(rel_paths)) + '\n')
        list_file = f.name
    try:
        subprocess.run([
            "rclone", "delete", R2_DEST,
            "--files-from-raw", list_file, "--no-traverse",
            "--checkers", "32" if len(rel_paths) > 200 else "8",
            "--retries", "3", "--low-level-retries", "10",
        ], check=True, timeout=_r2_timeout_for(len(rel_paths)))
    finally:
        os.unlink(list_file)

def r2_upload_pending():
    files, manifests, deletes = set(_R2_PENDING_FILES), set(_R2_PENDING_MANIFESTS), set(_R2_PENDING_DELETES)
    if not files and not manifests and not deletes:
        return
    _rclone_copy_list(files, "public, max-age=600")
    _rclone_copy_list(manifests, "no-cache")
    # Видалення — ПІСЛЯ маніфестів: клієнт спершу перестає посилатись на файл, і лише
    # тоді файл зникає (а не навпаки — тоді був би 404 на ще «живий» запис манифесту).
    _rclone_delete_list(deletes)
    _R2_PENDING_FILES.difference_update(files)
    _R2_PENDING_MANIFESTS.difference_update(manifests)
    _R2_PENDING_DELETES.difference_update(deletes)
    print(f"--- [R2] Залито {len(files)} аудіофайлів і {len(manifests)} маніфестів"
          f"{f', видалено {len(deletes)} файлів' if deletes else ''} ---", flush=True)

# ── Прибирання аудіо полів, яких у картці VOCAB більше немає ─────
# Приклад: у A1 short замінили малюнком (поле pic) — short зник з картки, а його mp3
# лишились би в сховищі й у манифесті назавжди. Тут прибираємо запис манифесту й файли
# (mp3 + .words.json) для term/short/def/forms, яких у картці вже немає (або немає
# цією мовою). Лише для карток, що Є в базі: видалені цілі картки не чіпаємо — так
# вужче й безпечніше. Запобіжники:
#   • мова враховується, лише якщо в курсі є хоч одна картка з текстом цією мовою в
#     цьому полі (якщо мовний файл data/ не завантажився — нічого не видаляємо);
#   • більше TTS_PRUNE_MAX (типово 300) видалень на курс — зупиняємось без видалення
#     (схоже на зіпсовану базу; свідомо велике прибирання — підняти ліміт);
#   • TTS_PRUNE=0 — вимкнути прибирання взагалі.
PRUNE_ENABLED = os.environ.get('TTS_PRUNE', '1') != '0'
PRUNE_MAX = int(os.environ.get('TTS_PRUNE_MAX', '300'))
PRUNE_FIELDS = ("term", "short", "def", "def2", "def3", "def4", "def5", "def6", "def7", "def8")
_NON_VOCAB_PREFIXES = ("sbs_", "forum_", "story_", "email_", "brief_", "dlg_")
_PRUNED_TOTAL = 0

def _is_vocab_item(item):
    item_id = item.get("id") or ""
    return (item.get("_fallback_var") != "QUIZ" and isinstance(item.get("term"), dict)
            and not item_id.startswith(_NON_VOCAB_PREFIXES))

def prune_removed_vocab_fields(course, raw_items, primary_lang):
    """Повертає кількість прибраних записів манифесту."""
    global _PRUNED_TOTAL
    if not PRUNE_ENABLED:
        return 0
    store = STORES[course]
    vocab = [it for it in raw_items if _is_vocab_item(it)]
    langs_with_text = {f: {l for it in vocab if isinstance(it.get(f), dict)
                           for l, txt in it[f].items() if isinstance(txt, str) and txt.strip()}
                       for f in PRUNE_FIELDS}
    has_forms = any(isinstance(it.get("forms"), dict) and it["forms"].get("v") for it in vocab)
    victims = []
    for it in vocab:
        item_id = it["id"]
        cat_lower = item_id.split('_')[0].lower()
        for (lang, rate), shard in store.shards.items():
            for field in PRUNE_FIELDS + ("forms",):
                if f"{cat_lower}/{item_id}_{field}" not in shard:
                    continue
                if field == "forms":
                    fv = it.get("forms").get("v") if isinstance(it.get("forms"), dict) else None
                    gone = has_forms and not (isinstance(fv, list) and any(isinstance(x, str) and x.strip() for x in fv))
                else:
                    txt = it.get(field, {}).get(lang) if isinstance(it.get(field), dict) else None
                    gone = lang in langs_with_text[field] and not (isinstance(txt, str) and txt.strip())
                if gone:
                    victims.append((item_id, cat_lower, field, lang, rate))
    if not victims:
        return 0
    if len(victims) > PRUNE_MAX:
        print(f"⚠ [{course}] Прибирання аудіо: {len(victims)} записів без поля в картці — більше "
              f"за ліміт TTS_PRUNE_MAX={PRUNE_MAX}. Нічого не видалено (перевірте базу або підніміть ліміт).", flush=True)
        return 0
    audio_base = AUDIO_ROOT / course
    for item_id, cat_lower, field, lang, rate in victims:
        mkey = f"{course}/{lang}/{rate}/{cat_lower}/{item_id}_{field}_{lang}_{rate}"
        if not store.remove(mkey):
            continue
        r2_mark_manifests(course, mkey)
        mp3 = audio_base / lang / rate / cat_lower / f"{item_id}_{field}_{lang}_{rate}.mp3"
        for f in (mp3, mp3.with_suffix('.words.json')):
            if STORAGE != 'git':
                _R2_PENDING_DELETES.add(_audio_rel(f))
            if f.exists():
                f.unlink()   # git/both: видалення потрапить у коміт через git add audio/
    _PRUNED_TOTAL += len(victims)
    by_field = {}
    for v in victims:
        by_field[v[2]] = by_field.get(v[2], 0) + 1
    print(f"🧹 [{course}] Прибрано аудіо полів, яких більше немає в картках: {len(victims)} "
          f"({', '.join(f'{k}: {n}' for k, n in sorted(by_field.items()))}).", flush=True)
    return len(victims)

# ── Перехід зі старої схеми варіантів (див. VOICES_COURSES) ──
# _VOICE_COPIES — звичайні файли, які можна взяти з готового варіанта того самого персонажа
#   (той самий текст і голос → той самий хеш), замість нового синтезу.
# _VARIANT_PLAIN — для кожного курсу: mkey варіанта → (mkey звичайного файлу, очікуване значення)
#   для варіантів, що відповідають поточному spk. Варіант прибирається, коли звичайний файл
#   у маніфесті вже має очікуване значення; варіанти, яких тут нема (spk змінився, поле зникло,
#   голоси вимкнено), — зайві одразу.
_VOICE_COPIES = []
_VARIANT_PLAIN = {}

def _variant_mkey(course, lang, rate, cat_lower, item_id, field, suffix):
    return f"{course}/{lang}/{rate}/{cat_lower}/{item_id}_{field}{VOICE_VARIANT_SEP}{suffix}_{lang}_{rate}"

def voice_plain_task(task, manifest_data, suffix, expected_value):
    """Задача на звичайний файл поля, яке читає персонаж suffix. Якщо в маніфесті є варіант
    цього персонажа з тим самим значенням — замість синтезу ставить копіювання й повертає None;
    інакше повертає задачу без змін. Також реєструє пару варіант → звичайний файл."""
    course, lang, rate = task["course"], task["lang"], task["rate"]
    vkey = _variant_mkey(course, lang, rate, task["cat_lower"], task["id"], task["sub"], suffix)
    _VARIANT_PLAIN.setdefault(course, {})[vkey] = (task["mkey"], expected_value)
    if manifest_data.get(vkey) != expected_value:
        return task
    folder = f"{course}/{lang}/{rate}/{task['cat_lower']}"
    _VOICE_COPIES.append({
        "course": course,
        "mkey": task["mkey"],
        "value": expected_value,
        "src_rel": f"{folder}/{task['id']}_{task['sub']}{VOICE_VARIANT_SEP}{suffix}_{lang}_{rate}.mp3",
        "dst_rel": f"{folder}/{task['filename']}",
        "timing": bool(task.get("want_timing")),
        "task": task,
    })
    return None

def register_voice_plain(course, lang, rate, cat_lower, item_id, field, suffix, plain_mkey, expected_value):
    """Реєструє пару варіант → звичайний файл для поля, яке вже актуальне (задачі немає)."""
    vkey = _variant_mkey(course, lang, rate, cat_lower, item_id, field, suffix)
    _VARIANT_PLAIN.setdefault(course, {})[vkey] = (plain_mkey, expected_value)

def _rclone_download_list(rel_paths):
    """Стягує з R2 файли (шляхи відносно AUDIO_ROOT) у локальну AUDIO_ROOT. Відсутні файли
    не валять прогін: такі копії підуть на звичайний синтез (run_voice_copies).
    False — не вклалося в час (тоді недокачане не синтезуємо, а відкладаємо)."""
    if not rel_paths:
        return True
    import tempfile
    with tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False, encoding='utf-8') as f:
        f.write('\n'.join(sorted(rel_paths)) + '\n')
        list_file = f.name
    try:
        subprocess.run([
            "rclone", "copy", R2_DEST, str(AUDIO_ROOT),
            "--files-from-raw", list_file, "--no-traverse",
            "--transfers", "32", "--retries", "3", "--low-level-retries", "10",
        ], check=False, timeout=max(R2_TIMEOUT, 3600))
        return True
    except subprocess.TimeoutExpired:
        print("⚠ [Голоси] Стягування варіантів з R2 не вклалося в час — недокачані копії "
              "відкладено до наступного прогону (без синтезу).", flush=True)
        return False
    finally:
        os.unlink(list_file)

def run_voice_copies():
    """Копіює готові варіанти голосами персонажів під звичайні назви (без синтезу).
    Повертає задачі на синтез для тих копій, джерела яких не знайшлося."""
    if not _VOICE_COPIES:
        return []
    import shutil
    if STORAGE != 'git':
        srcs = set()
        for c in _VOICE_COPIES:
            srcs.add(c["src_rel"])
            if c["timing"]:
                srcs.add(c["src_rel"][:-4] + ".words.json")
        print(f"— [Голоси] Стягую з R2 {len(srcs)} файлів готових варіантів для копіювання...", flush=True)
        downloaded = _rclone_download_list(srcs)
    else:
        downloaded = True
    copied, fallback, deferred = 0, [], 0
    for c in _VOICE_COPIES:
        src, dst = AUDIO_ROOT / c["src_rel"], AUDIO_ROOT / c["dst_rel"]
        src_words = src.with_suffix('.words.json')
        if not src.exists() or (c["timing"] and not src_words.exists()):
            if downloaded:
                fallback.append(c["task"])
            else:
                deferred += 1
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        dst_words = dst.with_suffix('.words.json')
        if src_words.exists():
            shutil.copyfile(src_words, dst_words)
        elif dst_words.exists():
            dst_words.unlink()
        write_to_manifest_file(c["course"], c["mkey"], c["value"])
        r2_mark_generated(dst)
        copied += 1
    _VOICE_COPIES.clear()
    print(f"— [Голоси] Скопійовано з готових варіантів: {copied}"
          f"{f'; на синтез (джерела нема): {len(fallback)}' if fallback else ''}"
          f"{f'; відкладено до наступного прогону: {deferred}' if deferred else ''}.", flush=True)
    return fallback

# Ключ варіанта голосом персонажа в шарді: "<cat>/<id>_<поле>-<персонаж>".
_VOICE_VARIANT_RE = re.compile(r'^([^/]+)/(.+?)_(term|short|def\d?|forms)' + re.escape(VOICE_VARIANT_SEP) + r'([a-z]+_[a-z0-9]+)$')

def prune_stale_voice_variants(course, raw_items):
    """Прибирає варіанти голосами персонажів (стара схема, див. VOICES_COURSES):
    • відповідає поточному spk — лише коли звичайний файл уже актуальний (той самий голос
      персонажа): тоді варіант — просто дубль, ліміту немає, бо заміна вже на місці;
    • не відповідає (spk змінився, поле зникло, голоси вимкнено) — зайвий одразу, у межах
      TTS_PRUNE_MAX, як prune_removed_vocab_fields.
    Лише для карток, що Є в базі."""
    global _PRUNED_TOTAL
    if not PRUNE_ENABLED:
        return 0
    store = STORES[course]
    plain = _VARIANT_PLAIN.get(course, {})
    ids = {it.get("id") for it in raw_items if _is_vocab_item(it)}
    dupes, stale = [], []
    for (lang, rate), shard in store.shards.items():
        for key in list(shard):
            m = _VOICE_VARIANT_RE.match(key)
            if not m or m.group(2) not in ids:
                continue
            mkey = f"{course}/{lang}/{rate}/{key}_{lang}_{rate}"
            pair = plain.get(mkey)
            if pair is None:
                stale.append((mkey, lang, rate, key))
            elif store.get(pair[0]) == pair[1]:
                dupes.append((mkey, lang, rate, key))
    if len(stale) > PRUNE_MAX:
        print(f"⚠ [{course}] Голоси персонажів: {len(stale)} варіантів не відповідають spk — більше за ліміт "
              f"TTS_PRUNE_MAX={PRUNE_MAX}. Їх не видалено (перевірте TTS_VOICES_COURSES/spk або підніміть ліміт).", flush=True)
        stale = []
    victims = dupes + stale
    if not victims:
        return 0
    audio_base = AUDIO_ROOT / course
    removed = 0
    for mkey, lang, rate, key in victims:
        if not store.remove(mkey):
            continue
        removed += 1
        r2_mark_manifests(course, mkey)
        cat_lower, name = key.split('/', 1)
        mp3 = audio_base / lang / rate / cat_lower / f"{name}_{lang}_{rate}.mp3"
        for f in (mp3, mp3.with_suffix('.words.json')):
            if STORAGE != 'git':
                _R2_PENDING_DELETES.add(_audio_rel(f))
            if f.exists():
                f.unlink()
    _PRUNED_TOTAL += removed
    print(f"🧹 [{course}] Прибрано варіантів голосами персонажів: {removed} "
          f"(дублі звичайних файлів: {len(dupes)}, не за spk: {len(stale)}).", flush=True)
    return removed

_PRUNE_JOBS = []   # (course, raw_items) — prune_stale_voice_variants після копіювання й наприкінці

def run_variant_prunes():
    for course, raw_items in _PRUNE_JOBS:
        prune_stale_voice_variants(course, raw_items)

# ── Прибирання «мертвих» файлів у R2 ────────────────────────────
# Після змін баз у бакеті лишаються mp3/.words.json, на які вже не посилається жоден
# маніфест (видалені картки, змінені id, поля, що зникли до появи prune...). Застосунок
# грає лише те, що є в маніфесті, тож такі файли — просто мертвий вантаж.
# TTS_ORPHANS: '' — вимкнено (типово), 'report' — лише показати, 'delete' — видалити.
# Запускається в САМОМУ КІНЦІ прогону, коли все згенероване й маніфести вже залито.
# Запобіжники (видалення з R2 не відкотиш):
#   • курс перевіряємо, лише якщо його маніфести завантажились у цьому прогоні;
#   • видаляємо лише mp3 і .words.json у теках <мова>/<швидкість>/<категорія>/;
#   • .words.json не чіпаємо, якщо його mp3 ще живий (навіть без "+t");
#   • ціла тека <мова>/<швидкість> без маніфесту (або з нечитаним маніфестом) — лише
#     у звіті: так виглядає і свідомо прибрана швидкість, і збій завантаження маніфесту;
#   • якщо «зайвих» більше за TTS_ORPHANS_MAX_SHARE (типово 30 %) файлів курсу —
#     курс пропускаємо без видалення (схоже на зіпсований маніфест);
#   • теки курсів, яких немає в COURSES, — лише у звіті.
ORPHANS_MODE = os.environ.get('TTS_ORPHANS', '').strip().lower()
ORPHANS_MAX_SHARE = float(os.environ.get('TTS_ORPHANS_MAX_SHARE', '0.3'))
ORPHANS_LIST_TIMEOUT = float(os.environ.get('TTS_ORPHANS_LIST_TIMEOUT', '900'))

def _rclone_lsf(remote, *extra):
    out = subprocess.run(["rclone", "lsf", remote, "--fast-list", *extra],
                         check=True, timeout=ORPHANS_LIST_TIMEOUT, capture_output=True, text=True)
    return [l.strip() for l in out.stdout.splitlines() if l.strip()]

def find_orphans(store, listing):
    """Розбирає список файлів курсу в R2 (шляхи відносно теки курсу).
    Повертає (orphans, skipped_dirs, counted): orphans — шляхи до видалення;
    skipped_dirs — {"lang/rate": к-сть файлів} для тек без прочитаного маніфесту;
    counted — скільки аудіофайлів курсу взагалі перевірено."""
    live_mp3 = set()
    live_words = set()
    for (lang, rate), shard in store.shards.items():
        for short_key, value in shard.items():
            cat, name = short_key.split('/', 1)
            base = f"{lang}/{rate}/{cat}/{name}_{lang}_{rate}"
            live_mp3.add(base + '.mp3')
            live_words.add(base + '.words.json')   # див. запобіжник про .words.json вище
    orphans, skipped_dirs, counted = [], {}, 0
    for p in listing:
        if not (p.endswith('.mp3') or p.endswith('.words.json')):
            continue                       # manifest.json, index.json тощо
        parts = p.split('/')
        if len(parts) != 4:
            continue                       # незвична структура — не чіпаємо
        key = (parts[0], parts[1])
        if key not in store.shards or key in store.bad_shards:
            d = f"{parts[0]}/{parts[1]}"
            skipped_dirs[d] = skipped_dirs.get(d, 0) + 1
            continue
        counted += 1
        live = live_mp3 if p.endswith('.mp3') else live_words
        if p not in live:
            orphans.append(p)
    return orphans, skipped_dirs, counted

def r2_cleanup_orphans():
    if ORPHANS_MODE not in ('report', 'delete') or STORAGE not in ('r2', 'both'):
        return
    delete = ORPHANS_MODE == 'delete'
    print(f"— [R2] Пошук файлів, яких немає в маніфестах ({'видалення' if delete else 'лише звіт'}) ...", flush=True)
    try:
        top = {d.rstrip('/') for d in _rclone_lsf(R2_DEST, "--dirs-only")}
    except Exception as e:
        print(f"⚠️  [R2] Не вдалося отримати список тек ({e}) — перевірку пропущено.", flush=True)
        return
    unknown = sorted(top - set(COURSES))
    if unknown:
        print(f"   Теки курсів, яких немає в COURSES (не чіпаю): {', '.join(unknown)}", flush=True)
    total_found = total_deleted = 0
    for course in COURSES:
        store = STORES.get(course)
        if course not in top:
            continue
        if store is None or not store.shards:
            print(f"   [{course}] маніфести в цьому прогоні не завантажено — пропущено.", flush=True)
            continue
        try:
            listing = _rclone_lsf(f"{R2_DEST}/{course}", "-R", "--files-only")
        except Exception as e:
            print(f"⚠️  [{course}] Не вдалося отримати список файлів ({e}) — пропущено.", flush=True)
            continue
        orphans, skipped_dirs, counted = find_orphans(store, listing)
        for d, n in sorted(skipped_dirs.items()):
            print(f"   [{course}] тека {d}: {n} файлів, маніфесту немає або не прочитано — не чіпаю "
                  f"(якщо швидкість прибрано свідомо, теку можна видалити вручну).", flush=True)
        if not orphans:
            print(f"   [{course}] зайвих файлів немає (перевірено {counted}).", flush=True)
            continue
        total_found += len(orphans)
        by_dir = {}
        for p in orphans:
            k = f"{p.split('/')[0]}/{p.split('/')[1]} {'.words.json' if p.endswith('.words.json') else '.mp3'}"
            by_dir[k] = by_dir.get(k, 0) + 1
        print(f"   [{course}] зайвих: {len(orphans)} з {counted} "
              f"({', '.join(f'{k}: {n}' for k, n in sorted(by_dir.items()))}). "
              f"Приклади: {', '.join(sorted(orphans)[:5])}", flush=True)
        if not delete:
            continue
        if len(orphans) > ORPHANS_MAX_SHARE * max(1, counted):
            print(f"⚠️  [{course}] Зайвих більше {ORPHANS_MAX_SHARE:.0%} файлів курсу — схоже на "
                  f"зіпсований маніфест. Нічого не видалено (свідомо — підніміть TTS_ORPHANS_MAX_SHARE).", flush=True)
            continue
        try:
            _rclone_delete_list([f"{course}/{p}" for p in orphans])
            total_deleted += len(orphans)
            print(f"   [{course}] видалено {len(orphans)} файлів.", flush=True)
        except Exception as e:
            print(f"⚠️  [{course}] Видалення не вдалося ({e}).", flush=True)
    print(f"— [R2] Зайвих файлів знайдено: {total_found}, видалено: {total_deleted}.", flush=True)

def r2_manifest_candidates():
    """Шляхи маніфестів (відносно AUDIO_ROOT), які МОЖУТЬ бути в R2; відсутні rclone пропускає."""
    paths = {SHARD_FILE, f"{SYSTEM_DIR}/{SHARD_FILE}"}   # старий спільний маніфест; службові фрази
    for course in COURSES:
        paths.add(f"{course}/{INDEX_FILE}")
        paths.add(f"{course}/{SHARD_FILE}")               # старий монолітний маніфест курсу
        try:
            core = json.loads((course_data_dir(course) / 'core.json').read_text(encoding='utf-8'))
            config = core['globals'].get('AUDIO_CONFIG') or {}
        except Exception:
            continue                                      # бази немає — курс однаково пропускається в main()
        for lang, rates in config.items():
            paths.update(f"{course}/{lang}/{rate}/{SHARD_FILE}" for rate in rates)
    return paths

def _rclone_pull_exact(rel_paths):
    """Стягує з R2 лише названі файли, без переліку бакета. Відсутній файл — не помилка,
    але збій мережі чи доступу зупиняє прогін (check=True): неповні маніфести означали б
    перегенерацію вже готового аудіо."""
    if not rel_paths:
        return
    import tempfile
    with tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False, encoding='utf-8') as f:
        f.write('\n'.join(sorted(rel_paths)) + '\n')
        list_file = f.name
    try:
        subprocess.run([
            "rclone", "copy", R2_DEST, str(AUDIO_ROOT),
            "--files-from-raw", list_file, "--no-traverse", "--checksum",
            "--transfers", "8", "--retries", "3", "--low-level-retries", "10",
        ], check=True, timeout=R2_TIMEOUT)
    finally:
        os.unlink(list_file)

def r2_pull_manifests():
    """Режим 'r2': аудіо в репозиторії немає, тож ManifestStore не мав би з чого читати — і
    скрипт вирішив би, що НІЧОГО ще не згенеровано, та почав би перегенеровувати все аудіо.
    Тому перед генерацією стягуємо з R2 лише manifest.json/index.json, а якщо не прийшло
    жодного index.json — зупиняємось (TTS_ALLOW_EMPTY_R2=1 — свідомий старт з порожнього бакета)."""
    AUDIO_ROOT.mkdir(parents=True, exist_ok=True)
    print(f"— [R2] Стягую маніфести з {R2_DEST} ...", flush=True)
    # Беремо маніфести за ТОЧНИМИ шляхами, а не фільтром --include по всьому бакету: з фільтром
    # rclone спершу перелічує всі файли (01.01.2027 — понад 270 000) і не вкладався в R2_TIMEOUT.
    # 1) index.json і шарди за AUDIO_CONFIG курсу (шард знайдеться, навіть якщо index.json зник).
    _rclone_pull_exact(r2_manifest_candidates())
    # 2) Решта шардів, які перелічує index.json (швидкість чи мову вже прибрано з AUDIO_CONFIG).
    listed = set()
    for course in COURSES:
        try:
            shards = json.loads(index_path(course).read_text(encoding='utf-8')).get('shards') or {}
        except FileNotFoundError:
            continue
        except Exception as e:
            print(f"⚠ [{course}] {INDEX_FILE} не прочитано ({e}).", flush=True)
            continue
        listed.update(f"{course}/{s}/{SHARD_FILE}" for s in shards)
    _rclone_pull_exact({p for p in listed if not (AUDIO_ROOT / p).exists()})
    for p in sorted(listed):
        if not (AUDIO_ROOT / p).exists():
            print(f"⚠ [R2] {p} є в {INDEX_FILE}, але в бакеті його немає — записи вважаються відсутніми.", flush=True)
    n = len(list(AUDIO_ROOT.glob(f'*/{INDEX_FILE}')))
    if n == 0 and os.environ.get('TTS_ALLOW_EMPTY_R2') != '1':
        raise SystemExit("❌ [R2] З бакета не прийшло жодного index.json — зупиняюсь, щоб не "
                         "перегенерувати все аудіо заново. Перевірте R2_DEST і ключі rclone "
                         "(або задайте TTS_ALLOW_EMPTY_R2=1, якщо бакет справді порожній).")
    print(f"— [R2] Маніфести отримано: {n} курс(ів).", flush=True)

async def generate_system_phrases():
    """Службові фрази (SYSTEM_PHRASES) → audio/_system/<мова>/<ключ>.mp3 + маніфест.
    Генерує лише нові/змінені (хеш тексту й голосу); помилка однієї фрази не зупиняє прогін."""
    root = AUDIO_ROOT / SYSTEM_DIR
    man_path = root / 'manifest.json'
    try:
        manifest = json.loads(man_path.read_text(encoding='utf-8')) if man_path.exists() else {}
    except Exception:
        manifest = {}
    changed = 0
    for lang, phrases in SYSTEM_PHRASES.items():
        voice = os.environ.get(f'TTS_SYSTEM_VOICE_{lang.upper()}') or SYSTEM_VOICES.get(lang)
        if not voice:
            continue
        for key, text in phrases.items():
            mkey = f"{lang}/{key}"
            # "+c" — файл з обрізаною тишею (старі без позначки перегенеруються).
            # Застосунок бере значення лише як ?v= для кешу, тож позначка йому не заважає.
            trim = trim_wanted(SYSTEM_DIR, "system")
            h = manifest_value(compute_content_hash(text, voice, "100"), False, trim)
            out = root / lang / f"{key}.mp3"
            if manifest.get(mkey) == h and (STORAGE == 'r2' or out.exists()):
                continue
            out.parent.mkdir(parents=True, exist_ok=True)
            ok = False
            for attempt in range(3):
                try:
                    await synthesize_speech(text, voice, "100", str(out), want_timing=False, trim=trim)
                    ok = True
                    break
                except Exception as e:
                    print(f"⚠ [_system] {mkey}: спроба {attempt + 1} не вдалася ({e}).", flush=True)
                    await asyncio.sleep(2 * (attempt + 1))
            if not ok:
                continue
            manifest[mkey] = h
            r2_mark_generated(out)
            changed += 1
    if changed:
        man_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(man_path, manifest)
        if STORAGE != 'git':
            _R2_PENDING_MANIFESTS.add(_audio_rel(man_path))
        print(f"— [_system] Службових фраз згенеровано: {changed}.", flush=True)
    else:
        print("— [_system] Службові фрази без змін.", flush=True)

def save_batch(count):
    """Зберігає пачку туди, куди вказує TTS_STORAGE. Падає (raise) при невдачі — виклики
    нижче тоді не обнуляють batch_counter, і спроба повториться."""
    if STORAGE in ('r2', 'both'):
        r2_upload_pending()
    if STORAGE in ('git', 'both'):
        git_commit_and_push(count)

def write_to_manifest_file(course, mkey, value):
    """Записує значення в шард (мова × швидкість) манифесту курсу — атомарно й одразу."""
    store = STORES.get(course)
    if store is None:
        store = STORES[course] = ManifestStore(course)
    store.set(mkey, value)
    r2_mark_manifests(course, mkey)

# ── Основний асинхронний воркер ─────────────────────────────────
async def worker_task(task, semaphore, stats, lock, total_tasks):
    file_dir = task["audio_base"] / task["lang"] / task["rate"] / task["cat_lower"]
    file_dir.mkdir(parents=True, exist_ok=True)
    file_path = file_dir / task["filename"]

    async with semaphore:
        if stats.get("stop_requested"):
            # Прогін уже зупиняється через fail-fast (див. нижче) — усі
            # ще не розпочаті завдання просто виходять без роботи, щоб
            # main() міг одразу перейти до фінального коміту/пушу того,
            # що вже згенеровано.
            return

        async with lock:
            stats["processed_tasks"] += 1
            current_num = stats["processed_tasks"]

        # NEW — цього mkey раніше не було в manifest.json взагалі.
        # CHANGED — ключ був, але з ІНШИМ хешем (текст/голос/швидкість
        # відрізняються від того, що вже закомічено). TIMING-BACKFILL —
        # хеш той самий, просто раніше згенерованому файлу бракувало
        # .words.json (старий запис у manifest.json ще без TIMED_SUFFIX,
        # з'явився до того, як цій категорії/полю стало треба таймінг).
        # Усі три випадки обробляються ОДНАКОВО — mp3 перегенеровується
        # разом з таймінгом і в TIMING-BACKFILL теж. Раніше тут був окремий
        # "щадний" режим (синтез у тимчасовий файл, забирали лише
        # .words.json, сам mp3 не чіпали) — але оскільки генерація
        # таймінгу займає РІВНО стільки ж часу, що й звичайний синтез
        # (WordBoundary-івенти йдуть паралельно з аудіопотоком у тому ж
        # запиті до Edge TTS, а не окремим проходом), економія на "не
        # чіпати mp3" виявилась ілюзорною — а ризик, що стара версія
        # mp3 і нова версія .words.json трохи розійдуться (напр. якщо
        # текст очищення (cleaned) змінювався між генераціями без зміни
        # хешу через баг, або Edge TTS все ж дає різну паузу/наголос між
        # викликами), був реальним. Простіше й надійніше — завжди мати
        # mp3 і .words.json з ОДНОГО й того самого виклику синтезу.
        trim = trim_wanted(task["course"], task["internal_cat"])
        if task.get("existing_hash") is None:
            reason = "NEW"
        elif trim and task.get("existing_hash") == task.get("content_hash"):
            # Текст і голос ті самі — файл перегенеровується лише заради
            # обрізання тиші (старий запис без TRIMMED_SUFFIX).
            reason = "TRIM"
        elif task.get("want_timing"):
            reason = "TIMING-BACKFILL" if task.get("existing_hash") == task.get("content_hash") else f"CHANGED {task['existing_hash']}→{task['content_hash']}"
        else:
            reason = f"CHANGED {task['existing_hash']}→{task['content_hash']}"
        print(f"[{current_num}/{total_tasks}] -> {task['mkey']} -> Голос: {task['voice']} -> [{reason}] -> '{task['cleaned'][:30]}...'", flush=True)

        # Retry з експоненційною паузою стосується ЛИШЕ синтезу мовлення
        # (транзитні збої Edge TTS API/мережі). Git-операції (коміт/пуш)
        # навмисно ВИНЕСЕНІ з цього try/except нижче — РАНІШЕ вони були
        # всередині нього, і БУДЬ-ЯКА git-помилка (напр. push відхилено +
        # невдалий rebase, тимчасовий збій мережі під час push) трактувалась
        # як "не вдалось згенерувати аудіо для ЦЬОГО файлу": щойно готовий
        # mp3 видалявся (file_path.unlink()), хоча сам синтез пройшов
        # успішно — проблема була суто в git. Найімовірніша причина
        # "одні й ті самі файли постійно генеруються": файл видалявся
        # через збій git-кроку, і на НАСТУПНОМУ запуску знову вважався
        # відсутнім — попри те, що текст/голос жодного разу не змінювались.
        # Перевірка даних ДО звернення до Edge TTS: кирилиця в німецькому
        # тексті (напр. "щоб" замість "um", "і" замість "und") — це помилка в
        # базі, а не збій мережі. Рушій тихо пропускає такі слова, перевірка
        # цілісності бачить "обрив", ретраї марні, а 10 таких карток поспіль
        # зупиняли весь прогін як "rate-limit". Тут — пропускаємо з чітким
        # повідомленням і НЕ рахуємо в consecutive_failures.
        if task["lang"] in ("de", "en") and re.search(r'[\u0400-\u04FF]', task["cleaned"]):
            print(f"🚫 ПОМИЛКА ДАНИХ (кирилиця в тексті мовою {task['lang']}) для {task['mkey']}: '{task['cleaned']}' — пропущено, виправте базу", flush=True)
            async with lock:
                stats["failed"] = stats.get("failed", 0) + 1
                stats["failed_mkeys"] = stats.get("failed_mkeys", [])
                stats["failed_mkeys"].append(task["mkey"])
            return

        last_error = None
        synthesized = False
        for attempt in range(1, RETRY_ATTEMPTS + 1):
            # Fail-fast: якщо прогін уже зупинено (інше завдання щойно
            # набрало CONSECUTIVE_FAILURE_LIMIT провалів підряд) — не
            # починаємо нову спробу синтезу, а одразу виходимо. Перевірка
            # без lock навмисно (проста булева змінна, гонка нешкідлива:
            # у гіршому разі одна зайва спроба встигне стартувати).
            if stats.get("stop_requested"):
                return
            synth_timeout = synth_timeout_for(task["cleaned"])
            try:
                await asyncio.wait_for(
                    synthesize_speech(task["cleaned"], task["voice"], task["rate"], file_path, want_timing=task.get("want_timing", False), trim=trim),
                    timeout=synth_timeout
                )
                synthesized = True
                break
            except asyncio.CancelledError:
                # Запуск скасовано (див. _on_signal в main): прибираємо НАПІВЗАПИСАНІ mp3/.words.json
                # цього завдання (їх нема в манифесті, але git add audio/ закомітив би їх як є) і
                # передаємо скасування далі.
                try:
                    if file_path.exists():
                        file_path.unlink()
                    tp = file_path.with_suffix('.words.json')
                    if tp.exists():
                        tp.unlink()
                except OSError:
                    pass
                raise
            except asyncio.TimeoutError:
                last_error = f"Синтез не завершився за {synth_timeout:.0f}с (ймовірно, зависле з'єднання Edge TTS)"
                if file_path.exists():
                    file_path.unlink()
                timing_path = file_path.with_suffix('.words.json')
                if timing_path.exists():
                    timing_path.unlink()
                if attempt < RETRY_ATTEMPTS:
                    backoff = min(RETRY_BASE_DELAY * (2 ** (attempt - 1)), 4.0)
                    print(f"⚠️  Спроба {attempt}/{RETRY_ATTEMPTS} для {task['mkey']} невдала: {last_error} — повтор через {backoff:.0f}с", flush=True)
                    await asyncio.sleep(backoff)
            except Exception as e:
                last_error = e
                if file_path.exists():
                    file_path.unlink()
                timing_path = file_path.with_suffix('.words.json')
                if timing_path.exists():
                    timing_path.unlink()
                if attempt < RETRY_ATTEMPTS:
                    # Експоненційне зростання (2с → 4с → 8с → …) обмежене
                    # стелею 4с — це був довільний вибір за замовчуванням,
                    # жодна зовнішня вимога такого зростання не диктує.
                    # За великої кількості файлів довший backoff помітно
                    # уповільнює загальний прогін без явної користі: якщо
                    # причина невдачі — короткий мережевий збій чи
                    # rate-limit, 4с зазвичай достатньо для відновлення;
                    # якщо ж причина інша (як-от справжній обрив
                    # з'єднання) — довша пауза все одно нічого не
                    # виправляє, лише витрачає час.
                    backoff = min(RETRY_BASE_DELAY * (2 ** (attempt - 1)), 4.0)
                    print(f"⚠️  Спроба {attempt}/{RETRY_ATTEMPTS} для {task['mkey']} невдала: {e} — повтор через {backoff:.0f}с", flush=True)
                    await asyncio.sleep(backoff)

        if not synthesized:
            print(f"❌ Помилка генерації для {task['mkey']} після {RETRY_ATTEMPTS} спроб: {last_error}", flush=True)
            async with lock:
                stats["failed"] = stats.get("failed", 0) + 1
                stats["failed_mkeys"] = stats.get("failed_mkeys", [])
                stats["failed_mkeys"].append(task["mkey"])
                stats.setdefault("failed_reasons", {})[task["mkey"]] = str(last_error)
                stats["consecutive_failures"] = stats.get("consecutive_failures", 0) + 1
                # Fail-fast: N провалів ПІДРЯД (без жодного успіху між
                # ними) — швидше за все, не проблема тексту, а Microsoft
                # рейт-лімітить/блокує IP на весь прогін. Продовжувати
                # означає провалити й решту тисяч завдань, витративши
                # години на марні ретраї. Зупиняємось, зберігаючи все, що
                # встигли (manifest.json і git-коміт відбуваються нижче в
                # main(), незалежно від того, чи прогін дійшов до кінця
                # природно, чи зупинився тут).
                if stats["consecutive_failures"] >= CONSECUTIVE_FAILURE_LIMIT and not stats.get("stop_requested"):
                    stats["stop_requested"] = True
                    stats["stop_reason"] = (
                        f"{CONSECUTIVE_FAILURE_LIMIT} завдань поспіль провалились "
                        f"({last_error}) — схоже на rate-limit/блокування з боку "
                        f"Edge TTS, а не проблему конкретних текстів."
                    )
            return

        async with lock:
            stats["consecutive_failures"] = 0

        # Синтез успішний — записуємо в маніфест і, за потреби, комітимо
        # пачку. Це ОКРЕМА зона відповідальності: якщо тут спіткнеться
        # git — аудіофайл НЕ видаляємо (він валідний!) і завдання НЕ
        # вважаємо "невдалим" — просто лишаємо batch_counter як є, щоб
        # спроба закомітити повторилась на наступній пачці чи в
        # фінальному флаші (в кінці main()).
        async with lock:
            write_to_manifest_file(task["course"], task["mkey"], manifest_value(task["content_hash"], task.get("want_timing", False), trim))
            r2_mark_generated(file_path)
            stats["generated"] += 1
            stats["batch_counter"] += 1

            if stats["batch_counter"] >= COMMIT_LIMIT:
                try:
                    save_batch(stats["batch_counter"])
                except Exception as e:
                    print(f"⚠️  Проміжне збереження пачки ({STORAGE}) не вдалося: {e} — спробуємо знову на наступній пачці або в кінці роботи.", flush=True)
                # Лічильник обнуляємо й після невдачі: незалиті файли лишаються в черзі
                # (_R2_PENDING_*), а наступна спроба буде через COMMIT_LIMIT файлів, а не
                # на кожному файлі (інакше кожен файл чекав би повний таймаут заливки).
                stats["batch_counter"] = 0

        if DELAY_SEC > 0:
            await asyncio.sleep(DELAY_SEC)

def migrate_legacy_manifest():
    """Одноразова міграція: старий спільний audio/manifest.json ділимо на
    audio/<course>/manifest.json за префіксом курсу в кожному mkey (mkey
    і так завжди починається з "<course>/..." — нічого рахувати заново).
    Запускається автоматично на старті, лише якщо legacy-файл ще існує;
    після поділу перейменовується в manifest.json.migrated, щоб не
    спрацювати вдруге. Без цього кроку перший прогін після переходу на
    поділ по курсах не бачив би жодного старого хешу і перегенерував би
    геть усе аудіо заново (для всіх курсів одразу)."""
    legacy = AUDIO_ROOT / 'manifest.json'
    if not legacy.exists():
        return
    print("📦 Знайдено старий спільний audio/manifest.json — ділю на файли по курсах...", flush=True)
    try:
        with open(legacy, 'r', encoding='utf-8') as f:
            legacy_data = json.load(f)
    except Exception as e:
        print(f"⚠ Не вдалося прочитати старий audio/manifest.json: {e} — міграцію пропущено, "
              f"файл лишається як є (перевірте вручну).", flush=True)
        return

    by_course = {}
    skipped = 0
    for mkey, value in legacy_data.items():
        course = mkey.split('/', 1)[0]
        if course not in COURSES:
            skipped += 1
            continue
        by_course.setdefault(course, {})[mkey] = value

    for course, entries in by_course.items():
        path = manifest_path(course)
        current = {}
        if path.exists():
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    current = json.load(f)
            except: pass
        # Записи, що вже є в per-course файлі (напр. з перерваної попередньої
        # спроби міграції), не перезаписуємо старішими legacy-значеннями.
        for mkey, value in entries.items():
            current.setdefault(mkey, value)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(current, f, ensure_ascii=False, indent=2)

    legacy.rename(AUDIO_ROOT / 'manifest.json.migrated')
    total = sum(len(v) for v in by_course.values())
    extra = f", {skipped} записів пропущено (курс поза списком COURSES)" if skipped else ""
    print(f"✅ Міграцію завершено: {total} записів розподілено по {len(by_course)} курс(ах){extra}. "
          f"Старий файл перейменовано в manifest.json.migrated (можна видалити пізніше).", flush=True)


def migrate_course_manifests_to_shards():
    """Одноразова міграція: монолітний audio/<course>/manifest.json (усі мови й швидкості
    разом) ділимо на шарди audio/<course>/<lang>/<rate>/manifest.json + index.json. Без
    цього перший прогін після переходу не побачив би жодного старого хешу і перегенерував
    би все аудіо. Старий файл перейменовується в manifest.json.migrated (старі версії
    застосунку, що ще звертаються до нього, переходять у режим «без перевірки хешів»,
    а не звіряються з уже застарілими даними)."""
    for course in COURSES:
        legacy = manifest_path(course)
        if not legacy.exists():
            continue
        print(f"📦 Знайдено монолітний {legacy} — ділю на шарди мова × швидкість...", flush=True)
        try:
            with open(legacy, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            print(f"⚠ Не вдалося прочитати {legacy}: {e} — міграцію пропущено, файл лишається як є.", flush=True)
            continue
        store = ManifestStore(course)
        moved = bad = 0
        for mkey, value in data.items():
            try:
                split_mkey(mkey)
            except ValueError:
                bad += 1
                continue
            if store.get(mkey) is None:     # вже наявні записи шардів (напр. з перерваної міграції) не перезаписуємо
                store.set(mkey, value)
                moved += 1
        legacy.replace(legacy.with_name('manifest.json.migrated'))
        extra = f", {bad} записів із нестандартним ключем пропущено" if bad else ""
        print(f"✅ {course}: перенесено {moved} записів у {len(store.shards)} шард(ів){extra}. "
              f"Старий файл → manifest.json.migrated (можна видалити пізніше).", flush=True)


async def main():
    print(f"Запуск генератора MOVA TTS (Edge TTS). Сховище: {STORAGE}.", flush=True)
    if TRIM_COURSES:
        # Без декодера файли позначались би "+c" без реального обрізання.
        if miniaudio is None:
            raise SystemExit("❌ Обрізання тиші увімкнене, але пакет 'miniaudio' не встановлено (pip install miniaudio).\n"
                             "   Встановіть його або вимкніть обрізання: TTS_TRIM_COURSES=none.")
        print(f"Обрізання тиші: курси {', '.join(sorted(TRIM_COURSES))}; категорії {', '.join(sorted(TRIM_CATS))}.", flush=True)
    if STORAGE in ('r2', 'both'):
        import shutil
        if not shutil.which('rclone'):
            raise SystemExit("❌ TTS_STORAGE=" + STORAGE + ": не знайдено rclone (встановіть його в workflow перед запуском).")
    if STORAGE == 'r2':
        r2_pull_manifests()
    migrate_legacy_manifest()
    migrate_course_manifests_to_shards()
    await generate_system_phrases()

    tasks = []
    fields_map = {
        "vocab": ["term", "short", "def", "def2", "def3", "def4", "def5", "def6", "def7", "def8"],
        "sprachbau": ["sentence", "answer", "explanation"],
        # "redemittel" тут немає навмисно — набір реплік dlg_XXX змінний
        # (q, a, q1, a1, q2, ...), обчислюється динамічно redemittel_fields().
    }

    # Порядок мов для кожного курсу — PRIMARY_LANG першою, решта в порядку
    # AUDIO_CONFIG. Рахуємо ОДРАЗУ тут (а не пізніше скануванням tasks),
    # бо list.sort(key=...) у CPython на час виконання ключа тимчасово
    # "спорожняє" сам список, що сортується — якщо key-функція звертається
    # до tasks, вона бачить порожній список і завжди повертає дефолт.
    # Персонажі — тепер ОДИН спільний файл на весь застосунок (раніше
    # кожен курс мав власну ідентичну копію CHARACTERS). Читаємо один
    # раз, ДО циклу курсів, і той самий список використовуємо для всіх.
    characters_list = load_characters_file()
    print(f"— Персонажі (characters.js): {len(characters_list)} записів"
          f"{' — файл не знайдено, буде дефолтний голос ролі' if not characters_list else ''}.", flush=True)

    course_lang_order = {}

    for course in COURSES:
      course_core = course_data_dir(course) / 'core.json'
      if not course_core.exists():
          print(f"⚠ Курс '{course}': розбитої бази '{course_core}' не знайдено — "
                f"курс пропущено (ймовірно, ще не залитий на сервер).", flush=True)
          continue
      audio_config, raw_items, primary_lang = load_course_data(course)
      skipped_langs = [l for l in audio_config if l in SKIP_LANGS]
      audio_config = {l: rates for l, rates in audio_config.items() if l not in SKIP_LANGS}
      if skipped_langs:
          print(f"— [{course}] Мови на паузі (SKIP_LANGS), не озвучую: {', '.join(skipped_langs)}.", flush=True)
      audio_base = AUDIO_ROOT / course
      learn_langs, forms_lang = course_learn_langs(course, primary_lang, audio_config)
      course_lang_order[course] = learn_langs + [l for l in audio_config.keys() if l not in learn_langs]
      print(f"— Курс '{course}': знайдено {len(raw_items)} елементів бази; "
            f"мови вивчення: {' + '.join(learn_langs)}.", flush=True)

      # Манифест курсу — шарди audio/<course>/<lang>/<rate>/manifest.json (див. ManifestStore).
      # Той самий об'єкт далі використовується і для запису (write_to_manifest_file).
      manifest_data = STORES[course] = ManifestStore(course)
      prune_removed_vocab_fields(course, raw_items, primary_lang)
      # Голоси персонажів (TTS_VOICES_COURSES): поле зі spk звучить звичайним файлом голосом
      # персонажа; варіанти старої схеми прибирає prune_stale_voice_variants() (run_variant_prunes).
      # Для кожної мови вивчення — свій голос того самого персонажа (w_julia → en_w_julia / de_w_julia).
      speakers = {l: course_speakers(characters_list, l) if voices_wanted(course) else []
                  for l in dict.fromkeys(learn_langs + [forms_lang])}
      if voices_wanted(course):
          for l in learn_langs:
              print(f"— [{course}] Голоси персонажів {l} ({len(speakers[l])}): "
                f"{', '.join(s[0] for s in speakers[l]) or 'немає персонажів мови ' + l}; "
                f"поля {', '.join(VOICED_FIELDS)}; звичайний файл — голосом персонажа зі spk картки.", flush=True)

      # ── Речення сцен Бібліотеки (say у library/<курс>.js): лише мовою курсу, голосом персонажа spk,
      # з таймінгом слів (караоке, як приклад def). Переклади — лише текстом на екрані.
      lib_say = load_library_say(course) if primary_lang in audio_config else []
      for item_id, field, item in lib_say:
          cleaned = clean_text(item.get(primary_lang) or '', primary_lang)
          if not cleaned:
              continue
          voice = (resolve_character_voice(characters_list, item.get('spk'), primary_lang)
                   or get_voice_id("vocab", "def", primary_lang))
          cat_lower = item_id.split('_')[0].lower()
          # Лише найбільша швидкість курсу (рішення власника 22.12.2026): Бібліотека інших не просить (_libTopSpeed)
          for rate in [max(audio_config.get(primary_lang) or ["100"], key=int)]:
              filename = f"{item_id}_{field}_{primary_lang}_{rate}.mp3"
              mkey = f"{course}/{primary_lang}/{rate}/{cat_lower}/{item_id}_{field}_{primary_lang}_{rate}"
              content_hash = compute_content_hash(cleaned, voice, rate)
              existing_value = manifest_data.get(mkey)
              expected_value = manifest_value(content_hash, True, trim_wanted(course, "vocab"))
              if existing_value != expected_value:
                  tasks.append({
                      "id": item_id, "course": course, "audio_base": audio_base,
                      "internal_cat": "vocab", "cat_lower": cat_lower, "sub": field,
                      "lang": primary_lang, "rate": rate, "cleaned": cleaned, "voice": voice,
                      "filename": filename, "mkey": mkey, "content_hash": content_hash,
                      "existing_hash": manifest_hash_part(existing_value),
                      "want_timing": True, "primary_lang": primary_lang,
                  })
      if lib_say:
          print(f"— [{course}] Речення сцен Бібліотеки: {len(lib_say)}.", flush=True)

      not_filled = 0   # картки без spk у SPK_REQUIRED_COURSES
      spk_blocked = []   # "<id> <поле> <мова>" — картка має spk, але голосу персонажа для поля немає
      for item in raw_items:
        item_id = item["id"]

        if course in SPK_REQUIRED_COURSES and _is_vocab_item(item) and not item.get("spk"):
            not_filled += 1
            continue

        if item.get("_fallback_var") == "QUIZ":
            # ── QUIZ (var QUIZ, id на кшталт lid_001): озвучуємо ЗАПИТАННЯ
            # (голос vocab.term) і ПРАВИЛЬНУ відповідь (голос vocab.short) —
            # див. VOICE_MAPPING["quiz"]. Мови — усі з AUDIO_CONFIG курсу,
            # так само, як у vocab. Неправильні варіанти й пояснення (expl)
            # не озвучуються. Таймінг слів (.words.json) — для PRIMARY_LANG,
            # див. "quiz" у CATEGORIES_WITH_TIMING. Для будь-якого курсу, де є QUIZ.
            cat_lower = item_id.split('_')[0].lower()
            # Питання з пропуском {{BLANK}} (квіз модуля, як у Sprachbausteine):
            # саме питання НЕ озвучуємо (речення з паузою лише плутає), а «answer» —
            # це все речення з підставленою правильною відповіддю. Відповідь із
            # кількох частин («traut … zu») заповнює пропуски по черзі.
            q_src = item.get("question") if isinstance(item.get("question"), dict) else {}
            ans_src = quiz_correct_answer(item)
            has_blank = any(isinstance(v, str) and "{{BLANK}}" in v for v in q_src.values())
            if has_blank:
                filled = {}
                for lang, qtext in q_src.items():
                    a = ans_src.get(lang) if isinstance(ans_src, dict) else None
                    if not isinstance(qtext, str) or "{{BLANK}}" not in qtext or not isinstance(a, str) or not a.strip():
                        continue
                    parts = [p.strip() for p in a.split("…")]
                    if len(parts) != qtext.count("{{BLANK}}"):
                        parts = [a.strip()] * qtext.count("{{BLANK}}")
                    for p in parts:
                        qtext = qtext.replace("{{BLANK}}", p, 1)
                    filled[lang] = qtext
                fields = (("answer", filled),)
            else:
                fields = (("question", q_src), ("answer", ans_src))
            for field, source in fields:
                if not isinstance(source, dict):
                    continue
                for lang, text in source.items():
                    if lang not in audio_config: continue
                    if not isinstance(text, str) or not text.strip(): continue

                    cleaned = clean_text(text, lang)
                    if not cleaned:
                        continue

                    voice = get_voice_id("quiz", field, lang)
                    for rate in audio_config.get(lang, ["100"]):
                        filename = f"{item_id}_{field}_{lang}_{rate}.mp3"
                        mkey = f"{course}/{lang}/{rate}/{cat_lower}/{item_id}_{field}_{lang}_{rate}"

                        content_hash = compute_content_hash(cleaned, voice, rate)
                        want_timing = field_wants_timing("quiz", field, lang, learn_langs)
                        existing_value = manifest_data.get(mkey)
                        existing_hash = manifest_hash_part(existing_value)

                        # Як у vocab: порівнюємо з очікуваним значенням (хеш + "+t",
                        # якщо потрібен таймінг) — старі записи квізу без таймінгу
                        # підуть на TIMING-BACKFILL (mp3 + .words.json разом).
                        if existing_value != manifest_value(content_hash, want_timing, trim_wanted(course, "quiz")):
                            tasks.append({
                                "id": item_id,
                                "course": course,
                                "audio_base": audio_base,
                                "internal_cat": "quiz",
                                "cat_lower": cat_lower,
                                "sub": field,
                                "lang": lang,
                                "rate": rate,
                                "cleaned": cleaned,
                                "voice": voice,
                                "filename": filename,
                                "mkey": mkey,
                                "content_hash": content_hash,
                                "existing_hash": existing_hash,
                                "want_timing": want_timing,
                                "primary_lang": primary_lang
                            })
            continue

        internal_cat = "vocab"
        if item_id.startswith("sbs_"):
            internal_cat = "sprachbau"
        elif item_id.startswith("forum_"):
            # Forumsbeitrag (var SCHREIBEN) — структурно НЕ як dlg_XXX
            # (q/a пари двох ролей): один автор (card['name']) на весь
            # допис, репліки лежать у card['parts'] (кожна — {role,
            # de,en,uk,ru}), а не в top-level полях картки. Тому окрема
            # internal_cat, оброблена власною гілкою нижче (не generic
            # "field_obj = item.get(field)" цикл, розрахований на
            # top-level поля) — див. коментар у forum_fields().
            internal_cat = "forum"
        elif item_id.startswith("story_task_"):
            # Mündliche Prüfung — Teil 1, умови завдань (var STORY_TASK,
            # одна картка на тему, 8 тем у B2). ПЕРЕВІРКА МАЄ ЙТИ ПЕРЕД
            # "story_" нижче: "story_task_001".startswith("story_") теж
            # True, тож без цієї гілки вище story_task_XXX помилково
            # потрапляв би в обробку story_XXX (яка чекає на parts/name,
            # яких тут нема). Єдине, що тут озвучується, — questions[]
            # (стандартизовані запитання екзаменатора після розповіді);
            # topic/task/tips — текст для читання, без аудіо (той самий
            # принцип, що й 'task' у гілці "story" нижче).
            internal_cat = "story_task"
        elif item_id.startswith("story_"):
            # Mündliche Prüfung — Teil 1 (var STORY) — структурно
            # ідентична forum_XXX (card['parts'] з {role, de,en,uk,ru},
            # один розповідач card['name']), тому окрема гілка нижче —
            # точна копія forum, лише інші voice/fields-функції
            # (story_fields()/story_field_text()). Тепер ТАКОЖ містить
            # answers[]/customQA[] (відповіді на запитання екзаменатора,
            # додано разом зі story_task_ вище) — голос відповідей інший
            # від голосу запитань, див. story_field_persona().
            internal_cat = "story"
        elif item_id.startswith("email_"):
            # E-Mail (var EMAILS) — той самий принцип, що forum щойно
            # вище (окрема гілка, не generic top-level-поля цикл), лише
            # структура складніша: два вступні листи (mail_boss/
            # mail_client, кожен зі своїм голосом) + parts відповіді
            # (голос card['name'], як forum). Див. eml_fields()/
            # eml_field_text() і окрему гілку нижче.
            internal_cat = "email"
        elif item_id.startswith("brief_"):
            # Brief/E-Mail B1 (var SCHREIBEN) — структурно ІДЕНТИЧНА
            # forum_XXX (один автор card['name'] на весь лист, репліки
            # лежать у card['parts'], кожна — {role, de,en,uk,ru}), тому
            # переюзаємо forum_fields()/forum_field_text() без змін —
            # єдина різниця з "forum" нижче: internal_cat/cat_lower інші
            # (окрема папка audio/brief/…), голос-фолбек — VOICE_MAPPING
            # ["brief"]["post"] замість ["forum"]["post"]. НЕ плутати з
            # "email_" щойно вище — той префікс належить зовсім іншій,
            # незалежній фічі (var EMAILS, mail_boss/mail_client), формат
            # листа тут (brief_formell/email_informell/…) — лише текстове
            # поле card['format'], не id-префікс.
            internal_cat = "brief"
        elif item_id.startswith(("dlg_", "red_", "talk_", "prob_")):
            # Діалоги тепер розділені за префіксом id на 3 функціональні
            # типи — окремі папки в audio/ (той самий механізм, що вже
            # розводить vocab/gram/sbs по своїх папках, просто вперше
            # застосований і до діалогів):
            #   dlg_  — старі картки (лишаються як є, без міграції)
            #   red_  — Redemittel (усталені фрази)
            #   talk_ — Smalltalk
            #   prob_ — Пошук рішення
            # Поведінка (redemittel_fields, лише primary_lang) однакова
            # для всіх чотирьох префіксів — розрізняються лише папкою
            # (cat_lower нижче й так бере САМЕ префікс, без додаткового
            # мапінгу).
            internal_cat = "redemittel"

        cat_lower = item_id.split('_')[0].lower()

        if internal_cat == "forum":
            # ── Forumsbeitrag: окрема гілка (не generic field/lang цикл
            # нижче) — один голос-автор на ВЕСЬ допис (card['name'] —
            # id персонажа з characters.js, той самий принцип, що
            # name_q/name_a в redemittel, лише ОДНА роль замість двох),
            # і лише PRIMARY_LANG (той самий принцип, що redemittel/
            # sprachbau — слухове тренування має сенс лише мовою, яку
            # вивчають).
            if primary_lang in audio_config:
                persona_id = item.get("name")
                voice = resolve_character_voice(characters_list, persona_id, primary_lang)
                if not voice:
                    voice = get_voice_id("forum", "post", primary_lang)
                rates = audio_config.get(primary_lang, ["100"])

                for field in forum_fields(item):
                    field_obj = forum_field_text(item, field)
                    text = field_obj.get(primary_lang) if isinstance(field_obj, dict) else None
                    if text is None: continue
                    if isinstance(text, str) and not text.strip(): continue

                    cleaned = clean_text(text, primary_lang)
                    if not cleaned:
                        continue

                    want_timing = field_wants_timing("forum", field, primary_lang, primary_lang)

                    for rate in rates:
                        filename = f"{item_id}_{field}_{primary_lang}_{rate}.mp3"
                        mkey = f"{course}/{primary_lang}/{rate}/{cat_lower}/{item_id}_{field}_{primary_lang}_{rate}"

                        content_hash = compute_content_hash(cleaned, voice, rate)
                        existing_value = manifest_data.get(mkey)
                        existing_hash = manifest_hash_part(existing_value)

                        if existing_value != manifest_value(content_hash, want_timing, trim_wanted(course, internal_cat)):
                            tasks.append({
                                "id": item_id,
                                "course": course,
                                "audio_base": audio_base,
                                "internal_cat": internal_cat,
                                "cat_lower": cat_lower,
                                "sub": field,
                                "lang": primary_lang,
                                "rate": rate,
                                "cleaned": cleaned,
                                "voice": voice,
                                "filename": filename,
                                "mkey": mkey,
                                "content_hash": content_hash,
                                "existing_hash": existing_hash,
                                "want_timing": want_timing,
                                "primary_lang": primary_lang
                            })
            # forum_XXX повністю оброблено вище (task+parts, лише
            # primary_lang) — переходимо до наступної картки, без
            # generic циклу нижче (розрахований на top-level поля
            # картки, яких forum-картка в такому вигляді не має).
            continue

        if internal_cat == "brief":
            # ── Brief/E-Mail B1 (var SCHREIBEN): точна копія гілки
            # "forum" щойно вище — один голос-автор на ВЕСЬ лист
            # (card['name'] — id персонажа з characters.js), лише
            # PRIMARY_LANG. Структура parts (role/de/en/uk/ru) в
            # brief_XXX ідентична forum_XXX, тому переюзаємо
            # forum_fields()/forum_field_text() без змін — окрема копія
            # тут лише через інший internal_cat/cat_lower (папка
            # audio/brief/… замість audio/forum/…) і інший
            # голос-фолбек (VOICE_MAPPING["brief"]["post"]).
            if primary_lang in audio_config:
                persona_id = item.get("name")
                voice = resolve_character_voice(characters_list, persona_id, primary_lang)
                if not voice:
                    voice = get_voice_id("brief", "post", primary_lang)
                rates = audio_config.get(primary_lang, ["100"])

                for field in forum_fields(item):
                    field_obj = forum_field_text(item, field)
                    text = field_obj.get(primary_lang) if isinstance(field_obj, dict) else None
                    if text is None: continue
                    if isinstance(text, str) and not text.strip(): continue

                    cleaned = clean_text(text, primary_lang)
                    if not cleaned:
                        continue

                    want_timing = field_wants_timing("brief", field, primary_lang, primary_lang)

                    for rate in rates:
                        filename = f"{item_id}_{field}_{primary_lang}_{rate}.mp3"
                        mkey = f"{course}/{primary_lang}/{rate}/{cat_lower}/{item_id}_{field}_{primary_lang}_{rate}"

                        content_hash = compute_content_hash(cleaned, voice, rate)
                        existing_value = manifest_data.get(mkey)
                        existing_hash = manifest_hash_part(existing_value)

                        if existing_value != manifest_value(content_hash, want_timing, trim_wanted(course, internal_cat)):
                            tasks.append({
                                "id": item_id,
                                "course": course,
                                "audio_base": audio_base,
                                "internal_cat": internal_cat,
                                "cat_lower": cat_lower,
                                "sub": field,
                                "lang": primary_lang,
                                "rate": rate,
                                "cleaned": cleaned,
                                "voice": voice,
                                "filename": filename,
                                "mkey": mkey,
                                "content_hash": content_hash,
                                "existing_hash": existing_hash,
                                "want_timing": want_timing,
                                "primary_lang": primary_lang
                            })
            # brief_XXX повністю оброблено вище (task+parts, лише
            # primary_lang) — переходимо до наступної картки, без
            # generic циклу нижче (розрахований на top-level поля
            # картки, яких brief-картка в такому вигляді не має).
            continue

        if internal_cat == "story":
            # ── Mündliche Prüfung Teil 1: той самий принцип "голос
            # залежить від поля", що вже є в гілці email вище — тут
            # story_field_persona() вирішує, чи це наратор (card['name']),
            # чи фіксований екзаменатор (customQA[].q). Лише PRIMARY_LANG.
            if primary_lang in audio_config:
                narrator_voice = resolve_character_voice(characters_list, item.get("name"), primary_lang)
                if not narrator_voice:
                    narrator_voice = get_voice_id("story", "post", primary_lang)
                examiner_voice = resolve_character_voice(characters_list, STORY_EXAMINER_PERSONA_ID, primary_lang)
                if not examiner_voice:
                    examiner_voice = get_voice_id("story", "post", primary_lang)
                rates = audio_config.get(primary_lang, ["100"])

                for field in story_fields(item):
                    field_obj = story_field_text(item, field)
                    text = field_obj.get(primary_lang) if isinstance(field_obj, dict) else None
                    if text is None: continue
                    if isinstance(text, str) and not text.strip(): continue

                    cleaned = clean_text(text, primary_lang)
                    if not cleaned:
                        continue

                    voice = examiner_voice if story_field_persona(item, field) == STORY_EXAMINER_PERSONA_ID else narrator_voice
                    want_timing = field_wants_timing("story", field, primary_lang, primary_lang)

                    for rate in rates:
                        filename = f"{item_id}_{field}_{primary_lang}_{rate}.mp3"
                        mkey = f"{course}/{primary_lang}/{rate}/{cat_lower}/{item_id}_{field}_{primary_lang}_{rate}"

                        content_hash = compute_content_hash(cleaned, voice, rate)
                        existing_value = manifest_data.get(mkey)
                        existing_hash = manifest_hash_part(existing_value)

                        if existing_value != manifest_value(content_hash, want_timing, trim_wanted(course, internal_cat)):
                            tasks.append({
                                "id": item_id,
                                "course": course,
                                "audio_base": audio_base,
                                "internal_cat": internal_cat,
                                "cat_lower": cat_lower,
                                "sub": field,
                                "lang": primary_lang,
                                "rate": rate,
                                "cleaned": cleaned,
                                "voice": voice,
                                "filename": filename,
                                "mkey": mkey,
                                "content_hash": content_hash,
                                "existing_hash": existing_hash,
                                "want_timing": want_timing,
                                "primary_lang": primary_lang
                            })
            # story_XXX повністю оброблено вище — переходимо до наступної
            # картки, без generic циклу нижче.
            continue

        if internal_cat == "story_task":
            # ── Mündliche Prüfung Teil 1, умови завдань (var STORY_TASK):
            # єдиний тип поля на всю картку (questions[]) — завжди голос
            # екзаменатора, без per-field розгалуження, як у "story" вище.
            if primary_lang in audio_config:
                voice = resolve_character_voice(characters_list, STORY_EXAMINER_PERSONA_ID, primary_lang)
                if not voice:
                    voice = get_voice_id("story", "post", primary_lang)
                rates = audio_config.get(primary_lang, ["100"])

                for field in story_task_fields(item):
                    field_obj = story_task_field_text(item, field)
                    text = field_obj.get(primary_lang) if isinstance(field_obj, dict) else None
                    if text is None: continue
                    if isinstance(text, str) and not text.strip(): continue

                    cleaned = clean_text(text, primary_lang)
                    if not cleaned:
                        continue

                    want_timing = field_wants_timing("story", field, primary_lang, primary_lang)

                    for rate in rates:
                        filename = f"{item_id}_{field}_{primary_lang}_{rate}.mp3"
                        mkey = f"{course}/{primary_lang}/{rate}/{cat_lower}/{item_id}_{field}_{primary_lang}_{rate}"

                        content_hash = compute_content_hash(cleaned, voice, rate)
                        existing_value = manifest_data.get(mkey)
                        existing_hash = manifest_hash_part(existing_value)

                        if existing_value != manifest_value(content_hash, want_timing, trim_wanted(course, internal_cat)):
                            tasks.append({
                                "id": item_id,
                                "course": course,
                                "audio_base": audio_base,
                                "internal_cat": internal_cat,
                                "cat_lower": cat_lower,
                                "sub": field,
                                "lang": primary_lang,
                                "rate": rate,
                                "cleaned": cleaned,
                                "voice": voice,
                                "filename": filename,
                                "mkey": mkey,
                                "content_hash": content_hash,
                                "existing_hash": existing_hash,
                                "want_timing": want_timing,
                                "primary_lang": primary_lang
                            })
            # story_task_XXX повністю оброблено вище — переходимо до
            # наступної картки, без generic циклу нижче.
            continue

        if internal_cat == "email":
            # ── E-Mail: окрема гілка, той самий принцип, що forum щойно
            # вище, — лише голос обирається ЗАЛЕЖНО ВІД ПОЛЯ, а не один
            # раз на всю картку: mail_boss/mail_client — кожен резолвить
            # СВОГО персонажа через власне поле "name" (characters.js,
            # запасний варіант — VOICE_MAPPING["email"], якщо персонажа
            # не знайдено), а parts (відповідь компанії) — голос
            # card['name'], як і forum. Лише PRIMARY_LANG (той самий
            # принцип, що forum/redemittel/sprachbau).
            if primary_lang in audio_config:
                persona_id = item.get("name")
                reply_voice = resolve_character_voice(characters_list, persona_id, primary_lang)
                if not reply_voice:
                    reply_voice = get_voice_id("email", "reply", primary_lang)
                rates = audio_config.get(primary_lang, ["100"])

                for field in eml_fields(item):
                    field_obj = eml_field_text(item, field)
                    text = field_obj.get(primary_lang) if isinstance(field_obj, dict) else None
                    if text is None: continue
                    if isinstance(text, str) and not text.strip(): continue

                    cleaned = clean_text(text, primary_lang)
                    if not cleaned:
                        continue

                    if field in ("mail_boss", "mail_client"):
                        # mail_boss/mail_client тепер несуть власне "name"
                        # (id персонажа з characters.js, той самий принцип,
                        # що card['name'] для reply вище) — резолвимо його
                        # ТАК САМО, щоб голос відповідав статі/особі
                        # реального автора листа. VOICE_MAPPING["email"]
                        # (фіксований "чужий" голос) лишається лише
                        # запасним варіантом — для старих карток без
                        # "name" або якщо вказаного персонажа ще нема в
                        # characters.js для потрібної мови.
                        letter_persona_id = field_obj.get("name") if isinstance(field_obj, dict) else None
                        voice = resolve_character_voice(characters_list, letter_persona_id, primary_lang)
                        if not voice:
                            voice = get_voice_id("email", field, primary_lang)
                    else:
                        voice = reply_voice

                    want_timing = field_wants_timing("email", field, primary_lang, primary_lang)

                    for rate in rates:
                        filename = f"{item_id}_{field}_{primary_lang}_{rate}.mp3"
                        mkey = f"{course}/{primary_lang}/{rate}/{cat_lower}/{item_id}_{field}_{primary_lang}_{rate}"

                        content_hash = compute_content_hash(cleaned, voice, rate)
                        existing_value = manifest_data.get(mkey)
                        existing_hash = manifest_hash_part(existing_value)

                        if existing_value != manifest_value(content_hash, want_timing, trim_wanted(course, internal_cat)):
                            tasks.append({
                                "id": item_id,
                                "course": course,
                                "audio_base": audio_base,
                                "internal_cat": internal_cat,
                                "cat_lower": cat_lower,
                                "sub": field,
                                "lang": primary_lang,
                                "rate": rate,
                                "cleaned": cleaned,
                                "voice": voice,
                                "filename": filename,
                                "mkey": mkey,
                                "content_hash": content_hash,
                                "existing_hash": existing_hash,
                                "want_timing": want_timing,
                                "primary_lang": primary_lang
                            })
            # email_XXX повністю оброблено вище (mail_boss/mail_client+
            # parts, лише primary_lang) — переходимо до наступної
            # картки, без generic циклу нижче (розрахований на
            # top-level поля картки, яких email-картка в такому вигляді
            # не має).
            continue

        # redemittel (dlg_XXX) може мати змінну кількість реплік у ОДНІЙ
        # картці (q, a, q1, a1, q2, a2, ...) — на відміну від vocab/
        # sprachbau, де набір полів завжди фіксований, тут список
        # обчислюється по факту наявних полів (redemittel_fields).
        fields = redemittel_fields(item) if internal_cat == "redemittel" else fields_map[internal_cat]

        for field in fields:
            field_obj = item.get(field)
            if isinstance(field_obj, dict):
                for lang, text in field_obj.items():
                    # AUDIO_CONFIG визначає, ЯКІ мови курс озвучує взагалі —
                    # не лише на яких швидкостях. Раніше цей чек був відсутній:
                    # цикл проходив по мовних КЛЮЧАХ САМОЇ КАРТКИ (term/short/def
                    # завжди мають усі 4 мови як ключі, навіть якщо курс
                    # свідомо озвучує лише частину), а не по AUDIO_CONFIG —
                    # тож будь-яка мова з непорожнім текстом у картці
                    # озвучувалась, незалежно від того, що написано в
                    # AUDIO_CONFIG.
                    if lang not in audio_config: continue
                    # Діалоги (dlg_XXX) — аудіо генерується ВИКЛЮЧНО мовою
                    # primary_lang курсу. Переклад іншими мовами лишається
                    # текстом на екрані (без озвучення) — так само, як уже
                    # й так було для distractors/gram.word нижче: слухове
                    # тренування має сенс лише мовою, яку вивчають, а
                    # озвучення діалогу всіма 4 мовами (як vocab/sprachbau)
                    # лише роздуває обсяг генерації без користі для навчання.
                    if internal_cat == "redemittel" and lang not in learn_langs: continue
                    # Sprachbausteine (sbs_XXX) — той самий принцип: лише
                    # primary_lang. Це вправа на граматичну форму МОВОЮ, яку
                    # вивчають (типовий формат іспиту telc B2) — озвучення
                    # sentence/answer/explanation іншими 3 мовами так само не
                    # несе навчальної користі, лише роздуває обсяг генерації.
                    if internal_cat == "sprachbau" and lang not in learn_langs: continue
                    if text is None: continue
                    if isinstance(text, str) and not text.strip(): continue
                    if isinstance(text, list) and not text: continue

                    # Sprachbau 'sentence' містить буквальний плейсхолдер
                    # {{BLANK}} замість пропуску — клієнт (index.html)
                    # підставляє туди правильну відповідь ТІЄЇ Ж мови перед
                    # озвученням (sbA(card, lang)). Без цієї підстановки
                    # TTS буквально прочитав би слово "BLANK" замість
                    # речення з відповіддю.
                    if internal_cat == "sprachbau" and field == "sentence" and "{{BLANK}}" in text:
                        answer_obj = item.get("answer") or {}
                        answer_text = answer_obj.get(lang) or answer_obj.get(primary_lang) or ""
                        text = text.replace("{{BLANK}}", answer_text)

                    cleaned = clean_text(text, lang)
                    if not cleaned:
                        continue

                    if internal_cat == "redemittel":
                        if field in ("task", "goal") or field.startswith(("narrator_", "ask_")):
                            # Контекст ПЕРЕД діалогом — НЕ репліка q чи a,
                            # тож не резолвимо через name_q/name_a (це дало
                            # б хибне "startswith('q')==False → роль a" і
                            # озвучило вступ голосом ДРУГОГО співрозмовника).
                            # Дикторка з characters.js; нема для мови — голос з VOICE_MAPPING.
                            voice = (resolve_narrator_voice(characters_list, lang)
                                     or get_voice_id(internal_cat, "task", lang))
                        else:
                            # 'q','q1','q2',... озвучує персонаж з name_q;
                            # 'a','a1','a2',... — персонаж з name_a. Голос
                            # шукаємо в CHARACTERS за (id, мова); якщо картка
                            # ще не має name_q/name_a або персонажа для цієї
                            # мови не описано — падаємо назад на дефолтний
                            # голос ролі з VOICE_MAPPING (стара поведінка).
                            role = "q" if field.startswith("q") else "a"
                            persona_id = item.get("name_q" if role == "q" else "name_a")
                            voice = resolve_character_voice(characters_list, persona_id, lang)
                            if not voice:
                                voice = get_voice_id(internal_cat, role, lang)
                    else:
                        voice = get_voice_id(internal_cat, field, lang)
                        # short мовою курсу тепер читає персонаж картки (варіант, як term);
                        # звичайний файл short — голосом за замовчуванням.
                    rates = audio_config.get(lang, ["100"])
                    spk_voice = None
                    if (internal_cat == "vocab" and lang in learn_langs and field in VOICED_FIELDS
                            and voices_wanted(course)):
                        spk_voice = card_field_voice(item, field, speakers[lang], lang)
                        if spk_voice:
                            voice = spk_voice[1]
                    if (internal_cat == "vocab" and lang in learn_langs
                            and spk_blocks_field(course, item, field, spk_voice)):
                        spk_blocked.append(f"{item_id} {field} {lang}")
                        continue

                    for rate in rates:
                        filename = f"{item_id}_{field}_{lang}_{rate}.mp3"
                        mkey = f"{course}/{lang}/{rate}/{cat_lower}/{item_id}_{field}_{lang}_{rate}"

                        content_hash = compute_content_hash(cleaned, voice, rate)
                        # Таймінг слів — лише для полів із CATEGORIES_WITH_TIMING
                        # (рішення генератора, не бази — див. коментар там), і
                        # лише для мов вивчення курсу (PRIMARY_LANG, PRIMARY_LANG_1);
                        # переклади іншими мовами ніхто не підсвічує.
                        want_timing = field_wants_timing(internal_cat, field, lang, learn_langs)
                        existing_value = manifest_data.get(mkey)
                        existing_hash = manifest_hash_part(existing_value)

                        # Генеруємо, якщо очікуване значення (хеш +, за
                        # потреби, позначка таймінгу) відрізняється від
                        # збереженого — це охоплює і NEW (ключа нема), і
                        # CHANGED (текст/голос змінився), і TIMING-BACKFILL
                        # (хеш той самий, але старий запис ще без позначки
                        # таймінгу — у всіх трьох випадках mp3 перегенеровується
                        # РАЗОМ з .words.json, з одного виклику синтезу — див.
                        # worker_task).
                        expected_value = manifest_value(content_hash, want_timing, trim_wanted(course, internal_cat))
                        if existing_value != expected_value:
                            task = {
                                "id": item_id,
                                "course": course,
                                "audio_base": audio_base,
                                "internal_cat": internal_cat,
                                "cat_lower": cat_lower,
                                "sub": field,
                                "lang": lang,
                                "rate": rate,
                                "cleaned": cleaned,
                                "voice": voice,
                                "filename": filename,
                                "mkey": mkey,
                                "content_hash": content_hash,
                                "existing_hash": existing_hash,
                                "want_timing": want_timing,
                                "primary_lang": primary_lang
                            }
                            if spk_voice:
                                task = voice_plain_task(task, manifest_data, spk_voice[0], expected_value)
                            if task:
                                tasks.append(task)
                        elif spk_voice:
                            register_voice_plain(course, lang, rate, cat_lower, item_id, field,
                                                 spk_voice[0], mkey, expected_value)

        # forms — словникові форми VOCAB-картки (дієслово: 3 ос. одн./Präteritum/
        # Perfekt; іменник: повна множина), поле card["forms"] = {"t":..., "v":[...]}.
        # Не мовний dict (як term/short/def), а один список німецьких рядків, тож
        # окрема гілка, як distractors нижче: лише мовою форм (FORMS_LANG курсу, а без неї —
        # PRIMARY_LANG; у SAP форми німецькі, хоч основна мова англійська), поле "forms",
        # текст = v через кому ("nimmt auf, nahm auf, hat aufgenommen"), голос —
        # як у vocab.term (VOICE_MAPPING["vocab"]["forms"] відсутній → беремо term).
        # Клієнт (index.html, playFormsAudio) шукає файл
        # <id>_forms_<lang>_<rate>.mp3 і показує кнопку 🔊 лише коли він є в манифесті.
        # Змінилися форми або голос term → інший хеш → автоматична перегенерація.
        if internal_cat == "vocab":
            forms_obj = item.get("forms")
            forms_v = forms_obj.get("v") if isinstance(forms_obj, dict) else None
            if isinstance(forms_v, list) and forms_v and forms_lang in audio_config:
                forms_text = ", ".join(str(x).strip() for x in forms_v if isinstance(x, str) and x.strip())
                cleaned = clean_text(forms_text, forms_lang)
                if cleaned:
                    field = "forms"
                    voice = get_voice_id("vocab", "term", forms_lang)
                    spk_voice = None
                    if field in VOICED_FIELDS and voices_wanted(course):
                        spk_voice = card_field_voice(item, field, speakers[forms_lang], forms_lang)
                        if spk_voice:
                            voice = spk_voice[1]
                    forms_rates = audio_config.get(forms_lang, ["100"])
                    if spk_blocks_field(course, item, field, spk_voice):
                        spk_blocked.append(f"{item_id} {field} {forms_lang}")
                        forms_rates = []
                    for rate in forms_rates:
                        filename = f"{item_id}_{field}_{forms_lang}_{rate}.mp3"
                        mkey = f"{course}/{forms_lang}/{rate}/{cat_lower}/{item_id}_{field}_{forms_lang}_{rate}"
                        content_hash = compute_content_hash(cleaned, voice, rate)
                        # Форми озвучуються автоматично (term → forms → short) з
                        # karaoke-підсвіткою по словах — потрібен таймінг (див.
                        # "forms" у CATEGORIES_WITH_TIMING). Один mp3 + один
                        # .words.json на всі форми картки. Старі записи без "+t"
                        # підуть на TIMING-BACKFILL.
                        want_timing = field_wants_timing("vocab", field, forms_lang, forms_lang)
                        existing_value = manifest_data.get(mkey)
                        existing_hash = manifest_hash_part(existing_value)
                        expected_value = manifest_value(content_hash, want_timing, trim_wanted(course, internal_cat))
                        if existing_value != expected_value:
                            task = {
                                "id": item_id,
                                "course": course,
                                "audio_base": audio_base,
                                "internal_cat": internal_cat,
                                "cat_lower": cat_lower,
                                "sub": field,
                                "lang": forms_lang,
                                "rate": rate,
                                "cleaned": cleaned,
                                "voice": voice,
                                "filename": filename,
                                "mkey": mkey,
                                "content_hash": content_hash,
                                "existing_hash": existing_hash,
                                "want_timing": want_timing,
                                "primary_lang": primary_lang
                            }
                            if spk_voice:
                                task = voice_plain_task(task, manifest_data, spk_voice[0], expected_value)
                            if task:
                                tasks.append(task)
                        elif spk_voice:
                            register_voice_plain(course, forms_lang, rate, cat_lower, item_id, field,
                                                 spk_voice[0], mkey, expected_value)

        # distractors — окрема гілка: на відміну від полів вище це ПРОСТИЙ
        # список рядків (завжди PRIMARY_LANG, без мовного dict), бо це
        # варіанти відповіді на вправу із заповненням пропуску в реченні
        # PRIMARY_LANG. Кожен елемент індексується окремо (distractors_1,
        # distractors_2...) замість мовного коду — лічильник у назві поля
        # грає ту саму роль, яку для інших полів грає lang.
        if internal_cat == "sprachbau":
            distractor_list = item.get("distractors")
            if isinstance(distractor_list, list) and primary_lang in audio_config:
                voice = get_voice_id(internal_cat, "distractors", primary_lang)
                rates = audio_config.get(primary_lang, ["100"])
                for idx, raw_text in enumerate(distractor_list, start=1):
                    cleaned = clean_text(raw_text, primary_lang)
                    if not cleaned:
                        continue
                    field = f"distractors_{idx}"
                    for rate in rates:
                        filename = f"{item_id}_{field}_{primary_lang}_{rate}.mp3"
                        mkey = f"{course}/{primary_lang}/{rate}/{cat_lower}/{item_id}_{field}_{primary_lang}_{rate}"

                        content_hash = compute_content_hash(cleaned, voice, rate)
                        # distractors — підписи кнопок (варіанти відповіді),
                        # не текст для читання/прослуховування — підсвічувати
                        # тут нічого, таймінг свідомо не генерується ніколи.
                        existing_value = manifest_data.get(mkey)
                        existing_hash = manifest_hash_part(existing_value)

                        if existing_value != manifest_value(content_hash, False, trim_wanted(course, internal_cat)):
                            tasks.append({
                                "id": item_id,
                                "course": course,
                                "audio_base": audio_base,
                                "internal_cat": internal_cat,
                                "cat_lower": cat_lower,
                                "sub": field,
                                "lang": primary_lang,
                                "rate": rate,
                                "cleaned": cleaned,
                                "voice": voice,
                                "filename": filename,
                                "mkey": mkey,
                                "content_hash": content_hash,
                                "existing_hash": existing_hash,
                                "want_timing": False,
                                "primary_lang": primary_lang
                            })

      if not_filled:
          print(f"  · Ще не наповнені картки (без spk) — поки не озвучую: {not_filled}.", flush=True)
      if spk_blocked:
          print(f"⚠ [{course}] Полів без голосу персонажа — НЕ озвучую: {len(spk_blocked)} "
                f"(напр. {'; '.join(spk_blocked[:5])}). Перевірте spk картки, characters.js і "
                f"TTS_VOICES_COURSES.", flush=True)
      _PRUNE_JOBS.append((course, raw_items))

      # Grammatik-Trainer — ОДИН файл на УНІКАЛЬНЕ слово курсу (не на
      # картку+поле!). Пул теми — 4-11 слів, використовує його кожна
      # VOCAB-картка цієї теми, тож без дедуплікації те саме слово
      # штампувалось би окремим файлом під кожну картку, де воно
      # зʼявляється (answer в одній, distractors_N в десятках інших) —
      # у результаті аудіо кнопок ставало більшим за весь інший контент
      # курсу. collect_gram_words() дедуплікує за текстом слова.
      if primary_lang in audio_config:
          gram_words = collect_gram_words(raw_items, primary_lang)
          if gram_words:
              voice = get_voice_id("gram", "word", primary_lang)
              rates = audio_config.get(primary_lang, ["100"])
              for raw_word in sorted(gram_words):
                  cleaned = clean_text(raw_word, primary_lang)
                  if not cleaned:
                      continue
                  slug = slugify_word(cleaned)
                  for rate in rates:
                      filename = f"gram_word_{slug}_{primary_lang}_{rate}.mp3"
                      mkey = f"{course}/{primary_lang}/{rate}/gram/gram_word_{slug}_{primary_lang}_{rate}"

                      content_hash = compute_content_hash(cleaned, voice, rate)
                      # gram_word — завжди одне слово: підсвічувати нíчого,
                      # таймінг тут свідомо не генерується ніколи.
                      existing_value = manifest_data.get(mkey)
                      existing_hash = manifest_hash_part(existing_value)

                      if existing_value != manifest_value(content_hash, False, trim_wanted(course, "gram")):
                          tasks.append({
                              "id": f"gram_word_{slug}",
                              "course": course,
                              "audio_base": audio_base,
                              "internal_cat": "gram",
                              "cat_lower": "gram",
                              "sub": "word",
                              "lang": primary_lang,
                              "rate": rate,
                              "cleaned": cleaned,
                              "voice": voice,
                              "filename": filename,
                              "mkey": mkey,
                              "content_hash": content_hash,
                              "existing_hash": existing_hash,
                              "want_timing": False,
                              "primary_lang": primary_lang
                          })
              print(f"  · Grammatik-Trainer: {len(gram_words)} унікальних слів на кнопках (замість карток×полів).", flush=True)

    # ── Порядок генерації ────────────────────────────────────────
    # 1) Уся мова PRIMARY_LANG курсу — від найбільшої швидкості з
    #    AUDIO_CONFIG до найменшої (якщо задано кілька швидкостей).
    # 2) Потім решта мов курсу — за тим самим принципом (кожна мова:
    #    від найбільшої швидкості до найменшої).
    # 3) Курси йдуть у порядку списку COURSES (як і раніше — порядок
    #    курсів природно зберігається, бо сортування стабільне).
    # Але НАЙПЕРШЕ — пріоритет: спочатку файли, яких у маніфесті ще немає
    # (NEW) або чий текст/голос змінився (CHANGED) — без них користувач
    # не чує картку або чує стару версію. Лише потім — покращення файлів,
    # які вже є й звучать правильно (той самий хеш, бракує лише позначки):
    # обрізання тиші (TRIM) і догенерування таймінгу (TIMING-BACKFILL).
    # Тож увімкнене обрізання для великого курсу не затримує нові картки.
    course_order = {course: idx for idx, course in enumerate(COURSES)}
    lang_rank_by_course = {
        course: {lang: i for i, lang in enumerate(order)}
        for course, order in course_lang_order.items()
    }

    def is_upgrade_only(t):
        existing = t.get("existing_hash")
        return existing is not None and existing == t.get("content_hash")

    def sort_key(t):
        rank_map = lang_rank_by_course.get(t["course"], {})
        return (
            1 if is_upgrade_only(t) else 0,
            course_order.get(t["course"], 999),
            rank_map.get(t["lang"], 999),
            -int(t["rate"])
        )

    # Перехід зі старої схеми голосів: спершу копії готових варіантів (без синтезу), потім
    # прибирання варіантів, чиї звичайні файли вже актуальні. Копії без джерела — на синтез.
    tasks.extend(run_voice_copies())
    run_variant_prunes()
    # Копії й прибирання дають тисячі файлів у черзі R2 — заливаємо їх одразу, до синтезу,
    # з часом, розрахованим на їхню кількість. Інакше вся ця гора йшла б із першою пачкою
    # синтезу (20 файлів) і не вкладалась би в її таймаут. Невдача не зупиняє прогін:
    # черга лишається й піде з наступними пачками або у фінальному збереженні.
    if STORAGE != 'git' and (len(_R2_PENDING_FILES) + len(_R2_PENDING_DELETES)) > COMMIT_LIMIT * 5:
        print(f"— [R2] Заливаю наперед: {len(_R2_PENDING_FILES)} файлів, {len(_R2_PENDING_MANIFESTS)} маніфестів, "
              f"видалення {len(_R2_PENDING_DELETES)} файлів...", flush=True)
        try:
            save_batch(0)
        except Exception as e:
            print(f"⚠️  Заливка наперед ({STORAGE}) не вдалася: {e} — повторимо з пачками синтезу.", flush=True)

    tasks.sort(key=sort_key)

    total_tasks = len(tasks)
    print(f"Знайдено нових/змінених завдань для генерації: {total_tasks}", flush=True)
    if tasks:
        upgrades = sum(1 for t in tasks if is_upgrade_only(t))
        print(f"  · спершу нові й змінені: {total_tasks - upgrades}; "
              f"потім покращення наявних (TRIM / TIMING-BACKFILL): {upgrades}", flush=True)
    if not tasks:
        print("Всі файли синхронізовані з manifest.json.", flush=True)
        if _R2_PENDING_MANIFESTS or _R2_PENDING_FILES or _PRUNED_TOTAL:
            save_batch(0)   # лише перебудовані index.json (див. ManifestStore.__init__)
        r2_cleanup_orphans()
        return

    semaphore = asyncio.Semaphore(WORKERS)
    lock = asyncio.Lock()
    stats = {
        "generated": 0, "batch_counter": 0, "processed_tasks": 0,
        "failed": 0, "failed_mkeys": [],
        # Лічильник провалів ПІДРЯД (обнуляється при кожному успіху) і
        # прапорець дострокової зупинки прогону — див. CONSECUTIVE_FAILURE_LIMIT
        # та коментарі у worker_task().
        "consecutive_failures": 0, "stop_requested": False, "stop_reason": None,
    }

    # Скасування запуску (кнопка «Cancel workflow» у GitHub Actions шле SIGINT, через ~7,5с —
    # SIGTERM, ще через ~2,5с — SIGKILL; локально те саме дає Ctrl+C). Раніше сигнал не
    # оброблявся осмислено: скрипт міг дописувати прогін аж до SIGKILL, а то й зовсім не
    # реагувати, поки синхронний git-виклик блокував event loop. Тепер: перший сигнал
    # скасовує ВСІ завдання, прибирає напівзаписані файли й завершує процес за секунди.
    # Git тут свідомо НЕ запускаємо (часу до SIGKILL замало, а обірваний commit лишив би
    # .git/index.lock) — уже згенероване на диску підхопить крок workflow «Save progress
    # after cancel» (див. gen_audio.yml), а проміжні коміти пачками вже в репозиторії.
    handles = [asyncio.ensure_future(worker_task(t, semaphore, stats, lock, total_tasks)) for t in tasks]
    cancel_state = {"signal": None}

    def _on_signal(signame):
        if cancel_state["signal"]:
            return
        cancel_state["signal"] = signame
        stats["stop_requested"] = True
        stats["stop_reason"] = f"отримано {signame} (запуск скасовано)"
        print(f"🛑 Отримано {signame} — скасовую завдання...", flush=True)
        for h in handles:
            h.cancel()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _on_signal, sig.name)
        except (NotImplementedError, RuntimeError, ValueError):
            pass   # напр. Windows — лишається стандартна поведінка KeyboardInterrupt

    results = await asyncio.gather(*handles, return_exceptions=True)

    if not cancel_state["signal"]:
        # return_exceptions=True потрібен лише для чистого скасування; справжні помилки воркерів
        # (які раніше обривали прогін видимим ❌) не мусять зникнути безслідно.
        for r in results:
            if isinstance(r, BaseException) and not isinstance(r, asyncio.CancelledError):
                raise r

    if cancel_state["signal"]:
        print(f"🛑 Зупинено ({cancel_state['signal']}). Збережено на диску: {stats['generated']} файлів "
              f"(у манифесті; закомічені пачки вже в репозиторії, решту підхопить крок збереження "
              f"після скасування або наступний запуск).", flush=True)
        sys.exit(130)

    # Фінальний коміт/пуш спрацьовує ОДНАКОВО незалежно від того, чи прогін
    # дійшов до кінця списку завдань природно, чи зупинився достроково через
    # fail-fast (stop_requested) — усе згенероване й записане в manifest.json
    # до моменту зупинки має бути збережено в репозиторії, а не загублене на
    # диску ефемерного runner'а.
    # Варіанти, чиї звичайні файли синтезовано щойно, — тепер дублі: прибираємо одразу.
    if not cancel_state["signal"]:
        run_variant_prunes()
    if stats["batch_counter"] > 0 or _R2_PENDING_FILES or _R2_PENDING_MANIFESTS or _PRUNED_TOTAL:
        try:
            save_batch(stats["batch_counter"])
        except Exception as e:
            print(f"❌ Фінальне збереження ({STORAGE}) не вдалося: {e}", flush=True)
            print("   Аудіофайли й записи manifest.json цієї пачки НЕ потрапили в сховище", flush=True)
            print("   (лишились би лише на диску ефемерного runner'а і загубились би без сліду).", flush=True)
            sys.exit(1)

    # Пошук мертвих файлів — лише після повного й успішного прогону: на цей момент усе
    # згенероване вже в R2, а маніфести актуальні.
    if not stats["stop_requested"]:
        r2_cleanup_orphans()

    if stats["stop_requested"]:
        print(f"🛑 Прогін зупинено достроково: {stats['stop_reason']}", flush=True)
        print(f"   Збережено (закомічено) до зупинки: {stats['generated']} файлів.", flush=True)
        print(f"   Решта завдань не оброблялась — запустіть скрипт ще раз пізніше, "
              f"він продовжить з того місця (manifest.json вже враховує зроблене).", flush=True)
        sys.exit(1)

    print(f"🎉 Роботу завершено! Згенеровано та внесено в маніфест: {stats['generated']} файлів.", flush=True)
    if stats["failed"] > 0:
        print(f"⚠️  Не вдалося згенерувати {stats['failed']} файл(ів) навіть після {RETRY_ATTEMPTS} спроб — запустіть скрипт ще раз, він доробить лише їх:", flush=True)
        for mkey in stats["failed_mkeys"]:
            print(f"   · {mkey}", flush=True)
            print(f"       причина: {stats.get('failed_reasons', {}).get(mkey, '—')}", flush=True)
        sys.exit(1)

if __name__ == "__main__":
    asyncio.run(main())
