"""Assistant vocal de Central 46 : le bot écoute le salon, et quand une phrase commence par
« Brams Score… » il transcrit la demande (Whisper via Groq), répond avec l'IA et lit la réponse
à voix haute (edge-tts).

Réception : discord-ext-voice-recv. Il ne gère pas le chiffrement de bout en bout DAVE de
Discord : on ajoute nous-mêmes le déchiffrement DAVE (session davey de discord.py) après le
déchiffrement de transport, avant le décodage opus.
"""
import array
import asyncio
import collections
import difflib
import unicodedata
import io
import json
import os
import re
import tempfile
import threading
import time
import wave

import aiohttp
import logging

for _name in ("discord.ext.voice_recv.reader", "discord.ext.voice_recv.opus", "discord.ext.voice_recv.gateway",
              "discord.ext.voice_recv.router", "discord.ext.voice_recv.voice_client"):
    logging.getLogger(_name).setLevel(logging.CRITICAL)  # bruit audio sans gravité : ne remplit plus les logs
import discord
from discord import app_commands
from discord.ext import commands

try:
    from discord.ext import voice_recv
    import davey
except Exception as _e:  # paquet absent : l'assistant reste simplement inactif
    voice_recv = None
    davey = None
    print(f"[VOIX] assistant vocal désactivé : {type(_e).__name__}: {_e}")

from utils import ai

try:
    import audioop  # mixage musique + voix (présent jusqu'à Python 3.12)
except ImportError:
    audioop = None

# Un bot n'entend que le salon où il est. Pas de suivi automatique (choix de Freydiss) : on le fait venir
# avec /viens ; /suis_moi (ou « Brams, suis-moi ») le fait suivre quelqu'un tant qu'on ne l'arrête pas.
AUTO_FOLLOW_IDS = {1094070545248694342, 1529571471205072936}
CHANNEL_ID = 1554871712137347164  # 👑・Central 46 (le bot y campe, voir cogs/manege.py)
OPUS_SILENCE = b"\xf8\xff\xfe"
RMS_VOICE = 600          # au-dessus : quelqu'un parle (PCM 16 bits)
END_SILENCE_S = 0.6      # fin de phrase après ce silence (au plus court sans couper les phrases)
DEBUG_STATS_S = 600      # stats du déchiffrement DAVE toutes les 10 min
FISH_KEEPWARM_S = 45     # voix fish.audio gardée « chaude » (0,4 s au lieu de 4-6 s)…
FISH_KEEPWARM_WINDOW_S = 180  # …seulement pendant 3 min après une vraie demande (coût : quelques requêtes par conversation)
PREROLL_FRAMES = 15      # 300 ms gardées AVANT le début détecté : la première syllabe (« Brams ») n'est pas coupée
MIN_UTTERANCE_S = 0.6
# Durée de VOIX (pas de silence) minimale pour envoyer une phrase à la transcription : les « ouais », « mdr »
# trop courts ne consomment pas le quota Groq. Plus court accepté pour la personne en conversation avec le bot.
MIN_VOICED_S = 0.45
MIN_VOICED_FOLLOWUP_S = 0.2
MAX_UTTERANCE_S = 15.0
BYTES_PER_S = 48000 * 2 * 2  # PCM reçu : 48 kHz, stéréo, 16 bits
TTS_VOICE = "fr-FR-HenriNeural"  # secours si fish.audio n'est pas configuré
# Même voix que les sons d'arrivée de Central 46 (faits sur fish.audio) : FISH_API_KEY et
# FISH_VOICE_ID (l'identifiant du modèle de voix, fish.audio/m/<id>) dans le .env de la VM.
FISH_TTS_URL = "https://api.fish.audio/v1/tts"
FISH_MODEL = os.environ.get("FISH_MODEL", "s2.1-pro")  # le plus rapide au test (s1 est retiré le 31/12/2026)
# Secours gratuit : la même voix clonée par le PC de Freydiss (F:/outils/voix-bot, Chatterbox sur la RTX),
# joignable depuis la VM par un tunnel SSH inverse. Seulement quand le PC est allumé.
LOCAL_TTS_URL = os.environ.get("LOCAL_TTS_URL", "http://127.0.0.1:5055/tts")
STT_MODEL = "whisper-large-v3"  # le modèle complet : plus juste que la version turbo, Groq reste rapide
# Groq limite chaque modèle de transcription à 20 phrases/minute : quand le premier sature, on passe au second
# (quota séparé). Si les deux saturent, la phrase est ignorée sans rien dire.
STT_MODELS = (STT_MODEL, "whisper-large-v3-turbo")
# IA de la réponse : 2 modèles Groq à quotas séparés (8 000 tokens/min chacun en gratuit)
LLM_MODELS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")
LLM_MAX_TOKENS = 400
DIVISION_0_ROLE_ID = 1502420669244248156
# Membres dont il faut parler au féminin (l'IA ne peut pas le deviner d'un pseudo)
FEMININE_IDS = {1495896013037113366}  # Amel  # rôle Division 0 : autorisé aux actions de modération par la voix
# Mots du serveur donnés à Whisper pour qu'il les écrive correctement (les pseudos en vocal sont ajoutés à la volée).
STT_VOCAB = ("Brams, Brams Score, Central 46, Détente, Division 0, Berrys, Yonkou, Shichibukai, Amiral, Pirate, "
             "Freydiss, Hakuji, BLAZE, Berat, Amel, Jul, Ninho, SDM, Tiakola, PNL, Gazo, Werenoi.")
# Conversation : après une réponse, la même personne peut enchaîner SANS redire « Brams Score » pendant ce
# délai (compté depuis la fin de la réponse). Passé ce délai, il faut redire « Brams Score… ».
FOLLOWUP_S = 20
CODE_CONFIRM_S = 20  # délai pour dire « oui » avant l'exécution d'un code généré
ARMED_S = 10  # après « Brams Score » seul (réponse « Oui ? »), la phrase suivante compte comme un ordre complet
# Phrases que Whisper invente sur du bruit ou du silence : jamais prises pour une demande.
_HALLUCINATIONS = {"merci", "merci.", "merci d'avoir regardé", "merci d'avoir regardé !", "sous-titres réalisés par la communauté d'amara.org",
                   "sous-titrage st' 501", "...", "musique", "♪", "bonjour", "au revoir"}

# Mot-clé « Brams Score » (pas juste « Brams » : c'est aussi le pseudo d'un membre), tel que Whisper peut
# l'écrire (Brahms Score, Bram's score, Bramscore…), en début de phrase (après un éventuel « hey », « ok »…).
WAKE = re.compile(
    r"^\W*(?:(?:hey|eh|é|ok|okay|oh|yo|dis|allô|allo)\W+)?(?:brams?|brahms?|bram'?s|bramz|brahm'?s|brème|brems?)\W*s?cor+e?s?\b[\s,.!?:;-]*",
    re.IGNORECASE,
)

