"""Assistant vocal de Central 46 : le bot écoute le salon, et quand une phrase commence par
« Brams… » il transcrit la demande (Whisper via Groq), répond avec l'IA et lit la réponse
à voix haute (edge-tts).

Réception : discord-ext-voice-recv. Il ne gère pas le chiffrement de bout en bout DAVE de
Discord : on ajoute nous-mêmes le déchiffrement DAVE (session davey de discord.py) après le
déchiffrement de transport, avant le décodage opus.
"""
import array
import asyncio
import io
import os
import re
import tempfile
import threading
import time
import wave

import aiohttp
import discord
from discord.ext import commands

try:
    from discord.ext import voice_recv
    import davey
except Exception as _e:  # paquet absent : l'assistant reste simplement inactif
    voice_recv = None
    davey = None
    print(f"[VOIX] assistant vocal désactivé : {type(_e).__name__}: {_e}")

from utils import ai

CHANNEL_ID = 1554871712137347164  # 👑・Central 46 (le bot y campe, voir cogs/manege.py)
OPUS_SILENCE = b"\xf8\xff\xfe"
RMS_VOICE = 600          # au-dessus : quelqu'un parle (PCM 16 bits)
END_SILENCE_S = 0.9      # fin de phrase après ce silence
MIN_UTTERANCE_S = 0.6
MAX_UTTERANCE_S = 15.0
BYTES_PER_S = 48000 * 2 * 2  # PCM reçu : 48 kHz, stéréo, 16 bits
TTS_VOICE = "fr-FR-HenriNeural"  # secours si fish.audio n'est pas configuré
# Même voix que les sons d'arrivée de Central 46 (faits sur fish.audio) : FISH_API_KEY et
# FISH_VOICE_ID (l'identifiant du modèle de voix, fish.audio/m/<id>) dans le .env de la VM.
FISH_TTS_URL = "https://api.fish.audio/v1/tts"
STT_MODEL = "whisper-large-v3-turbo"

# « Brams », tel que Whisper peut l'écrire, en début de phrase (après un éventuel « hey », « ok »…).
WAKE = re.compile(
    r"^\W*(?:(?:hey|eh|é|ok|okay|oh|yo|dis|allô|allo)\W+)?(?:brams?|brahms?|bram'?s|bramz|brahm'?s|brème|brem)\b[\s,.!?:;-]*",
    re.IGNORECASE,
)

SYSTEM_PROMPT = (
    "Tu es Brams Score, le bot du serveur Discord de Brams, et tu parles à l'oral dans le salon vocal "
    "Central 46. Réponds en français, ton familier et détendu, comme un pote dans le vocal. "
    "Ta réponse sera lue à voix haute : 1 à 3 phrases courtes, pas d'emoji, pas de markdown, pas de liste, "
    "pas d'URL. Si on te demande quelque chose que tu ne peux pas faire depuis le vocal, dis-le simplement."
)


def _rms(pcm: bytes) -> float:
    s = array.array("h", pcm)[::8]
    if not s:
        return 0.0
    return (sum(x * x for x in s) / len(s)) ** 0.5


def _to_wav_16k_mono(pcm: bytes) -> bytes:
    s = array.array("h", pcm)
    mono = array.array("h", s[0::6])  # canal gauche, une trame sur 3 : 48 kHz -> 16 kHz
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(mono.tobytes())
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


