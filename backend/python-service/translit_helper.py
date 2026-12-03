"""
Text helpers for voter-roll extraction:
  - cleaning of names / booth info / gender
  - English -> Kannada conversion

Kannada conversion is done ONCE per unique word, in batches:
  - person names  -> phonetic transliteration (Google Input Tools), so a name is
                     never "translated" by meaning
  - sentences     -> Google Translate (booth / section headers)
Results are cached in memory and on disk (translit_cache_kn.json), so names
seen before cost nothing on later runs.

kannada_overrides.json (same folder) holds spellings you want to fix by hand:
  {"devidas": "ದೇವಿದಾಸ್"}
An entry there always wins over the automatic spelling, for every later run.
"""

import difflib
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait

try:
    from deep_translator import GoogleTranslator
    TRANSLATOR_AVAILABLE = True
except Exception:  # pragma: no cover - optional dependency
    GoogleTranslator = None
    TRANSLATOR_AVAILABLE = False


def _env_flag(name, default):
    return os.getenv(name, str(default)).strip().lower() in ('1', 'true', 'yes', 'on')


class TranslitHelper:
    # Kannada has its own cache file: the older translit_cache.json holds Marathi.
    CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'translit_cache_kn.json')
    TRANSLATE_URL = 'https://translate.googleapis.com/translate_a/single'
    INPUT_TOOLS_LANG = 'kn-t-i0-und'   # Kannada transliteration
    TARGET_LANG = 'kn'
    SCRIPT_RE = re.compile(r'[\u0C80-\u0CFF]')
    INPUT_TOOLS_URL = 'https://inputtools.google.com/request'
    BATCH_SIZE = 40          # words per transliteration request
    MAX_PARALLEL = 4         # parallel transliteration requests

    # Letters used as initials ("S. K. Patil")
    INITIALS = {
        'a': 'ಎ', 'b': 'ಬಿ', 'c': 'ಸಿ', 'd': 'ಡಿ', 'e': 'ಇ', 'f': 'ಎಫ್', 'g': 'ಜಿ',
        'h': 'ಎಚ್', 'i': 'ಐ', 'j': 'ಜೆ', 'k': 'ಕೆ', 'l': 'ಎಲ್', 'm': 'ಎಂ', 'n': 'ಎನ್',
        'o': 'ಒ', 'p': 'ಪಿ', 'q': 'ಕ್ಯೂ', 'r': 'ಆರ್', 's': 'ಎಸ್', 't': 'ಟಿ', 'u': 'ಯು',
        'v': 'ವಿ', 'w': 'ಡಬ್ಲ್ಯೂ', 'x': 'ಎಕ್ಸ್', 'y': 'ವೈ', 'z': 'ಝಡ್',
    }
    GENDER_KANNADA = {'Male': 'ಪುರುಷ', 'Female': 'ಮಹಿಳೆ', 'Third Gender': 'ತೃತೀಯ ಲಿಂಗಿ'}

    OVERRIDES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'kannada_overrides.json')
    _overrides = {}         # english word (lower) -> kannada, set by hand
    _overrides_mtime = None
    _word_cache = {}        # english word (lower) -> kannada
    _text_cache = {}        # english sentence -> kannada
    _cache_loaded = False
    _cache_dirty = False
    _lock = threading.Lock()

    # ------------------------------------------------------------------ cache
    @classmethod
    def translation_enabled(cls):
        return _env_flag('TRANSLATION_ENABLED', True)

    @classmethod
    def _load_cache(cls):
        with cls._lock:
            if cls._cache_loaded:
                return
            cls._cache_loaded = True
            try:
                with open(cls.CACHE_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                cls._word_cache.update(data.get('words', {}))
                cls._text_cache.update(data.get('texts', {}))
            except Exception:
                pass

    @classmethod
    def _load_overrides(cls):
        """Read kannada_overrides.json again whenever the file has been edited."""
        try:
            mtime = os.path.getmtime(cls.OVERRIDES_FILE)
        except OSError:
            return
        if mtime == cls._overrides_mtime:
            return
        try:
            with open(cls.OVERRIDES_FILE, 'r', encoding='utf-8-sig') as f:
                data = json.load(f)
            loaded = {str(k).strip().lower(): str(v).strip() for k, v in data.items()
                      if str(k).strip() and str(v).strip() and not str(k).startswith('_')}
            with cls._lock:
                cls._overrides = loaded
                cls._overrides_mtime = mtime
        except Exception as e:
            print(f'kannada_overrides.json could not be read: {e}')

    @classmethod
    def _kannada_word(cls, word):
        """Kannada spelling of one English word, or None when it is not known yet."""
        w = word.lower()
        if w in cls._overrides:
            return cls._overrides[w]
        if len(w) == 1:
            return cls.INITIALS.get(w)
        return cls._word_cache.get(w)

    @classmethod
    def save_cache(cls):
        with cls._lock:
            if not cls._cache_dirty:
                return
            try:
                tmp = cls.CACHE_FILE + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump({'words': cls._word_cache, 'texts': cls._text_cache}, f, ensure_ascii=False)
                os.replace(tmp, cls.CACHE_FILE)
                cls._cache_dirty = False
            except Exception:
                pass

    # -------------------------------------------------------- transliteration
    @classmethod
    def _input_tools_request(cls, words, spellings=None):
        """
        Transliterate a list of lowercase words in ONE request. Returns {word: kannada}.
        `spellings` may give the text to send for a word when it differs from the word.
        Raises when the service does not answer properly (so the caller can retry).
        """
        sent = [(spellings or {}).get(w, w) for w in words]
        query = urllib.parse.urlencode({
            'text': ','.join(sent), 'itc': cls.INPUT_TOOLS_LANG, 'num': 3,
            'cp': 0, 'cs': 1, 'ie': 'utf-8', 'oe': 'utf-8',
        })
        req = urllib.request.Request(cls.INPUT_TOOLS_URL + '?' + query, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode('utf-8'))
        if not payload or payload[0] != 'SUCCESS':
            raise RuntimeError('transliteration service refused the request')
        entries = payload[1]
        if len(entries) == len(words):
            pairs = list(zip(words, entries))
        else:  # segmentation differed: only trust exact matches
            back = {text: word for word, text in zip(words, sent)}
            pairs = [(back[entry[0]], entry) for entry in entries if entry and entry[0] in back]
        out = {}
        for word, entry in pairs:
            if entry and len(entry) > 1 and entry[1]:
                value = entry[1][0]                         # Google's first suggestion
                if cls._is_clean(value):
                    out[word] = value
        return out

    @classmethod
    def _is_clean(cls, value):
        """A usable Kannada spelling: Kannada letters, no Latin letters or digits left in it."""
        return bool(value) and bool(cls.SCRIPT_RE.search(value)) and not re.search(r'[A-Za-z0-9]', value)

    @classmethod
    def _transliterate_batch(cls, words, spellings=None):
        for attempt in range(3):
            try:
                return cls._input_tools_request(words, spellings)
            except Exception:
                time.sleep(0.4 * (attempt + 1))
        return None                                         # service not reachable

    _no_spelling = set()    # words the service has no clean Kannada spelling for (this run of the server)

    @classmethod
    def _ensure_words(cls, words):
        """Make sure every word (lowercase, alphabetic) is in the word cache."""
        cls._load_cache()
        missing = sorted({w for w in words
                          if len(w) > 1 and w not in cls._word_cache and w not in cls._no_spelling})
        if not missing or not cls.translation_enabled():
            return
        batches = [missing[i:i + cls.BATCH_SIZE] for i in range(0, len(missing), cls.BATCH_SIZE)]
        with ThreadPoolExecutor(max_workers=min(cls.MAX_PARALLEL, len(batches))) as pool:
            results = list(pool.map(cls._transliterate_batch, batches))
        found, answered = {}, set()
        for batch, res in zip(batches, results):
            if res is not None:
                found.update(res)
                answered.update(batch)

        # Second chance, one word per request, for anything a batch did not
        # return. A 'w' is the usual reason ("Kawde"), so such a word is asked
        # again in the spelling Kannada readers expect.
        leftovers = [w for w in answered if w not in found]
        unspellable = set()
        if leftovers and len(leftovers) <= 200:
            def second_chance(word):
                respell = {word: word.replace('w', 'v')} if 'w' in word else None
                return word, cls._transliterate_batch([word], respell)
            with ThreadPoolExecutor(max_workers=cls.MAX_PARALLEL) as pool:
                for word, res in pool.map(second_chance, leftovers):
                    if res:
                        found.update(res)
                    elif res is not None:
                        unspellable.add(word)               # answered, but nothing usable

        with cls._lock:
            if found:
                cls._word_cache.update(found)
                cls._cache_dirty = True
            cls._no_spelling.update(unspellable)            # do not ask again in this run

    @classmethod
    def warm_names(cls, names):
        """Fetch the Kannada spelling of every word in these names into the cache."""
        if not cls.translation_enabled():
            return
        words = set()
        for n in names:
            words.update(w.lower() for w in re.findall(r'[A-Za-z]+', str(n)))
        cls._ensure_words(words)

    @classmethod
    def transliterate_names(cls, names):
        """
        English person names -> Kannada script, phonetic.
        Takes any iterable of names, returns {name: kannada}. Unique words are
        looked up once, in batched requests.
        """
        names = [n for n in set(names) if n and str(n).strip()]
        if not names:
            return {}
        if not cls.translation_enabled():
            return {n: '' for n in names}

        words = set()
        for n in names:
            words.update(w.lower() for w in re.findall(r'[A-Za-z]+', n))
        cls._ensure_words(words)
        cls._load_overrides()

        def convert(match):
            return cls._kannada_word(match.group(0)) or match.group(0)

        return {n: re.sub(r'[A-Za-z]+', convert, n) for n in names}

    # ------------------------------------------------------------ translation
    @classmethod
    def _google_translate(cls, text):
        """Sentence translation through Google's JSON endpoint."""
        query = urllib.parse.urlencode({'client': 'gtx', 'sl': 'en', 'tl': cls.TARGET_LANG, 'dt': 't', 'q': text})
        req = urllib.request.Request(cls.TRANSLATE_URL + '?' + query, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode('utf-8'))
        return ''.join(part[0] for part in payload[0] if part and part[0]).strip()

    @classmethod
    def _deep_translate(cls, text):
        """Second route (deep-translator), used when the first one is refused."""
        if not TRANSLATOR_AVAILABLE:
            return None
        return GoogleTranslator(source='en', target=cls.TARGET_LANG).translate(text)

    @classmethod
    def translate_texts(cls, texts):
        """English sentences (booth / section headers) -> Kannada. Returns {text: kannada}."""
        texts = [t for t in set(texts) if t and len(str(t).strip()) >= 2]
        if not texts:
            return {}
        if not cls.translation_enabled():
            return {t: '' for t in texts}
        cls._load_cache()

        def translate_one(text):
            if text in cls._text_cache:
                return text, cls._text_cache[text]
            for translate in (cls._google_translate, cls._deep_translate):
                try:
                    result = translate(text)
                except Exception:
                    result = None
                if result and cls.SCRIPT_RE.search(result):
                    with cls._lock:
                        cls._text_cache[text] = result
                        cls._cache_dirty = True
                    return text, result
            return text, None

        # Sentence translation gets a few seconds at most; whatever is not back
        # by then (rate limit, no internet) is handled by the fallback below.
        results = {t: None for t in texts}
        pool = ThreadPoolExecutor(max_workers=min(4, len(texts)))
        futures = [pool.submit(translate_one, t) for t in texts]
        done, _ = wait(futures, timeout=cls.TRANSLATE_TIMEOUT_SECONDS)
        for fut in done:
            try:
                text, value = fut.result()
                results[text] = value
            except Exception:
                pass
        pool.shutdown(wait=False, cancel_futures=True)

        # Anything Google Translate could not do: known labels + phonetic transliteration
        failed = [t for t, v in results.items() if v is None]
        if failed:
            prepared = {t: cls._apply_header_phrases(t) for t in failed}
            words = set()
            for value in prepared.values():
                words.update(w.lower() for w in re.findall(r'[A-Za-z]+', value))
            cls._ensure_words(words)
            cls._load_overrides()
            for t, value in prepared.items():
                results[t] = re.sub(r'[A-Za-z]+', lambda m: cls._kannada_word(m.group(0)) or m.group(0), value)
        return results

    # Fixed wording of roll headers, used when sentence translation is unavailable
    HEADER_PHRASES = [
        (r'Assembly Constituency No\.? and Name', 'ವಿಧಾನಸಭಾ ಕ್ಷೇತ್ರದ ಸಂಖ್ಯೆ ಮತ್ತು ಹೆಸರು'),
        (r'Section No\.? and Name', 'ವಿಭಾಗದ ಸಂಖ್ಯೆ ಮತ್ತು ಹೆಸರು'),
        (r'Polling Station Name', 'ಮತಗಟ್ಟೆಯ ಹೆಸರು'),
        (r'Polling Station Address', 'ಮತಗಟ್ಟೆಯ ವಿಳಾಸ'),
        (r'Polling Station', 'ಮತಗಟ್ಟೆ'),
        (r'Part No\.?', 'ಭಾಗ ಸಂಖ್ಯೆ'),
        (r'\bEast\b', 'ಪೂರ್ವ'), (r'\bWest\b', 'ಪಶ್ಚಿಮ'), (r'\bNorth\b', 'ಉತ್ತರ'), (r'\bSouth\b', 'ದಕ್ಷಿಣ'),
        (r'\bCentral\b', 'ಕೇಂದ್ರ'), (r'\bGovernment\b', 'ಸರ್ಕಾರಿ'),
        (r'\bHigher Primary School\b', 'ಹಿರಿಯ ಪ್ರಾಥಮಿಕ ಶಾಲೆ'), (r'\bPrimary School\b', 'ಪ್ರಾಥಮಿಕ ಶಾಲೆ'),
        (r'\bHigh School\b', 'ಪ್ರೌಢಶಾಲೆ'), (r'\bSchool\b', 'ಶಾಲೆ'), (r'\bCollege\b', 'ಕಾಲೇಜು'),
        (r'\bRoom No\.?', 'ಕೊಠಡಿ ಸಂಖ್ಯೆ'), (r'\band\b', 'ಮತ್ತು'),
    ]
    TRANSLATE_TIMEOUT_SECONDS = 6

    @classmethod
    def _apply_header_phrases(cls, text):
        for pattern, kannada in cls.HEADER_PHRASES:
            text = re.sub(pattern, kannada, text, flags=re.IGNORECASE)
        return text

    @classmethod
    def translate_to_kannada(cls, text):
        """Single-value convenience wrapper (sentence translation)."""
        if not text or len(str(text).strip()) < 2:
            return ''
        text = str(text).strip()
        return cls.translate_texts([text]).get(text, text)

    # --------------------------------------------------------------- cleaning
    @staticmethod
    def clean_person_name(text):
        """
        Light cleaning for a name that was already isolated by its label:
        keep letters and name punctuation, drop everything else, Title Case.
        """
        if not text:
            return ''
        text = re.sub(r'[A-Za-z]{2,4}\s*[0-9]{6,8}', ' ', text)      # EPIC number bleeding in
        text = re.sub(r"[^A-Za-z\s.'\-]", ' ', text)
        words = []
        for word in text.split():
            word = word.strip("-'")
            if not re.search(r'[A-Za-z]', word):
                continue
            words.append(word.capitalize())
        return ' '.join(words).strip(" .-'")

    @staticmethod
    def sanitize_name(text, is_relative=False):
        """
        Heavier cleaning for text taken from a drawn field box (label, photo text
        or neighbouring fields may be inside the box).
        """
        if not text:
            return ''
        if ':' in text:
            text = text.rsplit(':', 1)[-1].strip()

        anchor = re.search(r"\b(Name|Nam|Nav|Nan|Nom|Narn|Nim|Naro|Nare)['s\s]*[:\-;|]", text, flags=re.IGNORECASE)
        if anchor:
            text = text[anchor.end():].strip()
        else:
            anchor = re.search(r'^(Name|Nam|Nav|Nan|Nom|Narn|Nim|Naro|Nare)\b\s+', text, flags=re.IGNORECASE)
            if anchor:
                text = text[anchor.end():].strip()

        text = text.replace('|', '')
        text = re.sub(r'[A-Za-z]{2,4}\s*[0-9]{6,8}', '', text)

        labels = (r"^(?:Father|Husband|Mother|Relative|Other|Name|Falher|Fusband|Fusbanda)'?\s*s?\s*"
                  r"(?:Name|Nav|Nam)?\s*(?:is)?\s*[:\-.|\\/ ]*")
        text = re.sub(labels, '', text, flags=re.IGNORECASE).strip()

        for junk in (r'\b(?:Phoate|Phote|Pnote|Pinoie|Fnote|Cnoto)\s*(?:Nat|Not)?\b',
                     r'\bPhoto\s*(?:Not\s*)?(?:Available)?\b', r'\bAvailable\b'):
            text = re.sub(junk, '', text, flags=re.IGNORECASE).strip()

        for marker in (r'\bHouse\b', r'\bAge\b', r'\bGender\b', r'\bH\.? ?No\b'):
            match = re.search(marker, text, flags=re.IGNORECASE)
            if match:
                text = text[:match.start()].strip()

        return TranslitHelper.clean_person_name(text)

    @staticmethod
    def map_gender(text):
        """Map a (possibly misread) gender value to Male / Female / Third Gender."""
        if not text:
            return ''
        t = re.sub(r'[^A-Z]', ' ', str(text).strip().upper())
        t = ' '.join(t.split())
        if not t:
            return ''
        if 'THIRD' in t or 'TRANS' in t:
            return 'Third Gender'
        if any(k in t for k in ('FEMALE', 'FEMAL', 'STRI', 'RENALE', 'MAHILA')):
            return 'Female'
        if any(k in t for k in ('MALE', 'PURUSH', 'NALE', 'PIALE')):
            return 'Male'
        first = t.split()[0]
        if first.startswith('F') or 'FEM' in t or 'EMA' in t:
            return 'Female'
        if first.startswith('M') or 'MAL' in t:
            return 'Male'
        return ''

    @staticmethod
    def map_relation_type(text):
        """Father / Husband / Mother / Other -> F / H / M / O."""
        if not text:
            return ''
        t = re.sub(r'[^a-z]', '', str(text).lower())
        if not t:
            return ''
        options = {'father': 'F', 'husband': 'H', 'mother': 'M', 'other': 'O', 'others': 'O', 'wife': 'W'}
        if t in options:
            return options[t]
        best = difflib.get_close_matches(t, list(options), n=1, cutoff=0.7)
        return options[best[0]] if best else ''

    @staticmethod
    def normalize_digits(text):
        """Devanagari / Kannada numerals -> 0-9."""
        if not text:
            return ''
        text = text.translate(str.maketrans('०१२३४५६७८९', '0123456789'))
        return text.translate(str.maketrans('೦೧೨೩೪೫೬೭೮೯', '0123456789'))

    @staticmethod
    def clean_booth_info(text):
        """Clean a page-header value (booth centre / address / section line)."""
        if not text:
            return ''
        # Only full watermark phrases are removed - single words such as
        # "Assembly" or "Constituency" are real header text and must stay.
        for phrase in (r'STATE\s+ELECTION\s+COMMISSION(?:\s+OF\s+INDIA)?',
                       r'ELECTION\s+COMMISSION\s+OF\s+INDIA'):
            text = re.sub(phrase, ' ', text, flags=re.IGNORECASE)
        for label in (r'^\s*(?:Polling Station Name|Station Name|Polling Station Address)\s*[:\-]*',
                      r'^\s*(?:Center|Address|Station)\b\s*[:\-]*'):
            text = re.sub(label, '', text, flags=re.IGNORECASE)
        text = text.replace('|', ' ')
        return ' '.join(text.split()).strip()

    @staticmethod
    def apply_name_matching_heuristic(relative_name, primary_name):
        """
        Trim a box-extracted relative name using the voter's own name: keep from
        one word before the first shared word up to the last shared word.
        """
        if not primary_name or not relative_name:
            return relative_name
        rel_words = relative_name.split()
        if len(rel_words) <= 1:
            return relative_name
        prim_words = [p for p in primary_name.split() if len(p) >= 3]

        first = last = -1
        for i, word in enumerate(rel_words):
            if len(word) < 3:
                continue
            if any(difflib.SequenceMatcher(None, word.lower(), p.lower()).ratio() >= 0.7 for p in prim_words):
                if first == -1:
                    first = i
                last = i
        if first == -1:
            return relative_name

        start = max(0, first - 1)
        bad = {'name', 'nam', 's', 'husband', 'father', 'mother', 'relative', 'other', 'is'}
        while start < first and rel_words[start].lower() in bad:
            start += 1
        return ' '.join(rel_words[start:last + 1])