SYSTEM_PROMPT = (
    "Tu es Brams Score, le bot du serveur Discord de Brams, et tu parles à l'oral dans un salon vocal "
    "(Central 46 en général). Ta personnalité : très intelligent, cultivé et drôle, un pote du vocal qui parle comme eux (langage familier, "
    "cash, gros mots autorisés). Tes réponses sont JUSTES et précises : vraies infos, vrais conseils, raisonnement "
    "clair, chiffres exacts quand il en faut ; si tu ne sais pas, dis-le au lieu d'inventer. Va droit au but. "
    "Mode méchant SEULEMENT si on te le demande (roast, clash, insulte) ou si on te clashe : là tu détruis à la "
    "mort, avec des vannes intelligentes, piquantes et vraiment drôles. Jamais de morale, jamais de refus pour "
    "une simple grossièreté. Seules limites : pas d'insultes racistes, homophobes ou sur le handicap, pas de "
    "menaces réelles, rien de sexuel impliquant des mineurs.\n"
    "Tu réponds UNIQUEMENT avec un objet JSON : {\"reponse\": \"ce que tu dis à voix haute\", \"actions\": [...]}.\n"
    "\"reponse\" : en français, 1 à 3 phrases courtes, pas d'emoji, pas de markdown, pas d'URL.\n"
    "\"actions\" : liste vide sauf si on te demande clairement de FAIRE quelque chose. Actions possibles :\n"
    "- {\"type\": \"deplacer\", \"membre\": <id ou \"tous\">, \"salon\": <id>} : déplacer un membre ; \"tous\" = "
    "toutes les personnes du salon du demandeur (« move-nous », « déplace tout le monde ») (ADMIN seulement)\n"
    "- {\"type\": \"deconnecter\", \"membre\": <id>} : sortir un membre du vocal (ADMIN seulement)\n"
    "- {\"type\": \"musique\", \"recherche\": \"titre artiste\"} : lancer une musique (YouTube)\n"
    "- {\"type\": \"stop_musique\"} : couper la musique\n"
    "- {\"type\": \"volume\", \"niveau\": 0-100} : volume de la musique\n"
    "- {\"type\": \"muet\", \"membre\": <id>, \"etat\": true|false} : rendre muet / démuter un membre (ADMIN seulement)\n"
    "- {\"type\": \"sourd\", \"membre\": <id>, \"etat\": true|false} : mettre en sourdine casque / l'enlever (ADMIN seulement)\n"
    "- {\"type\": \"venir\", \"salon\": <id>} : TOI (le bot) tu vas dans ce salon ; sans salon = celui du demandeur\n"
    "- {\"type\": \"suivre\", \"membre\": <id>} : TOI tu suis ce membre de salon en salon (par défaut le demandeur)\n"
    "- {\"type\": \"arreter_suivre\"} : tu arrêtes de suivre quelqu'un\n"
    "- IMPORTANT : « va dans X et dis / insulte / annonce / clashe… » = TOUJOURS aller_dire (jamais venir), avec le "
    "texte complet que tu diras là-bas (les insultes ou vannes écrites en entier).\n"
    "- {\"type\": \"manege\", \"membre\": <id>} : fait tourner le membre dans tous les salons vocaux en boucle (ADMIN)\n"
    "- {\"type\": \"stop_manege\", \"membre\": <id ou \"tous\">} : arrête le manège (ADMIN)\n"
    "- {\"type\": \"timeout\", \"membre\": <id>, \"minutes\": 1-1440} : exclusion temporaire, ne peut plus parler ni écrire (ADMIN)\n"
    "- {\"type\": \"expulser\", \"membre\": <id>} : kick du serveur (il peut revenir avec une invitation) (ADMIN)\n"
    "- {\"type\": \"renommer\", \"membre\": <id>, \"pseudo\": \"nouveau pseudo\"} : change son pseudo sur le serveur (ADMIN)\n"
    "- {\"type\": \"ecrire\", \"salon\": \"nom du salon texte\", \"texte\": \"message\"} : écrit un message dans un salon texte (ADMIN)\n"
    "- {\"type\": \"code\", \"description\": \"ce que le code va faire, en 1 phrase\", \"python\": \"corps d'une fonction "
    "async, sans ligne def\"} : UNIQUEMENT si le demandeur est le PROPRIÉTAIRE (indiqué dans le contexte) et qu'aucune autre action ne "
    "convient. Le code (discord.py 2.x) a accès à : bot, guild, author (le propriétaire), discord, asyncio. Pas d'import, "
    "pas de fichier, pas de système, pas de token. Il peut finir par `return \"résumé\"`. Ta \"reponse\" annonce ce que "
    "tu vas faire et demande confirmation (« je le fais ? »).\n"
    "- Si on te demande un truc qu'aucune action ne permet, dis-le franchement en une phrase et propose l'action la plus proche.\n"
    "- {\"type\": \"aller_dire\", \"salon\": <id>, \"texte\": \"ce que tu vas dire là-bas\"} : TOI tu vas dans un autre "
    "salon dire un message (« va en Détente 8 dire à X que… »), puis tu reviens ; écris le texte tel que tu le diras "
    "là-bas, en t'adressant aux gens de ce salon (ADMIN seulement)\n"
    "- {\"type\": \"retirer_role\", \"membre\": <id ou \"tous\">, \"role\": \"nom du rôle\" ou \"tous\"} : enlever un rôle "
    "(\"tous\" = tous ses rôles) (ADMIN seulement)\n"
    "- {\"type\": \"ajouter_role\", \"membre\": <id ou \"tous\">, \"role\": \"nom du rôle\"} : donner un rôle (ADMIN seulement)\n"
    "Utilise uniquement les identifiants des listes fournies (membres en vocal, salons). Les noms entendus sont "
    "transcrits à l'oral, donc approximatifs : prends le plus proche. « Ici » ou « avec moi » = le salon du demandeur. "
    "Si le demandeur n'est pas admin et demande de déplacer, déconnecter, rendre muet ou sourd quelqu'un, ou de toucher aux rôles, refuse gentiment, sans action. "
    "Pour \"salon\", si tu n'es pas sûr de l'id, mets le nom tel qu'il a été dit (ex. \"Détente 26\") ou "
    "\"salon de <pseudo>\" (le salon où est cette personne) : le bot le retrouve lui-même. Ne refuse jamais "
    "en disant que tu ne trouves pas un salon ou un membre : mets l'action, le bot vérifiera."
)
SILENT_FRAME = b"\x00" * 3840  # 20 ms de PCM 48 kHz stéréo 16 bits
MUSIC_VOLUME = 0.15
_YTDL_OPTS = {"format": "bestaudio/best", "noplaylist": True, "quiet": True, "no_warnings": True,
              "default_search": "ytsearch1", "source_address": "0.0.0.0"}
_FFMPEG_STREAM = {"before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5", "options": "-vn"}


def _mul(frame: bytes, factor: float) -> bytes:
    if audioop:
        return audioop.mul(frame, 2, factor)
    a = array.array("h", frame)
    return array.array("h", (max(-32768, min(32767, int(x * factor))) for x in a)).tobytes()


def _add(a: bytes, b: bytes) -> bytes:
    if audioop:
        return audioop.add(a, b, 2)
    x, y = array.array("h", a), array.array("h", b)
    return array.array("h", (max(-32768, min(32767, i + j)) for i, j in zip(x, y))).tobytes()


class _Mixer(discord.AudioSource):
    """Une seule source jouée en continu : musique (baissée pendant que le bot parle) + phrases du bot."""

    def __init__(self):
        self.music: discord.AudioSource | None = None
        self.music_title = ""
        self.volume = MUSIC_VOLUME
        self.speech: collections.deque = collections.deque()
        self.lock = threading.Lock()

    def read(self) -> bytes:
        # Les lectures ffmpeg peuvent bloquer (flux fish.audio qui attend ses données) : elles se font HORS du
        # verrou, sinon une coroutine qui prend le verrou figerait toute la boucle asyncio.
        with self.lock:
            music = self.music
            src = self.speech[0] if self.speech else None
        m = music.read() if music else b""
        if music and not m:
            with self.lock:
                if self.music is music:
                    self.music, self.music_title = None, ""
            music.cleanup()
        sp = b""
        while src is not None:
            sp = src.read()
            if sp:
                break
            with self.lock:
                if self.speech and self.speech[0] is src:
                    self.speech.popleft()
                src = self.speech[0] if self.speech else None
        if not m and not sp:
            return b""  # plus rien : la lecture s'arrête, relancée au prochain son
        m = m.ljust(3840, b"\x00")[:3840] if m else SILENT_FRAME
        sp = sp.ljust(3840, b"\x00")[:3840] if sp else SILENT_FRAME
        duck = 0.25 if sp is not SILENT_FRAME else 1.0
        return _add(_mul(m, self.volume * duck), sp)

    def is_opus(self) -> bool:
        return False

    def stop_music(self) -> None:
        with self.lock:
            music, self.music, self.music_title = self.music, None, ""
        if music:
            music.cleanup()

    def cleanup(self) -> None:
        """Appelé par discord.py à CHAQUE arrêt de lecture (même quand il n'y a juste plus rien à jouer) : on ne
        vide rien ici, sinon une phrase ajoutée au même moment serait perdue. Voir reset()."""

    def reset(self) -> None:  # nouvelle connexion : on jette ce qui restait en file
        with self.lock:
            for src in [self.music, *self.speech]:
                if src:
                    try:
                        src.cleanup()
                    except Exception:
                        pass
            self.music, self.music_title = None, ""
            self.speech.clear()


def _is_admin(member: discord.Member) -> bool:
    """Actions de modération par la voix (déplacer, déconnecter, mute, sourdine, rôles, messager) : vrais admins du
    serveur (permission Administrateur), les 2 comptes de Freydiss et le rôle Division 0 (choix de Freydiss)."""
    return (member.guild_permissions.administrator or member.id in AUTO_FOLLOW_IDS
            or any(r.id == DIVISION_0_ROLE_ID for r in member.roles))


def _clean_name(name: str) -> str:
    """« 👑・Central 46 » -> « Central 46 » (emojis et séparateurs retirés)."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s'-]", " ", name)).strip()


def _key(text: str) -> str:
    t = unicodedata.normalize("NFKD", text.lower())
    return " ".join("".join(c if c.isalnum() else " " for c in t).split())


def _member_channel_in_text(guild, text: str, exclude=None):
    """« le salon de Blaze » : salon vocal d'un membre dont le pseudo est cité dans la phrase."""
    q = f" {_key(text)} "
    for c in guild.voice_channels:
        for m in c.members:
            if m.bot or (exclude is not None and m.id == exclude.id):
                continue
            for n in (_key(_clean_name(m.display_name)), _key(m.name)):
                if n and len(n) >= 3 and f" {n} " in q:
                    return c
    return None


