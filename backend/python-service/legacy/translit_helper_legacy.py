import re
import io
import os
import base64
from deep_translator import GoogleTranslator

class TranslitHelper:
    """
    Helper class for English-only voter data extraction.
    Removed all Marathi-specific logic as requested.
    """
    
    _translit_cache = {}
    _marathi_translator = GoogleTranslator(source='en', target='mr')

    @staticmethod
    def correct_ocr_misreads(text):
        """
        Fix common English OCR misreads for voter documents.
        This should be used carefully to avoid mangling names.
        """
        if not text: return ""
        
        # 1. Fix common gender misreads (more robust)
        # Only if the text looks like it might be a gender field
        t_upper = text.strip().upper()
        if t_upper in ['NALE', 'PIALE', 'PU', 'PUR', 'MALE']:
             return "Male"
        if t_upper in ['RENALE', 'STRI', 'MAHILA', 'FEM', 'FE', 'FEMALE']:
             return "Female"

        # 2. Fix common "Name" label misreads (pre-cleaning)
        text = re.sub(r'\b(Nam|Nav|Nam|Nav|Nam)\b', 'Name', text, flags=re.IGNORECASE)
        
        return text

    @staticmethod
    def transliterate_marathi_to_english(text):
        """
        No longer transliterating from Marathi.
        Just cleaning and returning English text as requested.
        """
        if not text: return ""
        text = TranslitHelper.correct_ocr_misreads(text)
        # Standardize capitalization for voter data
        return ' '.join(word.capitalize() for word in text.split()).strip()

    @staticmethod
    def translate_to_marathi(text):
        """
        Translate English text to Marathi using Google Translator.
        Includes retry logic for robustness.
        """
        if not text or len(str(text).strip()) < 2:
            return ""
        
        text = str(text).strip()
        try:
            # Check cache
            cache_key = f"en_mr_{text}"
            if cache_key in TranslitHelper._translit_cache:
                return TranslitHelper._translit_cache[cache_key]
            
            # Implementation with retry
            import time
            last_err = None
            for attempt in range(3):
                try:
                    result = TranslitHelper._marathi_translator.translate(text)
                    if result:
                        TranslitHelper._translit_cache[cache_key] = result
                        return result
                except Exception as e:
                    last_err = e
                    time.sleep(0.5 * (attempt + 1))
            
            # Fallback: if translation fails repeatedly, return the English text
            # This prevents data from being "skipped" entirely
            return text
        except:
            return text # Absolute fallback to English

    @staticmethod
    def map_gender(text):
        """
        Aggressive Gender mapping for messy OCR results.
        Includes common misreads: Ml, Mo, MM, iF, an, etc.
        """
        if not text:
            return ""
        
        t = str(text).strip().upper()
        # Remove common noise
        t = re.sub(r'[^A-Z]', ' ', t)
        t = ' '.join(t.split())
        
        # 1. Direct Keyword Matches (Highest Priority)
        if any(k in t for k in ['FEMALE', 'STRI', 'RENALE']): return "Female"
        if any(k in t for k in ['MALE', 'PURUSH', 'NALE']):
             if 'FEMALE' in t: return "Female"
             return "Male"

        # 2. Misread patterns - Female
        # iF, an (STRI misread?), ST, FE, EMA, LEN
        if any(k in t for k in [' FE', 'FE ', ' IF', 'IF ', 'STRI', 'ST ', ' AN ', 'ENALE']):
             return "Female"
        if t.startswith('F') or t.endswith('F') or t == 'F': return "Female"

        # 3. Misread patterns - Male
        # Ml, Mo, MM, MA, PIALE
        if any(k in t for k in ['ML', 'MO', 'MM', 'MA ', ' MA', 'PIALE', 'NALE']):
             if 'EMA' in t: return "Female" # avoid fEMALE
             return "Male"
        if t.startswith('M') or t.endswith('M') or t == 'M': 
             if t.startswith('FEM'): return "Female"
             return "Male"
        
        # 4. Final Fuzzy Substrings
        if 'FEM' in t or 'STR' in t: return "Female"
        if 'MAL' in t or 'PUR' in t: return "Male"
        
        return ""

    @staticmethod
    def map_relation_type(text):
        if not text:
            return ""
        t = str(text).strip().upper()
        
        if any(k in t for k in ['HUSBAND', 'H/O', 'H.O', 'H ']): return 'H'
        if any(k in t for k in ['FATHER', 'S/O', 'S.O', 'F ']): return 'F'
        if any(k in t for k in ['MOTHER', 'D/O', 'D.O', 'M ']): return 'M'
        if any(k in t for k in ['OTHER', 'W/O', 'W.O', 'O ']): return 'O'
        
        # Pass through abbreviations
        if t in ['H', 'F', 'M', 'O']: return t
        
        return ""

    @staticmethod
    def sanitize_name(text, is_relative=False):
        """
        Clean and format English names for voter records.
        """
        if not text:
            return ""
        
        # 1. Colon splitting fallback (User: "only data after colon")
        if ':' in text:
            text = text.rsplit(':', 1)[-1].strip()
        
        # 2. NEW ANCHOR STRIPPING: Remove everything UP TO "Name" label (User requested)
        # This handles cases like "Ausband S Name Surel Armed" -> "Surel Armed"
        # Adjusted to require a colon/separator OR be at the start to avoid chopping names like "Namrata"
        name_anchor = re.search(r'\b(Name|Nam|Nav|Nan|Nom|Narn|Nim|Naro|Nare)[\'s\s]*[:\-;\|]', text, flags=re.IGNORECASE)
        if name_anchor:
            text = text[name_anchor.end():].strip()
        else:
            name_anchor_start = re.search(r'^(Name|Nam|Nav|Nan|Nom|Narn|Nim|Naro|Nare)\b\s+', text, flags=re.IGNORECASE)
            if name_anchor_start:
                text = text[name_anchor_start.end():].strip()

        # 1.1 Basic OCR cleanup
        text = text.replace('||', '').replace('|', '')
        
        # 1.2 Strip EPIC Numbers (User requested: "EPIC data only drops in EPIC column")
        # Removes typical EPIC formats (e.g. UZZ5313366) from the name string even if merged
        text = re.sub(r'[A-Za-z]{2,4}\s*[0-9]{6,8}', '', text, flags=re.IGNORECASE)
        
        # 2. Remove common English labels and OCR artifacts (like Photo indicators)
        # Added common misreads: Falher, Fusband, Fusbanda, Pinoie, Pnote, Cnoto, Polo
        labels_pattern = r'^(?:Father|Husband|Mother|Relative|Other|Name|Nam|Nav|Nam|Phoate|Photo|Pnote|Pinoie|Fnote|Cnoto|Polo|Pnale|Not|Nat|Falher|Fusband|Fusbanda|Pinoie|Pnote|Cnoto|Polo|Pnale|Not|Nat)\'?\s*s?\s*(?:Name|Nav|Nam|Not|Available)?\s*(?:is)?\s*[:\-\.\|\\/ ]*'
        text = re.sub(labels_pattern, '', text, flags=re.IGNORECASE).strip()
        
        # 2.1 Specific junk removals for common bleeding text
        junk_patterns = [
            r'\b(?:Phoate|Phote|Pnote|Pinoie|Fnote|Cnoto|Polo|Pnale)\s*(?:Nat|Not)?\b',
            r'\bPhoto\s*(?:Available|Not)?\b'
        ]
        for jp in junk_patterns:
             text = re.sub(jp, '', text, flags=re.IGNORECASE).strip()
        
        # 2.2 Watermark removal (Comprehensive list for digital and OCR artifacts)
        watermark_patterns = [
            r'STATE\s+ELECTION\s+COMMISSION',
            r'ELECTION\s+COMMISSION\s+OF\s+INDIA',
            r'ELECTION\s+COMMISSION',
            r'STATE\s+ELECTION',
            r'COMMISSION',
            r'ELECTION',
            r'INDIA',
            r'BENGALURU',
            r'KARNATAKA',
            r'AVAILABLE',
            r'ELECTORAL\s+ROLL',
            r'ASSEMBLY',
            r'CONSTITUENCY'
        ]
        for wp in watermark_patterns:
            text = re.sub(wp, '', text, flags=re.IGNORECASE).strip()
            
        # 2.3 Truncate if we hit the next field (House No, Age, Gender, etc.) or OCR noise blocks (e.g. Inh...)
        stop_markers = [
            r'\bHouse\b', r'\bAge\b', r'\bGender\b', r'\bPhoto\b', r'\bAvailable\b', r'\bH\.? ?No\b', 
            r'\b[a-zA-Z]*\.{2,}', 
            r'\b(?:[a-zA-Z]{1,3}\s+){4,}[a-zA-Z]{1,3}\b'  # Sequence of 5+ short words (typical OCR noise from regional script)
        ]
        for marker in stop_markers:
            match = re.search(marker, text, flags=re.IGNORECASE)
            if match:
                text = text[:match.start()].strip()
                
        # 3. Strictly keep English letters, spaces, and common name punctuation (dots, apostrophes, hyphens)
        text = re.sub(r'[^a-zA-Z\s\.\'\-]', ' ', text)
        
        # 4. Normalize whitespace and capitalize
        text = ' '.join(word.capitalize() for word in text.split()).strip()
        
        # 5. Remove leading/trailing junk artifacts (like "Gh Ee I", "Rie Rad")
        # Removes leading fragments of 1-3 letters that look like OCR noise
        text = re.sub(r'^(?:[a-z]{1,2}|v|vi|vii|viii|ix|x)\s+', '', text, flags=re.IGNORECASE).strip()
        text = re.sub(r'^(?:Gh|Ee|Ii|Oo|Aa|Ai|Au)\s+', '', text, flags=re.IGNORECASE).strip()
        
        # 6. Final cleanup: eliminate lone single characters resulting from sanitization
        if len(text) <= 2 and not text.isalpha():
            return ""
        
        return text

    @staticmethod
    def normalize_digits(text):
        """
        Convert Indian script numerals (Kannada, Devanagari) to standard English numbers (0-9).
        """
        if not text: return ""
        
        # Devanagari (Hindi, Marathi)
        dev_digits = '०१२३೪೫೬೭೮೯' # Wait, my keyboard is mixing things. ०-९
        # Actually better to use unicode ranges
        
        # Mapping for Devanagari digits 0-9
        dev_map = str.maketrans('०१२३४५६७८९', '0123456789')
        # Mapping for Kannada digits 0-9
        kan_map = str.maketrans('೦೧೨೩೪೫೬೭೮೯', '0123456789')
        
        text = text.translate(dev_map)
        text = text.translate(kan_map)
        
        return text

    @staticmethod
    def clean_booth_info(text):
        """
        Clean and format booth center/address information (English only).
        """
        if not text:
            return ""
        
        # 1. Remove Watermark Noise
        watermark_patterns = [
            r'STATE\s+ELECTION\s+COMMISSION',
            r'ELECTION\s+COMMISSION\s+OF\s+INDIA',
            r'ELECTION\s+COMMISSION',
            r'STATE\s+ELECTION',
            r'COMMISSION',
            r'ELECTION',
            r'INDIA',
            r'BENGALURU',
            r'KARNATAKA',
            r'AVAILABLE',
            r'ELECTORAL\s+ROLL',
            r'ASSEMBLY',
            r'CONSTITUENCY'
        ]
        active_text = text
        for p in watermark_patterns:
            active_text = re.sub(p, '', active_text, flags=re.IGNORECASE).strip()
        
        # 2. Remove common labels
        labels = [
            r'(?:Polling Station Name|Station Name|Polling Station Address|Address)\s*[:\-]*',
            r'^(?:Center|Address|Station|Name)\b\s*[:\-]*'
        ]
        for lp in labels:
            active_text = re.sub(lp, '', active_text, flags=re.IGNORECASE).strip()

        # 3. Standardize whitespace
        result = ' '.join(active_text.split()).strip()
        
        # 4. Final misread fixes for schools (Z.P. is common in rural, but avoid hardcoded names like Bhor)
        result = result.replace('2.2', 'Z.P.').replace('9.P', 'Z.P.')
        
        return result

    @staticmethod
    def apply_name_matching_heuristic(relative_name, primary_name):
        """
        User requested logic: match the relative name with the primary name.
        If a match is found (e.g. surname), take the matched word and the word one place above it,
        and stop taking words after the last matched word.
        This handles cases where OCR labels like 'Fusbpand S Name Mayur Chudiwala' aren't stripped,
        or when trailing noise like 'Bhaskarrao Saraf Noo Non B Emmy' needs to be trimmed.
        """
        if not primary_name or not relative_name:
            return relative_name
            
        rel_words = relative_name.split()
        if len(rel_words) <= 1:
            return relative_name
            
        prim_words = primary_name.split()
        import difflib
        
        first_match_idx = -1
        last_match_idx = -1
        
        for i, r_word in enumerate(rel_words):
            if len(r_word) < 3: continue
            
            is_match = False
            for p_word in prim_words:
                if len(p_word) < 3: continue
                similarity = difflib.SequenceMatcher(None, r_word.lower(), p_word.lower()).ratio()
                if similarity >= 0.7:
                    is_match = True
                    break
                    
            if is_match:
                if first_match_idx == -1:
                    first_match_idx = i
                last_match_idx = i
                
        if first_match_idx != -1:
            start_idx = max(0, first_match_idx - 1)
            
            # Prevent picking up stray labels if they happen to be the word just before the match
            bad_words = ['name', 'nam', 's', 'husband', 'father', 'fainer', 'fusbpand', 'relative', 'other', 'is']
            while start_idx < first_match_idx and rel_words[start_idx].lower() in bad_words:
                start_idx += 1
                
            return ' '.join(rel_words[start_idx : last_match_idx + 1])
            
        return relative_name