class AssistantVocal(commands.Cog):

    def __init__(self, bot):
        self.bot = bot
        self._lock = threading.Lock()
        self._utt: dict[int, dict] = {}       # user_id -> {buf, last_voice, user}
        self._busy: set[int] = set()          # membres dont la demande est en cours
        self._history: list[dict] = []        # derniers échanges (contexte court)
        self._stats = {"ok": 0, "fail": 0, "nouid": 0}
        self._tasks: list[asyncio.Task] = []

    async def cog_load(self) -> None:
        if voice_recv is None:
            return
        self._tasks = [asyncio.create_task(self._watch_loop()), asyncio.create_task(self._flush_loop())]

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

    async def _watch_loop(self) -> None:
        """Dès que le bot est connecté dans Central 46 avec un client capable d'écouter, on écoute."""
        await self.bot.wait_until_ready()
        last_stats = time.monotonic()
        while True:
            try:
                ch = self.bot.get_channel(CHANNEL_ID)
                vc = ch.guild.voice_client if ch else None
                if (isinstance(vc, voice_recv.VoiceRecvClient) and vc.is_connected()
                        and vc.channel == ch and not vc.is_listening()):
                    vc.listen(_Sink(self))
                    self._install_dave(vc)
                    print(f"[VOIX] écoute de {ch.name} (DAVE v{getattr(vc._connection, 'dave_protocol_version', 0)})")
                if time.monotonic() - last_stats > 600 and any(self._stats.values()):
                    print(f"[VOIX] paquets DAVE : {self._stats}")
                    self._stats.update(ok=0, fail=0, nouid=0)
                    last_stats = time.monotonic()
            except Exception as e:
                print(f"[VOIX] écoute impossible : {type(e).__name__}: {e}")
            await asyncio.sleep(5)

    def _feed(self, user, pcm: bytes) -> None:  # thread du routeur audio
        now = time.monotonic()
        loud = _rms(pcm) > RMS_VOICE
        with self._lock:
            st = self._utt.get(user.id)
            if st is None:
                if not loud:
                    return
                st = self._utt[user.id] = {"buf": bytearray(), "last_voice": now, "user": user}
            st["buf"] += pcm
            if loud:
                st["last_voice"] = now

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
                if len(st["buf"]) / BYTES_PER_S >= MIN_UTTERANCE_S and st["user"].id not in self._busy:
                    asyncio.create_task(self._handle(st["user"], bytes(st["buf"])))

    # ── Demande -> réponse ───────────────────────────────────────────────────

    async def _transcribe(self, wav: bytes) -> str:
        keys = ai.groq_keys()
        if not keys:
            raise RuntimeError("GROQ_API_KEY manquante")
        form = aiohttp.FormData()
        form.add_field("file", wav, filename="voix.wav", content_type="audio/wav")
        form.add_field("model", STT_MODEL)
        form.add_field("language", "fr")
        form.add_field("prompt", "Brams, Brams Score.")
        form.add_field("response_format", "json")
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post("https://api.groq.com/openai/v1/audio/transcriptions",
                              data=form, headers={"Authorization": f"Bearer {keys[0]}"}) as r:
                body = await r.json(content_type=None)
                if r.status != 200:
                    raise RuntimeError(f"STT HTTP {r.status}: {str(body)[:200]}")
                return (body.get("text") or "").strip()

    async def _fish_tts(self, text: str, path: str) -> bool:
        key, voice = os.environ.get("FISH_API_KEY"), os.environ.get("FISH_VOICE_ID")
        if not key or not voice:
            return False
        try:
            timeout = aiohttp.ClientTimeout(total=20)
            async with aiohttp.ClientSession(timeout=timeout) as s:
                async with s.post(FISH_TTS_URL,
                                  json={"text": text, "reference_id": voice, "format": "mp3", "latency": "balanced"},
                                  headers={"Authorization": f"Bearer {key}", "model": "s1"}) as r:
                    if r.status != 200:
                        print(f"[VOIX] fish.audio HTTP {r.status}: {(await r.text())[:200]}")
                        return False
                    with open(path, "wb") as f:
                        f.write(await r.read())
            return True
        except Exception as e:
            print(f"[VOIX] fish.audio impossible : {type(e).__name__}: {e}")
            return False

    async def _speak(self, text: str) -> None:
        import edge_tts
        ch = self.bot.get_channel(CHANNEL_ID)
        vc = ch.guild.voice_client if ch else None
        if not vc or not vc.is_connected():
            return
        fd, path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)
        try:
            if not await self._fish_tts(text, path):
                await edge_tts.Communicate(text, TTS_VOICE).save(path)
            for _ in range(40):  # un son en cours : on attend qu'il finisse (10 s max)
                if not vc.is_playing():
                    break
                await asyncio.sleep(0.25)
            if vc.is_playing() or not vc.is_connected():
                return
            loop = asyncio.get_running_loop()
            done = asyncio.Event()
            vc.play(discord.FFmpegPCMAudio(path, options="-vn"),
                    after=lambda err: loop.call_soon_threadsafe(done.set))
            await asyncio.wait_for(done.wait(), timeout=60)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    async def _handle(self, user, pcm: bytes) -> None:
        self._busy.add(user.id)
        try:
            text = await self._transcribe(_to_wav_16k_mono(pcm))
            m = WAKE.match(text)
            if not m:
                return
            question = text[m.end():].strip()
            name = getattr(user, "display_name", user.name)
            print(f"[VOIX] {name} : {text}")
            if not question:
                await self._speak("Oui ?")
                return
            msgs = [{"role": "system", "content": SYSTEM_PROMPT}, *self._history[-8:],
                    {"role": "user", "content": f"{name} te dit : {question}"}]
            # Groq d'abord : Gemini met souvent plus de 10 s à répondre, trop lent pour de l'oral
            answer = (await ai.complete(msgs, max_tokens=600, temperature=0.7, deadline=30,
                                        attempt_timeout=8, prefer="groq")).strip()
            if not answer:
                answer = "J'ai pas de réponse là, redemande-moi."
            answer = re.sub(r"[*_`#>]", "", answer)[:600]
            self._history += [{"role": "user", "content": f"{name} te dit : {question}"},
                              {"role": "assistant", "content": answer}]
            self._history = self._history[-8:]
            print(f"[VOIX] réponse : {answer}")
            await self._speak(answer)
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