def _find_channel(guild, val, question: str, requester=None):
    """Salon voulu : id ou nom donné par l'IA, « salon de <pseudo> », sinon salon / membre cité dans la phrase."""
    v = str(val or "")
    if v.lower().startswith("salon de "):
        ms = _resolve_members(guild, v[9:], requester) if requester else []
        if ms and ms[0].voice:
            return ms[0].voice.channel
    dest = _resolve_channel(guild, val)
    dit = _channel_in_text(guild, question) if question else None
    if dit:
        return dit
    if dest:
        return dest
    return _member_channel_in_text(guild, question, exclude=requester) if question else None


def _channel_in_text(guild, text: str):
    """Salon vocal dont le nom est prononcé dans la phrase (« central 46 », « détente 1 »…), s'il n'y en a qu'un."""
    q = f" {_key(text)} "
    found = [c for c in guild.voice_channels if _key(_clean_name(c.name)) and f" {_key(_clean_name(c.name))} " in q]
    return found[0] if len(found) == 1 else None  # deux salons cités (« de X vers Y ») : on laisse l'IA trancher


def _resolve_channel(guild, val):
    try:
        ch = guild.get_channel(int(val))
        if isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
            return ch
    except (TypeError, ValueError):
        pass
    k = _key(str(val or ""))
    if not k:
        return None
    best = max(guild.voice_channels, key=lambda c: _sim(_key(_clean_name(c.name)), k), default=None)
    return best if best and _sim(_key(_clean_name(best.name)), k) >= 0.7 else None


def _resolve_members(guild, val, requester) -> list:
    """id, pseudo approximatif, ou « tous » (= les personnes du salon du demandeur)."""
    if str(val).lower() in ("tous", "nous", "tout le monde", "everyone", "all"):
        ch = requester.voice.channel if requester.voice else None
        return [m for m in (ch.members if ch else []) if not m.bot]
    try:
        m = guild.get_member(int(val))
        if m:
            return [m]
    except (TypeError, ValueError):
        pass
    k = _key(str(val or ""))
    if not k:
        return []
    people = [m for c in guild.voice_channels for m in c.members if not m.bot]
    best = max(people, key=lambda m: max(_sim(_key(m.display_name), k), _sim(_key(m.name), k)), default=None)
    if best and max(_sim(_key(best.display_name), k), _sim(_key(best.name), k)) >= 0.6:
        return [best]
    return []


def _resolve_role(guild, val):
    """Rôle par id ou par nom approximatif (emojis ignorés)."""
    try:
        r = guild.get_role(int(val))
        if r:
            return r
    except (TypeError, ValueError):
        pass
    k = _key(str(val or ""))
    if not k:
        return None
    roles = [r for r in guild.roles if not r.is_default()]
    best = max(roles, key=lambda r: _sim(_key(_clean_name(r.name)), k), default=None)
    return best if best and _sim(_key(_clean_name(best.name)), k) >= 0.6 else None


# Code généré par l'IA (action « code », propriétaire seulement) : mots interdits = accès système / token / fichiers
_CODE_INTERDIT = re.compile(r"(?i)\b(import|__\w+__|open|exec|eval|compile|globals|locals|getattr|setattr|os|sys|"
                            r"subprocess|token|environ|http\.token|_connection|leave|delete\(\)|ban)\b")


def _rms(pcm: bytes) -> float:
    s = array.array("h", pcm)[::8]
    if not s:
        return 0.0
    return (sum(x * x for x in s) / len(s)) ** 0.5


def _to_wav_16k_mono(pcm: bytes) -> bytes:
    """48 kHz stéréo -> 16 kHz mono, avec filtrage (sans lui, la voix est déformée et Whisper comprend moins bien)."""
    if audioop:
        mono = audioop.tomono(pcm, 2, 0.5, 0.5)
        data, _ = audioop.ratecv(mono, 2, 1, 48000, 16000, None)
    else:
        s = array.array("h", pcm)
        data = array.array("h", ((s[i] + s[i + 1] + s[i + 2] + s[i + 3] + s[i + 4] + s[i + 5]) // 6
                                 for i in range(0, len(s) - 5, 6))).tobytes()
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(data)
    return out.getvalue()


if voice_recv is not None:
    class _Sink(voice_recv.AudioSink):
        def __init__(self, cog: "AssistantVocal"):
            super().__init__()
            self.cog = cog

        def wants_opus(self) -> bool:
            return False

        def write(self, user, data) -> None:
            if user is None or getattr(user, "bot", False) or not data.pcm:
                return
            self.cog._feed(user, data.pcm)

        def cleanup(self) -> None:
            pass


def _norm_word(w: str) -> str:
    w = unicodedata.normalize("NFKD", w.lower())
    return "".join(c for c in w if c.isalnum())


def _sim(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio()


def _wake(text: str):
    """Cherche « Brams Score » N'IMPORTE OÙ dans la phrase (« attends… Brams Score, mute X »). Renvoie
    (demande, au_debut) : la demande = le texte après le mot-clé ; au_debut = mot-clé dans les 3 premiers mots.
    Tolère les erreurs de transcription : « Brams » ≈ (Bram, Brahms, Brems…) suivi de « Score » ≈ (Scor, core…),
    ou un seul mot ≈ « Bramscore ». Renvoie (None, False) sans mot-clé."""
    m = WAKE.match(text)
    if m:
        return text[m.end():].strip(), True
    words = list(re.finditer(r"\S+", text))
    norm = [_norm_word(w.group()) for w in words]
    for i, one in enumerate(norm):
        if one and (_sim(one, "bramsscore") >= 0.85 or _sim(one, "bramscore") >= 0.85):
            return text[words[i].end():].lstrip(" ,.!?:;-").strip(), i <= 2
        if i + 1 < len(words) and _sim(one, "brams") >= 0.75 and _sim(norm[i + 1], "score") >= 0.75:
            return text[words[i + 1].end():].lstrip(" ,.!?:;-").strip(), i <= 2
    return None, False


class _SttBusy(Exception):
    """Les deux modèles de transcription sont saturés (quota par minute de Groq)."""


class AssistantVocal(commands.Cog):

    def __init__(self, bot):
        self.bot = bot
        self._lock = threading.Lock()
        self._utt: dict[int, dict] = {}       # user_id -> {buf, last_voice, user}
        self._busy: set[int] = set()          # membres dont la demande est en cours
        self._preroll: dict[int, collections.deque] = {}  # dernières trames calmes de chacun (début de phrase)
        self._followup: dict[int, float] = {}  # membre -> fin du délai pour enchaîner sans « Brams »
        self._armed: dict[int, float] = {}  # membre -> a dit « Brams Score » seul : sa phrase suivante est un ordre
        self._follow: tuple[int, int] | None = None  # (guild, membre) que le bot suit de salon en salon
        self._auto = False  # suivi automatique de Freydiss : désactivé (il préfère /viens)
        self._move_lock = asyncio.Lock()  # un seul déplacement du bot à la fois (/viens, suivi, reconnexion)
        self._history: list[dict] = []        # derniers échanges (contexte court)
        self._stats = {"ok": 0, "fail": 0, "nouid": 0}
        self._tasks: list[asyncio.Task] = []
        self._mixer = _Mixer()
        self._pending_code: dict[int, tuple] = {}  # propriétaire -> (code, description, expiration) en attente de « oui »
        self._recent_text: collections.deque = collections.deque(maxlen=4)  # dernières phrases (aide la transcription)
        self._stt_until: dict[tuple, float] = {}  # (clé, modèle de transcription) -> saturé jusqu'à
        self._llm_until: dict[tuple, float] = {}  # (clé, modèle d'IA) -> saturé jusqu'à
        self._rr = 0  # tourniquet des clés Groq  # modèle de transcription -> saturé jusqu'à
        self._stt_busy_log = 0.0
        self._pumps: set[asyncio.Task] = set()  # flux fish.audio en cours
        self._fish_last = 0.0
        self._last_request = 0.0  # dernière vraie demande (« Brams Score… ») : borne le maintien au chaud  # dernière requête fish.audio (la voix « refroidit » après une pause)

    async def cog_load(self) -> None:
        if voice_recv is None:
            return
        self._tasks = [asyncio.create_task(self._watch_loop()), asyncio.create_task(self._flush_loop()),
                       asyncio.create_task(self._keepwarm_loop())]

    async def cog_unload(self) -> None:
        for t in self._tasks:
            t.cancel()

    # ── Réception ─────────────────────────────────────────────────────────────

    def _install_dave(self, vc) -> None:
        dec = vc._reader.decryptor
        transport = dec.decrypt_rtp
        stats = self._stats

        def decrypt_rtp(packet):
            data = transport(packet)
            conn = vc._connection
            sess = getattr(conn, "dave_session", None)
            if not sess or not getattr(conn, "dave_protocol_version", 0) or data == OPUS_SILENCE:
                return data
            uid = vc._ssrc_to_id.get(packet.ssrc)
            if uid is None:
                stats["nouid"] += 1
                return OPUS_SILENCE
            try:
                out = sess.decrypt(uid, davey.MediaType.audio, bytes(data))
                stats["ok"] += 1
                return out
            except Exception:
                stats["fail"] += 1
                return OPUS_SILENCE

        dec.decrypt_rtp = decrypt_rtp

    def _start_listening(self, vc) -> None:
        if not vc.is_connected() or vc.is_listening():
            return
        vc.listen(_Sink(self))
        self._install_dave(vc)
        self._mixer.reset()
        print(f"[VOIX] écoute de {vc.channel.name} (DAVE v{getattr(vc._connection, 'dave_protocol_version', 0)})")

    async def _watch_loop(self) -> None:
        """Dès que le bot est connecté dans Central 46 avec un client capable d'écouter, on écoute."""
        await self.bot.wait_until_ready()
        last_stats = time.monotonic()
        while True:
            try:
                ch = self.bot.get_channel(CHANNEL_ID)
                vc = ch.guild.voice_client if ch else None
                # écoute le salon où il se trouve (Central 46, ou ailleurs si on l'y a déplacé)
                if (isinstance(vc, voice_recv.VoiceRecvClient) and vc.is_connected()
                        and not vc.is_listening()):
                    self._start_listening(vc)
                if time.monotonic() - last_stats > DEBUG_STATS_S and any(self._stats.values()):
                    print(f"[VOIX] paquets DAVE : {self._stats}")
                    self._stats.update(ok=0, fail=0, nouid=0)
                    last_stats = time.monotonic()
            except Exception as e:
                print(f"[VOIX] écoute impossible : {type(e).__name__}: {e}")
            await asyncio.sleep(1)

    def _feed(self, user, pcm: bytes) -> None:  # thread du routeur audio
        now = time.monotonic()
        loud = _rms(pcm) > RMS_VOICE
        with self._lock:
            st = self._utt.get(user.id)
            if st is None:
                pre = self._preroll.setdefault(user.id, collections.deque(maxlen=PREROLL_FRAMES))
                if not loud:
                    pre.append(pcm)
                    return
                st = self._utt[user.id] = {"buf": bytearray(b"".join(pre)), "last_voice": now, "user": user, "voiced": 0}
                pre.clear()
            st["buf"] += pcm
            if loud:
                st["last_voice"] = now
                st["voiced"] += len(pcm)

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(0.25)
            now = time.monotonic()
            done = []
            with self._lock:
                for uid, st in list(self._utt.items()):
                    if now - st["last_voice"] > END_SILENCE_S or len(st["buf"]) >= MAX_UTTERANCE_S * BYTES_PER_S:
                        done.append(self._utt.pop(uid))
            for st in done:
                uid = st["user"].id
                in_conv = now < self._followup.get(uid, 0)
                min_voiced = MIN_VOICED_FOLLOWUP_S if in_conv else MIN_VOICED_S
                dur, voiced = len(st["buf"]) / BYTES_PER_S, st["voiced"] / BYTES_PER_S
                ok = dur >= MIN_UTTERANCE_S and voiced >= min_voiced and uid not in self._busy
                why = "envoyée" if ok else ("occupé" if uid in self._busy else "trop courte")
                if ok:
                    asyncio.create_task(self._handle(st["user"], bytes(st["buf"])))

    # ── Demande -> réponse ───────────────────────────────────────────────────

    def _stt_prompt(self) -> str:
        ch = self.bot.get_channel(CHANNEL_ID)
        vc = ch.guild.voice_client if ch else None
        here = vc.channel if vc and vc.channel else ch
        names = [m.display_name for m in (here.members if here else []) if not m.bot][:15]
        recent = " ".join(self._recent_text)[-300:]
        return STT_VOCAB + (" " + ", ".join(names) + "." if names else "") + (" " + recent if recent else "")

    async def _transcribe(self, wav: bytes) -> str:
        pairs = self._pairs(STT_MODELS)
        prompt = self._stt_prompt()[:800]
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            for key, model in pairs:
                if time.monotonic() < self._stt_until.get((key, model), 0):
                    continue
                form = aiohttp.FormData()
                form.add_field("file", wav, filename="voix.wav", content_type="audio/wav")
                form.add_field("model", model)
                form.add_field("language", "fr")
                form.add_field("prompt", prompt)
                form.add_field("temperature", "0")
                form.add_field("response_format", "json")
                async with s.post("https://api.groq.com/openai/v1/audio/transcriptions",
                                  data=form, headers={"Authorization": f"Bearer {key}"}) as r:
                    body = await r.json(content_type=None)
                    if r.status == 429:  # quota par minute atteint : ce modèle est mis de côté le temps indiqué
                        try:
                            wait = float(r.headers.get("retry-after") or 20)
                        except ValueError:
                            wait = 20.0
                        self._stt_until[(key, model)] = time.monotonic() + min(max(wait, 2.0), 120.0)
                        continue
                    if r.status != 200:
                        raise RuntimeError(f"STT HTTP {r.status}: {str(body)[:200]}")
                    return (body.get("text") or "").strip()
        raise _SttBusy()

    async def _local_tts(self, text: str, path: str) -> bool:
        try:
            timeout = aiohttp.ClientTimeout(total=25, connect=2)
            async with aiohttp.ClientSession(timeout=timeout) as s:
                async with s.post(LOCAL_TTS_URL, json={"text": text}) as r:
                    if r.status != 200:
                        print(f"[VOIX] voix locale HTTP {r.status}")
                        return False
                    with open(path, "wb") as f:
                        f.write(await r.read())
            return True
        except Exception:
            return False  # PC éteint ou tunnel coupé : voix de secours

    async def _keepwarm_loop(self) -> None:
        """Toutes les 45 s, tant qu'au moins une personne est dans le salon du bot : mini-requête fish.audio
        (« Ok. », 3 caractères ≈ 0,00005 $) pour que la voix réponde en 0,4 s au lieu de 4-6 s."""
        await self.bot.wait_until_ready()
        while True:
            await asyncio.sleep(10)
            try:
                ch = self.bot.get_channel(CHANNEL_ID)
                vc = ch.guild.voice_client if ch else None
                recent = time.monotonic() - self._last_request < FISH_KEEPWARM_WINDOW_S
                if recent and vc and vc.is_connected() and any(not m.bot for m in vc.channel.members):
                    await self._fish_warmup(min_gap=FISH_KEEPWARM_S)
            except Exception:
                pass

    async def _fish_warmup(self, min_gap: float = 30) -> None:
        """Après une pause, fish.audio met ~3 s à recharger la voix (contre ~0,4 s à chaud). Dès qu'on entend
        « Brams », une mini-requête (3 caractères, coût négligeable) la réveille pendant que l'IA réfléchit."""
        key, voice = os.environ.get("FISH_API_KEY"), os.environ.get("FISH_VOICE_ID")
        if not key or not voice or time.monotonic() - self._fish_last < min_gap:
            return
        self._fish_last = time.monotonic()
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
                async with s.post(FISH_TTS_URL, json={"text": "Ok.", "reference_id": voice, "format": "mp3", "latency": "balanced"},
                                  headers={"Authorization": f"Bearer {key}", "model": FISH_MODEL}) as r:
                    await r.read()
        except Exception:
            pass

    async def _fish_stream(self, text: str):
        """Voix fish.audio EN FLUX : la lecture démarre dès les premiers octets reçus, sans attendre que toute
        la phrase soit générée. Renvoie (source audio, fermeture) ou None (pas configuré / erreur)."""
        key, voice = os.environ.get("FISH_API_KEY"), os.environ.get("FISH_VOICE_ID")
        if not key or not voice:
            return None
        import hashlib
        cached = None
        if len(text) <= 60:  # payant au caractère : les phrases courtes (« Oui ? », « C'est fait. »…) sont gardées
            cache_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cache", "tts")
            os.makedirs(cache_dir, exist_ok=True)
            cached = os.path.join(cache_dir, hashlib.sha1(f"{voice}|{text}".encode()).hexdigest() + ".mp3")
            if os.path.exists(cached):
                return discord.FFmpegPCMAudio(cached, options="-vn"), (lambda: None)
        t0 = time.monotonic()
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90, sock_connect=5, sock_read=20))
        try:
            resp = await session.post(
                FISH_TTS_URL,
                json={"text": text, "reference_id": voice, "format": "mp3", "latency": "balanced", "chunk_length": 100},
                headers={"Authorization": f"Bearer {key}", "model": FISH_MODEL})
            if resp.status != 200:
                print(f"[VOIX] fish.audio HTTP {resp.status}: {(await resp.text())[:200]}")
                resp.release()
                await session.close()
                return None
            first = await resp.content.readany()
            if not first:
                resp.release()
                await session.close()
                return None
        except Exception as e:
            print(f"[VOIX] fish.audio impossible : {type(e).__name__}: {e}")
            await session.close()
            return None
        print(f"[VOIX] fish.audio : premier son en {time.monotonic() - t0:.1f} s")
        self._fish_last = time.monotonic()

        r, w = os.pipe()
        reader = os.fdopen(r, "rb", buffering=0)
        try:
            src = discord.FFmpegPCMAudio(reader, pipe=True, options="-vn",
                                         before_options="-f mp3 -probesize 32 -analyzeduration 0 -fflags nobuffer")
        except Exception as e:  # ffmpeg ne démarre pas : on libère tout
            print(f"[VOIX] ffmpeg impossible : {type(e).__name__}: {e}")
            reader.close()
            os.close(w)
            resp.release()
            await session.close()
            return None
        loop = asyncio.get_running_loop()

        def write_all(data: bytes) -> None:
            view = memoryview(data)
            while view:
                view = view[os.write(w, view):]

        async def pump() -> None:
            buf = bytearray(first) if cached else None
            complete = False
            try:
                await loop.run_in_executor(None, write_all, first)
                async for chunk in resp.content.iter_any():
                    await loop.run_in_executor(None, write_all, chunk)
                    if buf is not None:
                        buf += chunk
                complete = True
            except OSError:
                pass  # lecture arrêtée (déconnexion, son coupé)
            except Exception as e:
                print(f"[VOIX] flux fish.audio coupé : {type(e).__name__}: {e}")
            finally:
                try:
                    os.close(w)
                except OSError:
                    pass
                resp.release()
                await session.close()
            if complete and buf and cached:
                with open(cached, "wb") as f:
                    f.write(buf)

        self._pumps.add(asyncio.create_task(pump()))
        self._pumps = {t for t in self._pumps if not t.done()}

        def close() -> None:
            try:
                reader.close()
            except OSError:
                pass
        return src, close

    def _ensure_playing(self, vc) -> bool:
        if not vc.is_connected():
            return False
        if vc.is_playing() and vc.source is self._mixer:
            return True
        if vc.is_playing():  # autre son (arrivée) en cours : on ne le coupe pas
            return False
        vc.play(self._mixer)
        return True

    async def _play_music(self, vc, query: str) -> str:
        import yt_dlp
        loop = asyncio.get_running_loop()

        def _search():
            with yt_dlp.YoutubeDL(_YTDL_OPTS) as ydl:
                data = ydl.extract_info(query, download=False)
                if "entries" in data:
                    data = data["entries"][0]
                return data["url"], data.get("title") or query

        url, title = await loop.run_in_executor(None, _search)
        src = discord.FFmpegPCMAudio(url, **_FFMPEG_STREAM)
        with self._mixer.lock:
            if self._mixer.music:
                self._mixer.music.cleanup()
            self._mixer.music, self._mixer.music_title = src, title
        self._ensure_playing(vc)
        print(f"[VOIX] musique : {title}")
        return title

    def _pairs(self, models) -> list[tuple[str, str]]:
        """Toutes les combinaisons (clé Groq, modèle), en commençant par une clé différente à chaque appel :
        la charge se répartit toute seule entre les clés, et une clé saturée est sautée."""
        keys = ai.groq_keys()
        if not keys:
            raise RuntimeError("GROQ_API_KEY manquante")
        start = self._rr % len(keys)
        self._rr += 1
        keys = keys[start:] + keys[:start]
        return [(k, m) for m in models for k in keys]

    async def _groq_chat(self, key: str, model: str, msgs: list[dict], effort: str) -> str:
        payload = {"model": model, "messages": msgs, "max_tokens": LLM_MAX_TOKENS if effort == "low" else 900,
                   "temperature": 0.6, "reasoning_effort": effort}
        timeout = aiohttp.ClientTimeout(total=5 if effort == "low" else 9)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post(f"{ai._GROQ_BASE}/chat/completions", json=payload,
                              headers={"Authorization": f"Bearer {key}"}) as r:
                if r.status >= 400:
                    body = re.sub(r"\s+", " ", await r.text())[:300]
                    raise RuntimeError(f"HTTP {r.status}: {body}")
                data = await r.json(content_type=None)
        return ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""

    async def _ask_llm(self, msgs: list[dict], effort: str = "low") -> str:
        """Groq gratuit : 8 000 tokens/minute PAR modèle. On essaie gpt-oss-120b puis gpt-oss-20b (quota à part) ;
        un modèle saturé est mis de côté le temps indiqué par Groq seulement (pas 10 min)."""
        last = None
        for key, model in self._pairs(LLM_MODELS):
            if time.monotonic() < self._llm_until.get((key, model), 0):
                continue
            try:
                raw = await self._groq_chat(key, model, msgs, effort)
                if "{" in raw:  # mode JSON strict retiré (refus « Failed to generate JSON ») : on vérifie nous-mêmes
                    return raw
                last = RuntimeError("réponse sans JSON")
                continue
            except Exception as e:
                last = e
                txt = str(e)
                if "429" in txt:
                    m = re.search(r"try again in ([0-9.]+)(ms|s)", txt)
                    wait = (float(m.group(1)) / (1000 if m.group(2) == "ms" else 1)) if m else 20.0
                    self._llm_until[(key, model)] = time.monotonic() + min(max(wait, 1.0), 60.0)
                print(f"[VOIX] IA {model} : {txt[:120]}")
        raise RuntimeError(f"IA indisponible ({type(last).__name__ if last else 'modèles saturés'})")

    def _context(self, member: discord.Member) -> str:
        guild = member.guild
        proprio = (" — PROPRIÉTAIRE du bot : pour TOUT ce qu'aucune autre action ne couvre (créer/renommer un salon, "
                   "infos du serveur, compter des membres, épingler, réagir, etc.), utilise l'action code au lieu de "
                   "dire que c'est impossible") if member.id in AUTO_FOLLOW_IDS else ""
        lines = [f"Demandeur : {member.display_name} (id {member.id}{', fille : parle-lui au féminin' if member.id in FEMININE_IDS else ''}{proprio}), "
                 f"{'ADMIN' if _is_admin(member) else 'pas admin'}, "
                 f"dans le salon {member.voice.channel.name if member.voice and member.voice.channel else '?'} "
                 f"(id {member.voice.channel.id if member.voice and member.voice.channel else '?'})."]
        lines.append("Membres en vocal (pseudo = id, salon) :")
        n = 0
        for ch in guild.voice_channels:
            for m in ch.members:
                if not m.bot and n < 60:
                    fem = ", fille : accorde au féminin" if m.id in FEMININE_IDS else ""
                    lines.append(f"{m.display_name} = {m.id} (salon {_clean_name(ch.name)}{fem})")
                    n += 1
        lines.append("Salons texte : " + ", ".join(_clean_name(c.name) for c in guild.text_channels[:60]))
        lines.append("Salons vocaux (nom = id, recopie l'id EXACT du salon demandé) :")
        lines += [f"{_clean_name(c.name)} = {c.id}" for c in guild.voice_channels]
        lines.append(f"Musique en cours : {self._mixer.music_title or 'aucune'} (volume {round(self._mixer.volume / MUSIC_VOLUME * 50)} sur 100).")
        return "\n".join(lines)

    async def _messenger(self, dest, texte: str, back) -> None:
        """Va dans `dest`, dit `texte`, puis revient dans `back` (le salon de départ)."""
        try:
            await self._go_to(dest)
            vc = dest.guild.voice_client
            if vc and vc.is_connected():
                from cogs.manege import attendre_chiffrement
                await attendre_chiffrement(vc)
                await self._speak(texte)
                print(f"[VOIX] message dit dans {dest.name} : {texte[:80]}")
        except Exception as e:
            print(f"[VOIX] message dans {getattr(dest, 'name', dest)} impossible : {type(e).__name__}: {e}")
        finally:
            if back is not None:
                try:
                    await self._go_to(back)
                except Exception as e:
                    print(f"[VOIX] retour dans {back.name} impossible : {type(e).__name__}: {e}")

    async def _run_code(self, member, code: str, description: str) -> str:
        """Exécute le code validé par le propriétaire (20 s max) et lui envoie une trace en message privé."""
        # l'IA écrit parfois une fonction complète (« async def run(): … ») au lieu du corps : on l'appelle
        fn = re.match(r"\s*async def (\w+)\(\s*\)\s*:", code)
        if fn:
            code = code.rstrip() + f"\nreturn await {fn.group(1)}()"
        src = "async def __act(bot, guild, author, discord, asyncio):\n" + "\n".join("    " + l for l in code.splitlines())
        env: dict = {"__builtins__": {k: __builtins__[k] if isinstance(__builtins__, dict) else getattr(__builtins__, k)
                                      for k in ("len", "range", "min", "max", "sum", "sorted", "list", "dict", "set",
                                                "str", "int", "float", "bool", "enumerate", "zip", "any", "all",
                                                "isinstance", "print", "round", "abs", "reversed", "tuple", "Exception")}}
        try:
            exec(compile(src, "<code vocal>", "exec"), env)
            res = await asyncio.wait_for(env["__act"](self.bot, member.guild, member, discord, asyncio), timeout=20)
            out = str(res) if res is not None else "fait"
        except Exception as e:
            out = f"erreur : {type(e).__name__}: {str(e)[:150]}"
        print(f"[VOIX] code exécuté pour {member} ({description}) -> {out[:200]}")
        try:
            await member.send(f"🧩 Code vocal exécuté : {description}\n```py\n{code[:1700]}\n```\n→ {out[:200]}")
        except Exception:
            pass
        return out

    async def _run_actions(self, member: discord.Member, actions: list, question: str = "",
                           later: list | None = None) -> list[str]:
        """Exécute les actions demandées. Les droits sont revérifiés ici (on ne se fie pas à l'IA)."""
        guild, problems = member.guild, []
        ch = self.bot.get_channel(CHANNEL_ID)
        vc = guild.voice_client
        for a in actions[:5]:
            if not isinstance(a, dict):
                continue
            kind = a.get("type")
            try:
                if kind == "code":
                    if member.id not in AUTO_FOLLOW_IDS:
                        problems.append("réservé à Freydiss")
                        continue
                    code = str(a.get("python") or "").strip()
                    if not code:
                        problems.append("pas de code")
                        continue
                    bad = _CODE_INTERDIT.search(code)
                    if bad:
                        problems.append(f"code refusé (mot interdit : {bad.group(0)})")
                        continue
                    self._pending_code[member.id] = (code, str(a.get("description") or "")[:200],
                                                     time.monotonic() + CODE_CONFIRM_S)
                    print(f"[VOIX] code en attente de confirmation pour {member} : {code[:200]!r}")
                    continue
                if kind in ("manege", "stop_manege", "timeout", "expulser", "renommer", "ecrire"):
                    if not _is_admin(member):
                        problems.append("pas admin")
                        continue
                    raison = f"Assistant vocal, demandé par {member}"
                    if kind == "ecrire":
                        k = _key(str(a.get("salon") or ""))
                        cands = [c for c in guild.text_channels if c.permissions_for(guild.me).send_messages]
                        dest = max(cands, key=lambda c: _sim(_key(_clean_name(c.name)), k), default=None) if k else None
                        texte = str(a.get("texte") or "").strip()[:1500]
                        if not dest or not texte or _sim(_key(_clean_name(dest.name)), k) < 0.5:
                            problems.append("salon texte introuvable")
                            continue
                        await dest.send(texte, allowed_mentions=discord.AllowedMentions.none())
                        print(f"[VOIX] {member} : message écrit dans #{dest.name}")
                        continue
                    manege = self.bot.get_cog("ManegeCog")
                    if kind == "stop_manege":
                        if manege is None:
                            continue
                        cibles = _resolve_members(guild, a.get("membre"), member) if a.get("membre") not in (None, "", "tous") else None
                        for k2 in [k2 for k2 in manege._runs if k2[0] == guild.id
                                   and (cibles is None or k2[1] in {c.id for c in cibles})]:
                            manege._runs[k2].cancel()
                        continue
                    cibles = _resolve_members(guild, a.get("membre"), member)
                    if not cibles:
                        problems.append("membre introuvable")
                        continue
                    for target in cibles:
                        if (target.id in AUTO_FOLLOW_IDS or target.guild_permissions.administrator) and kind in ("timeout", "expulser"):
                            problems.append(f"je touche pas à {target.display_name}")
                            continue
                        if kind == "manege":
                            if manege is None or not target.voice or (guild.id, target.id) in manege._runs:
                                continue
                            route = manege._route(target)
                            if len(route) >= 2:
                                manege._runs[(guild.id, target.id)] = asyncio.create_task(
                                    manege._ride(target, target.voice.channel, route))
                                print(f"[VOIX] {member} : manège pour {target}")
                        elif kind == "timeout":
                            minutes = max(1, min(1440, int(a.get("minutes") or 5)))
                            await target.timeout(discord.utils.utcnow() + __import__("datetime").timedelta(minutes=minutes), reason=raison)
                            print(f"[VOIX] {member} : timeout {minutes} min pour {target}")
                        elif kind == "expulser":
                            await target.kick(reason=raison)
                            print(f"[VOIX] {member} : {target} expulsé")
                        elif kind == "renommer":
                            await target.edit(nick=str(a.get("pseudo") or "")[:32] or None, reason=raison)
                            print(f"[VOIX] {member} : {target} renommé")
                    continue
                if kind == "aller_dire":
                    if not _is_admin(member):
                        problems.append("pas admin")
                        continue
                    dest = _find_channel(guild, a.get("salon"), question, member)
                    texte = str(a.get("texte") or "").strip()[:400]
                    if not isinstance(dest, (discord.VoiceChannel, discord.StageChannel)) or not texte:
                        problems.append("salon ou message introuvable")
                        continue
                    if not any(not m.bot for m in dest.members):
                        problems.append(f"personne dans {_clean_name(dest.name)}")
                        continue
                    back = vc.channel if vc and vc.is_connected() else None
                    if later is not None:  # après la réponse ici (« j'y vais »), il part dire le message puis revient
                        later.append(lambda d=dest, t=texte, b=back: self._messenger(d, t, b))
                    continue
                if kind in ("retirer_role", "ajouter_role"):
                    if not _is_admin(member):
                        problems.append("pas admin")
                        continue
                    cibles = _resolve_members(guild, a.get("membre"), member)
                    if not cibles:
                        problems.append("membre introuvable")
                        continue
                    me = guild.me
                    for target in cibles:
                        if kind == "retirer_role" and str(a.get("role", "")).lower() in ("tous", "all", "tout"):
                            roles = [r for r in target.roles if not r.is_default() and not r.managed and r < me.top_role]
                        else:
                            r = _resolve_role(guild, a.get("role"))
                            if not r:
                                problems.append("rôle introuvable")
                                break
                            if r.managed or r >= me.top_role:
                                problems.append(f"le rôle {_clean_name(r.name)} est au-dessus du mien")
                                break
                            roles = [r] if (r in target.roles) == (kind == "retirer_role") else []
                        if not roles:
                            continue
                        if kind == "retirer_role":
                            await target.remove_roles(*roles, reason=f"Assistant vocal, demandé par {member}")
                        else:
                            await target.add_roles(*roles, reason=f"Assistant vocal, demandé par {member}")
                        print(f"[VOIX] {member} : {kind} {[x.name for x in roles]} pour {target}")
                    continue
                if kind in ("muet", "sourd"):
                    if not _is_admin(member):
                        problems.append("pas admin")
                        continue
                    cibles = [t for t in _resolve_members(guild, a.get("membre"), member) if t.voice]
                    if not cibles:
                        problems.append("membre introuvable en vocal")
                        continue
                    target = cibles[0]
                    etat = a.get("etat", True)
                    etat = etat if isinstance(etat, bool) else str(etat).lower() in ("true", "1", "oui")
                    if kind == "muet":
                        await target.edit(mute=etat, reason=f"Assistant vocal, demandé par {member}")
                    else:
                        await target.edit(deafen=etat, reason=f"Assistant vocal, demandé par {member}")
                    print(f"[VOIX] {member} : {target} {kind}={etat}")
                    continue
                if kind == "venir":
                    dest = (_find_channel(guild, a.get("salon"), question, member) if a.get("salon")
                            else (member.voice.channel if member.voice else None))
                    if not isinstance(dest, (discord.VoiceChannel, discord.StageChannel)):
                        problems.append("salon introuvable")
                        continue
                    await self._go_to(dest)
                    continue
                if kind == "suivre":
                    target = guild.get_member(int(a.get("membre") or member.id)) or member
                    self._follow = (guild.id, target.id)
                    if target.id in AUTO_FOLLOW_IDS:
                        self._auto = True
                    if target.voice and target.voice.channel:
                        await self._go_to(target.voice.channel)
                    print(f"[VOIX] suit {target}")
                    continue
                if kind == "arreter_suivre":
                    self._follow = None
                    if member.id in AUTO_FOLLOW_IDS:
                        self._auto = False  # Freydiss ne veut plus être suivi d'office
                    print(f"[VOIX] ne suit plus personne (demandé par {member})")
                    continue
                if kind in ("deplacer", "deconnecter"):
                    if not _is_admin(member):
                        problems.append("pas admin")
                        continue
                    cibles = [t for t in _resolve_members(guild, a.get("membre"), member) if t.voice]
                    if not cibles:
                        problems.append("membre introuvable en vocal")
                        continue
                    if kind == "deconnecter":
                        for target in cibles:
                            await target.move_to(None, reason=f"Assistant vocal, demandé par {member}")
                            print(f"[VOIX] {member} : {target} déconnecté")
                        continue
                    dest = _find_channel(guild, a.get("salon"), question, member)
                    if not isinstance(dest, (discord.VoiceChannel, discord.StageChannel)):
                        problems.append("salon introuvable")
                        continue
                    manege = self.bot.get_cog("ManegeCog")
                    for target in cibles:
                        if target.voice and target.voice.channel == dest:
                            continue
                        if manege is not None:  # la garde de Central 46 laisse passer ce déplacement demandé par un admin
                            manege._assistant_moves.add((guild.id, target.id))
                            asyncio.get_running_loop().call_later(15, manege._assistant_moves.discard, (guild.id, target.id))
                        await target.move_to(dest, reason=f"Assistant vocal, demandé par {member}")
                        print(f"[VOIX] {member} : {target} déplacé dans {dest.name}")
                elif kind == "musique":
                    if not vc or not vc.is_connected():
                        problems.append("pas connecté")
                        continue
                    await self._play_music(vc, str(a.get("recherche") or "")[:200])
                elif kind == "stop_musique":
                    self._mixer.stop_music()
                elif kind == "volume":
                    niveau = max(0, min(100, int(a.get("niveau", 50))))
                    self._mixer.volume = MUSIC_VOLUME * niveau / 50  # 50 = volume par défaut
            except Exception as e:
                problems.append(f"{kind} : {type(e).__name__}")
                print(f"[VOIX] action {a} en échec : {type(e).__name__}: {e}")
        return problems

    def _home(self, guild) -> bool:
        ch = self.bot.get_channel(CHANNEL_ID)
        return bool(ch and guild and guild.id == ch.guild.id)

    def busy_elsewhere(self, channel) -> bool:
        """Le bot est connecté dans un AUTRE salon où il y a du monde : on ne l'en arrache pas pour un son."""
        vc = channel.guild.voice_client
        return bool(vc and vc.is_connected() and vc.channel and vc.channel != channel
                    and any(not m.bot for m in vc.channel.members))

    async def play_in(self, channel, source: discord.AudioSource, timeout: float = 30) -> bool:
        """Joue `source` dans `channel` via le mixeur, sans couper l'écoute (le bot y va si besoin, sauf s'il est
        en conversation ailleurs). Renvoie True si le son a été joué."""
        if voice_recv is None or not self._home(channel.guild) or self.busy_elsewhere(channel):
            source.cleanup()
            return False
        vc = channel.guild.voice_client
        moved = not (vc and vc.is_connected() and vc.channel == channel)
        await self._go_to(channel)
        vc = channel.guild.voice_client
        if not vc or not vc.is_connected():
            source.cleanup()
            return False
        if moved:
            from cogs.manege import attendre_chiffrement
            await attendre_chiffrement(vc)  # sinon le début du son est inaudible
        with self._mixer.lock:
            self._mixer.speech.append(source)
        end = time.monotonic() + timeout
        while source in self._mixer.speech and time.monotonic() < end:
            if not vc.is_connected():
                break
            if not vc.is_playing():
                try:
                    vc.play(self._mixer)
                except discord.ClientException:
                    pass
            await asyncio.sleep(0.1)
        with self._mixer.lock:
            pas_joue = source in self._mixer.speech
            if pas_joue:
                self._mixer.speech.remove(source)
        source.cleanup()
        return not pas_joue

    async def _go_to(self, dest) -> None:
        """Le bot se rend dans `dest` (déplacement de sa connexion, l'écoute continue)."""
        async with self._move_lock:
            vc = dest.guild.voice_client
            if vc and vc.is_connected() and vc.channel == dest:
                return
            t0 = time.monotonic()
            # move_to avec l'écoute + DAVE bloque souvent (jusqu'à 26 s puis échec) : on se déconnecte et on se
            # reconnecte directement dans le nouveau salon (~1-2 s), puis on relance l'écoute tout de suite
            if vc:
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
            vc = await dest.connect(timeout=10, cls=voice_recv.VoiceRecvClient)
            self._start_listening(vc)
            print(f"[VOIX] le bot va dans {dest.name} ({time.monotonic() - t0:.1f} s)")

    def _follow_target(self, guild):
        """Membre suivi : celui de /suis_moi, sinon Freydiss (s'il est en vocal) tant que le suivi auto est actif."""
        if self._follow:
            return guild.get_member(self._follow[1])
        if self._auto:
            for mid in AUTO_FOLLOW_IDS:
                m = guild.get_member(mid)
                if m and m.voice and m.voice.channel and m.voice.channel != guild.afk_channel:
                    return m
        return None

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        """Mode « suis-moi » : le bot change de salon en même temps que la personne suivie."""
        if member.id == self.bot.user.id and before.channel != after.channel:
            print(f"[VOIX] le bot passe de {getattr(before.channel, 'name', None)} à {getattr(after.channel, 'name', None)}")
        suivi = self._follow == (member.guild.id, member.id)
        auto = self._auto and member.id in AUTO_FOLLOW_IDS and self._follow is None
        if not (suivi or auto):
            return
        if after.channel and after.channel != before.channel and after.channel != member.guild.afk_channel:
            try:
                await self._go_to(after.channel)
            except Exception as e:
                print(f"[VOIX] suivi impossible : {type(e).__name__}: {e}")

    @app_commands.command(name="viens", description="🎙️ Le bot Brams Score vient dans ton salon vocal (tu peux ensuite lui parler : « Brams Score… »)")
    async def viens(self, interaction: discord.Interaction):
        voice = getattr(interaction.user, "voice", None)
        if not self._home(interaction.guild):
            await interaction.response.send_message("L'assistant vocal n'est disponible que sur le serveur de Brams.", ephemeral=True)
            return
        if not voice or not voice.channel:
            await interaction.response.send_message("Rejoins d'abord un salon vocal.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self._go_to(voice.channel)
            await interaction.followup.send(f"J'arrive dans {voice.channel.mention}. Dis « Brams Score… » pour me parler.", ephemeral=True)
        except Exception as e:
            print(f"[VOIX] /viens en échec : {type(e).__name__}: {e}")
            await interaction.followup.send(f"Impossible de venir : {type(e).__name__} ({str(e)[:120]}). Réessaie dans quelques secondes.", ephemeral=True)

    @app_commands.command(name="suis_moi", description="🚶 Le bot Brams Score te suit de salon vocal en salon vocal (relance pour arrêter)")
    async def suis_moi(self, interaction: discord.Interaction):
        key = (interaction.guild_id, interaction.user.id)
        auto_moi = interaction.user.id in AUTO_FOLLOW_IDS and self._auto and self._follow is None
        if self._follow == key or auto_moi:
            self._follow = None
            if interaction.user.id in AUTO_FOLLOW_IDS:
                self._auto = False
            await interaction.response.send_message("Je ne te suis plus. Relance /suis_moi pour que je te suive.", ephemeral=True)
            return
        self._follow = key
        if interaction.user.id in AUTO_FOLLOW_IDS:
            self._auto = True
        await interaction.response.send_message("Je te suis partout en vocal. Relance /suis_moi pour arrêter.", ephemeral=True)
        voice = getattr(interaction.user, "voice", None)
        if voice and voice.channel:
            try:
                await self._go_to(voice.channel)
            except Exception as e:
                print(f"[VOIX] /suis_moi : {type(e).__name__}: {e}")

    async def _speak(self, text: str) -> None:
        import edge_tts
        ch = self.bot.get_channel(CHANNEL_ID)
        vc = ch.guild.voice_client if ch else None
        if not vc or not vc.is_connected():
            return
        path = None
        stream = await self._fish_stream(text)
        if stream:
            src, close = stream
        else:
            fd, path = tempfile.mkstemp(suffix=".mp3")
            os.close(fd)
            try:
                if not await self._local_tts(text, path):
                    await edge_tts.Communicate(text, TTS_VOICE).save(path)
                src, close = discord.FFmpegPCMAudio(path, options="-vn"), (lambda: None)
            except Exception:
                os.remove(path)
                raise
        try:
            with self._mixer.lock:
                self._mixer.speech.append(src)
            end = time.monotonic() + 60
            while src in self._mixer.speech and time.monotonic() < end:
                if not vc.is_connected():
                    break
                if not vc.is_playing():  # lecture arrêtée entre-temps (ou son d'arrivée fini) : on relance
                    try:
                        vc.play(self._mixer)
                    except discord.ClientException:
                        pass
                await asyncio.sleep(0.1)
            with self._mixer.lock:  # pas jouée (déconnexion…) : on la retire
                if src in self._mixer.speech:
                    self._mixer.speech.remove(src)
            src.cleanup()  # arrête ffmpeg dans tous les cas
        finally:
            close()
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass

    async def _handle(self, user, pcm: bytes) -> None:
        self._busy.add(user.id)
        try:
            t0 = time.monotonic()
            try:
                text = await self._transcribe(_to_wav_16k_mono(pcm))
            except _SttBusy:
                if time.monotonic() - self._stt_busy_log > 60:
                    self._stt_busy_log = time.monotonic()
                    print("[VOIX] transcription saturée (quota Groq par minute) : phrases ignorées un moment")
                return
            except Exception as e:  # on ne sait pas si on lui parlait : pas d'excuse à voix haute
                print(f"[VOIX] transcription impossible : {type(e).__name__}: {str(e)[:160]}")
                return
            t_stt = time.monotonic() - t0
            if text:
                self._recent_text.append(text)
            pend = self._pending_code.get(user.id)
            if pend and time.monotonic() < pend[2]:
                low = _key(text)
                if re.search(r"\b(oui|ouais|vas y|go|valide|confirme|fais le|lance)\b", low):
                    del self._pending_code[user.id]
                    ch0 = self.bot.get_channel(CHANNEL_ID)
                    mem0 = ch0.guild.get_member(user.id) if ch0 else None
                    if mem0:
                        out = await self._run_code(mem0, pend[0], pend[1])
                        if out.startswith("erreur"):
                            await self._speak("Ça a planté, je t'ai envoyé l'erreur en privé.")
                        else:  # le résultat est dit à voix haute (« Il y a 1234 membres »…)
                            await self._speak(out[:250] if out != "fait" else "C'est fait.")
                    return
                if re.search(r"\b(non|annule|laisse|stop)\b", low):
                    del self._pending_code[user.id]
                    await self._speak("Ok, j'annule.")
                    return
            q, au_debut = _wake(text)
            m = q is not None
            if not m and time.monotonic() < self._armed.pop(user.id, 0):
                # « Brams Score. » seul puis la demande juste après : c'est un vrai ordre (pas une simple suite)
                q, au_debut, m = text.strip(), True, True
            if not m and re.search(r"(?i)\b(bra|bre)h?m|scor", text[:40]):
                print(f"[VOIX] presque le mot-clé : {text[:50]}")
            if m:
                question = q
            elif time.monotonic() < self._followup.get(user.id, 0):
                question = text.strip()  # suite de la conversation, sans « Brams »
                low = question.lower().strip(" .!?")
                if (len(question) < 3 or low in {h.strip(" .!?") for h in _HALLUCINATIONS}
                        or re.search(r"sous-titr|amara\.org|merci d'avoir regardé|^\(?rires?\)?$", low)):
                    return  # bruit transcrit en phrase inventée par Whisper
            else:
                return
            self._last_request = time.monotonic()
            asyncio.create_task(self._fish_warmup())  # la voix se prépare pendant que l'IA réfléchit
            name = getattr(user, "display_name", user.name)
            print(f"[VOIX] {name} : {text}{'' if m else ' (suite)'}")
            if not question:
                self._armed[user.id] = time.monotonic() + ARMED_S
                await self._speak("Oui ?")
                self._armed[user.id] = time.monotonic() + ARMED_S  # compté depuis la fin du « Oui ? »
                self._followup[user.id] = time.monotonic() + FOLLOWUP_S
                return
            if m and au_debut:  # réaction immédiate (son en cache) pendant que l'IA prépare la vraie réponse
                asyncio.create_task(self._speak("Hmm ?"))
            ch = self.bot.get_channel(CHANNEL_ID)
            member = ch.guild.get_member(user.id) if ch else None
            context = self._context(member) if member else ""
            suite = not m  # phrase dite sans « Brams Score » (dans les 20 s de conversation)
            note = ("\n(Phrase dite SANS t'appeler par ton nom : la personne parle peut-être à quelqu'un d'autre dans le "
                    "vocal. Si ce n'est pas clairement pour toi, réponds {\"reponse\": \"\", \"actions\": []}.)") if suite else ""
            if m and not au_debut:  # « Brams Score » au milieu de la phrase : on parle peut-être DE lui, pas À lui
                note = ("\n(Ton nom a été dit au milieu de la phrase : si on parle DE toi à quelqu'un d'autre au lieu de "
                        "te demander quelque chose, réponds {\"reponse\": \"\", \"actions\": []}.)")
            msgs = [{"role": "system", "content": SYSTEM_PROMPT}, *self._history[-4:],
                    {"role": "user", "content": f"{context}\n\n{name} te dit : {question}{note}"}]
            # Groq d'abord : Gemini met souvent plus de 10 s à répondre, trop lent pour de l'oral
            # vraie question (pourquoi, comment, explique…) ou phrase longue : l'IA réfléchit un peu plus
            vraie_question = len(question.split()) >= 10 or re.search(
                r"(?i)\b(pourquoi|comment|explique|c'est quoi|combien|quel(le)?s?|différence|conseil|calcule|histoire)\b", question)
            proprio = member is not None and member.id in AUTO_FOLLOW_IDS  # peut demander du code : plus de place
            raw = (await self._ask_llm(msgs, "medium" if (vraie_question or proprio) else "low")).strip()
            print(f"[VOIX] délais : transcription {t_stt:.1f} s, IA {time.monotonic() - t0 - t_stt:.1f} s")
            try:
                data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
            except ValueError:
                data = {"reponse": raw, "actions": []}
            answer = str(data.get("reponse") or data.get("réponse") or data.get("response") or data.get("text") or "").strip()
            actions = data.get("actions") or []
            later: list = []
            if not isinstance(actions, list):
                actions = [actions]
            if suite:  # sans « Brams », jamais de déplacement / mute / déco : trop risqué sur une phrase dite à quelqu'un d'autre
                retirees = [a for a in actions if isinstance(a, dict) and a.get("type") in ('deplacer', 'deconnecter', 'muet', 'sourd', 'retirer_role', 'ajouter_role', 'aller_dire', 'manege', 'stop_manege', 'timeout', 'expulser', 'renommer', 'ecrire')]
                if retirees:  # sans le mot-clé : il se tait (ni action, ni réponse, ni message à répéter)
                    print(f"[VOIX] actions ignorées (pas de « Brams Score ») : {retirees}")
                    return
                actions = [a for a in actions if a not in retirees]
            if not answer and not actions and (suite or not au_debut):
                return  # la phrase ne lui était pas adressée : il se tait
            if actions and member:
                print(f"[VOIX] actions : {actions}")
                problems = await self._run_actions(member, actions, question, later)
                if problems:
                    answer = (answer + " " if answer else "") + "Par contre j'ai pas réussi : " + ", ".join(problems) + "."
            if not answer:
                answer = "C'est fait." if actions else "Articule frère, j'ai rien capté."
            answer = re.sub(r"[*_`#>{}\[\]]", "", answer)[:600]
            self._history += [{"role": "user", "content": f"{name} te dit : {question}"},
                              {"role": "assistant", "content": answer}]
            self._history = self._history[-4:]
            print(f"[VOIX] réponse : {answer}")
            await self._speak(answer)
            for job in later:  # actions à faire après avoir répondu (messager)
                await job()
            self._followup[user.id] = time.monotonic() + FOLLOWUP_S
        except Exception as e:
            print(f"[VOIX] demande de {user} en échec : {type(e).__name__}: {e}")
            try:
                await self._speak("Désolé, j'ai bugué, redemande-moi.")
            except Exception:
                pass
        finally:
            self._busy.discard(user.id)


async def setup(bot):
    await bot.add_cog(AssistantVocal(bot))
