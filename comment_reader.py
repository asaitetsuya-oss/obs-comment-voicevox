"""
comment_reader.py
YouTube Live / Twitch のコメントを VOICEVOX で読み上げる OBS スクリプト

依存ライブラリ:
  python -m pip install websocket-client requests sounddevice numpy
"""

import io
import json
import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
import wave
from collections import OrderedDict, namedtuple

import obspython as obs

MISSING = []
try:
    import requests
except ImportError:
    MISSING.append("requests")
try:
    import websocket
except ImportError:
    MISSING.append("websocket-client")
try:
    import numpy as np
except ImportError:
    MISSING.append("numpy")
try:
    import sounddevice as sd
except (ImportError, OSError):
    MISSING.append("sounddevice")


def install_command():
    """OBS が使っている Python に入れるための PowerShell コマンド。"""
    exe = os.path.join(sys.exec_prefix, "python.exe")
    python = f'& "{exe}"' if os.path.isfile(exe) else "python"
    return f"{python} -m pip install {' '.join(MISSING)}"


# ─── 設定の定義 ───────────────────────────────────────────────────────────────
# 既定値・設定画面・読み込みはすべてこの表から作る。項目を増やすときは1行足す。

Setting = namedtuple("Setting", "key kind default label range")


def _s(key, kind, default, label, *range_):
    return Setting(key, kind, default, label, range_)


SETTINGS = [
    ("VOICEVOX", [
        _s("voicevox_url", "text", "http://127.0.0.1:50021", "VOICEVOX URL"),
        _s("voicevox_engine", "text",
           os.path.expandvars(r"%LOCALAPPDATA%\Programs\VOICEVOX\vv-engine\run.exe"),
           "エンジン exe パス"),
        _s("speaker_id", "speaker", 3, "スピーカー"),
        _s("audio_device", "device", "CABLE Input", "音声出力デバイス（部分一致）"),
        _s("volume_scale", "float", 1.0, "ボリューム", 0.0, 2.0, 0.05),
        _s("speed_scale", "float", 1.0, "読み上げ速度", 0.5, 2.0, 0.05),
        _s("pitch_scale", "float", 0.0, "ピッチ", -0.15, 0.15, 0.01),
        _s("intonation_scale", "float", 1.0, "イントネーション", 0.0, 2.0, 0.05),
        _s("pre_phoneme_len", "float", 0.1, "読み上げ前の無音（秒）", 0.0, 1.5, 0.05),
        _s("post_phoneme_len", "float", 0.1, "読み上げ後の無音（秒）", 0.0, 1.5, 0.05),
    ]),
    ("YouTube", [
        _s("yt_enabled", "bool", True, "YouTube 有効"),
        _s("yt_channel_url", "text", "", "チャンネル URL"),
    ]),
    ("Twitch", [
        _s("tw_enabled", "bool", True, "Twitch 有効"),
        _s("tw_channel", "text", "", "チャンネル名"),
    ]),
    ("読み上げ内容", [
        _s("read_username", "bool", True, "ユーザー名を読み上げる"),
        _s("read_format", "text", "{name}。{comment}", "コメントの形式  {name} {comment}"),
        _s("comment_len_limit_enabled", "bool", True, "コメントの文字数を制限する"),
        _s("comment_len_limit", "int", 50, "　コメント最大文字数", 1, 500, 1),
        _s("name_len_limit_enabled", "bool", True, "名前の文字数を制限する"),
        _s("name_len_limit", "int", 10, "　名前最大文字数", 1, 100, 1),
        _s("read_system_message", "bool", False, "通知を読み上げる（スパチャ金額・メンバー・サブスク・レイド）"),
        _s("exclude_gift", "bool", False, "　ギフト・ステッカーの通知は読み上げない"),
        _s("notify_read_format", "text", "{comment}", "通知の形式  {comment}"),
        _s("queue_limit", "int", 20, "読み上げ待ちの上限（超えたら古い順に捨てる）", 1, 200, 1),
    ]),
    ("除外", [
        _s("exclude_emoji", "bool", False, "絵文字を読み上げない"),
        _s("exclude_yt_stamp", "bool", False, "スタンプ・エモートを読み上げない"),
        _s("emoji_image_limit_enabled", "bool", False, "絵文字・スタンプが多いコメントを読み上げない"),
        _s("emoji_image_limit", "int", 5, "　絵文字・スタンプの上限数", 0, 50, 1),
        _s("block_users", "text", "", "除外ユーザー（カンマ区切り）"),
        _s("block_comments", "multiline", "", "除外フレーズ（行区切り）"),
    ]),
]
ALL_SETTINGS = [s for _, group in SETTINGS for s in group]

# エンジンに問い合わせる前に出しておく話者。起動後は GET /speakers の結果に置き換わる。
FALLBACK_SPEAKERS = [
    (3, "ずんだもん　ノーマル"), (1, "ずんだもん　あまあま"),
    (2, "四国めたん　ノーマル"), (0, "四国めたん　あまあま"),
    (8, "春日部つむぎ　ノーマル"), (10, "雨晴はう　ノーマル"),
    (9, "波音リツ　ノーマル"), (11, "玄野武宏　ノーマル"),
    (12, "白上虎太郎　ふつう"), (13, "青山龍星　ノーマル"),
    (14, "冥鳴ひまり　ノーマル"), (16, "九州そら　ノーマル"),
]

cfg = {s.key: s.default for s in ALL_SETTINGS}  # 更新時は丸ごと差し替える
speakers = []
session = None


def log(tag, message):
    print(f"[{tag}] {message}")


# ─── コメントの整形 ───────────────────────────────────────────────────────────
# コメントは (種類, 文字列) の並びで扱う。種類は "text" か "stamp"。

_EMOJI_BASE = (
    "[\U0001F000-\U0001F1E5\U0001F200-\U0001FAFF\u2600-\u27BF"
    "\u231A\u231B\u23E9-\u23FA\u2B05-\u2B07\u2B1B\u2B1C\u2B50\u2B55]"
)
_EMOJI_ONE = _EMOJI_BASE + "[\uFE0F\U0001F3FB-\U0001F3FF]*[\U000E0020-\U000E007F]*"
EMOJI_RE = re.compile(
    "[\U0001F1E6-\U0001F1FF]{2}"          # 国旗
    "|[0-9#*]\uFE0F?\u20E3"               # 囲み数字
    "|[\u00A9\u00AE\u203C\u2049\u2122\u2139\u2194-\u21AA]\uFE0F"
    f"|{_EMOJI_ONE}(?:\u200D(?:{_EMOJI_ONE}|[\u2640\u2642\u2695]\uFE0F?))*"
)


def _name_key(name):
    return name.strip().lstrip("@").lower()


def is_blocked_user(c, *names):
    blocked = {_name_key(u) for u in c["block_users"].split(",")} - {""}
    return any(_name_key(n) in blocked for n in names)


def is_blocked_text(c, text):
    phrases = (p.strip().lower() for p in c["block_comments"].splitlines())
    return any(p and p in text.lower() for p in phrases)


def _fill(fmt, **values):
    # 1回で置き換える。コメント本文に {name} と書かれても展開しない。
    return re.sub(r"\{(name|comment)\}", lambda m: values.get(m.group(1), ""), fmt)


def build_comment(c, name, parts):
    """読み上げる文を返す。読まないコメントなら None。"""
    if is_blocked_text(c, "".join(value for _, value in parts)):
        return None

    if c["emoji_image_limit_enabled"]:
        count = sum(1 if kind == "stamp" else len(EMOJI_RE.findall(value))
                    for kind, value in parts)
        if count > c["emoji_image_limit"]:
            return None

    if c["exclude_yt_stamp"]:
        parts = [p for p in parts if p[0] != "stamp"]
    message = "".join(value for _, value in parts)
    name = name.lstrip("@")
    if c["exclude_emoji"]:
        message = EMOJI_RE.sub("", message)
        name = EMOJI_RE.sub("", name)
    message = " ".join(message.split())
    if not message:
        return None

    if c["comment_len_limit_enabled"]:
        message = message[:c["comment_len_limit"]]
    if c["name_len_limit_enabled"]:
        name = name[:c["name_len_limit"]]
    fmt = c["read_format"] or "{name}。{comment}"
    return _fill(fmt if c["read_username"] else "{comment}", name=name, comment=message)


# ─── VOICEVOX ─────────────────────────────────────────────────────────────────

def fetch_speakers(url):
    res = requests.get(f"{url}/speakers", timeout=3)
    res.raise_for_status()
    return [
        (style["id"], f"{sp['name']}　{style['name']}")
        for sp in res.json() for style in sp["styles"]
        if style.get("type", "talk") == "talk"
    ]


class Engine:
    """VOICEVOX エンジン。自分で起動したときだけ終了させる。"""

    def __init__(self, stop):
        self.stop_event = stop
        self.proc = None
        self.lock = threading.Lock()

    @staticmethod
    def url():
        return cfg["voicevox_url"].strip().rstrip("/")

    def alive(self):
        try:
            return requests.get(f"{self.url()}/version", timeout=2).ok
        except requests.RequestException:
            return False

    def ensure(self):
        """使える状態なら True。起動していなければ起動して待つ。"""
        if self.alive():
            return True
        exe = cfg["voicevox_engine"].strip().strip('"')
        with self.lock:
            if self.stop_event.is_set():
                return False
            if self.proc is None or self.proc.poll() is not None:
                log("VOICEVOX", f"起動中: {exe}")
                try:
                    self.proc = subprocess.Popen(
                        [exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except OSError as e:
                    log("VOICEVOX", f"起動できません: {e}")
                    return False
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not self.stop_event.wait(1):
            if self.alive():
                log("VOICEVOX", "起動完了")
                return True
            if self.proc.poll() is not None:
                log("VOICEVOX", f"エンジンが終了しました（コード {self.proc.returncode}）")
                return False
        if not self.stop_event.is_set():
            log("VOICEVOX", "60秒待っても応答がありません")
        return False

    def shutdown(self):
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                return
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            log("VOICEVOX", "終了しました")


# ─── ワーカー ─────────────────────────────────────────────────────────────────

class Worker(threading.Thread):
    tag = ""

    def __init__(self, owner):
        super().__init__(daemon=True)
        self.owner = owner
        self.stop_event = owner.stop_event
        self._last_status = None

    @property
    def stopped(self):
        return self.stop_event.is_set()

    def status(self, message):
        """同じ状態が続く間は1回だけログに出す。"""
        if message != self._last_status:
            self._last_status = message
            log(self.tag, message)


class Speaker(Worker):
    tag = "読み上げ"
    RETRY = 30  # エンジンを起動できなかったとき、次に試すまでの秒数

    def run(self):
        global speakers
        self.http = requests.Session()
        self.retry_at = 0
        if self._engine_ready():
            try:
                speakers = fetch_speakers(Engine.url())
            except (requests.RequestException, ValueError, KeyError) as e:
                log(self.tag, f"話者一覧を取得できません: {e}")
        while not self.stopped:
            try:
                text = self.owner.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._speak(text)
            except requests.ConnectionError:
                if self._engine_ready():
                    self._speak_again(text)
            except Exception as e:
                log(self.tag, f"エラー: {e}")

    def _engine_ready(self):
        if time.monotonic() < self.retry_at:
            return False
        ready = self.owner.engine.ensure()
        self.retry_at = 0 if ready else time.monotonic() + self.RETRY
        return ready

    def _speak_again(self, text):
        try:
            self._speak(text)
        except Exception as e:
            log(self.tag, f"エラー: {e}")

    def _speak(self, text):
        audio, rate = self._synthesize(text)
        if self.stopped:
            return
        sd.play(audio, samplerate=rate, device=self._device())
        try:
            while sd.get_stream().active and not self.stop_event.wait(0.03):
                pass
        finally:
            sd.stop()

    def _synthesize(self, text):
        c = cfg
        url = Engine.url()
        res = self.http.post(f"{url}/audio_query", timeout=10,
                             params={"text": text, "speaker": c["speaker_id"]})
        res.raise_for_status()
        query = res.json()
        query.update(
            volumeScale=c["volume_scale"],
            speedScale=c["speed_scale"],
            pitchScale=c["pitch_scale"],
            intonationScale=c["intonation_scale"],
            prePhonemeLength=c["pre_phoneme_len"],
            postPhonemeLength=c["post_phoneme_len"],
        )
        res = self.http.post(f"{url}/synthesis", timeout=60, json=query,
                             params={"speaker": c["speaker_id"]})
        res.raise_for_status()
        with wave.open(io.BytesIO(res.content)) as wav:
            frames = np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16)
            return frames.reshape(-1, wav.getnchannels()), wav.getframerate()

    def _device(self):
        hint = cfg["audio_device"].strip().lower()
        if not hint:
            return None
        for i, d in enumerate(sd.query_devices()):
            if d["max_output_channels"] > 0 and hint in d["name"].lower():
                return i
        self.status(f"「{cfg['audio_device']}」が見つからないため、既定のデバイスで再生します")
        return None


class Source(Worker):
    """コメント取得元。設定で対象が変わったら、つなぎ直す。"""

    def target(self):
        """接続先。無効・未設定なら空文字。"""
        raise NotImplementedError

    def session(self, target):
        """つないで読み続ける。戻り値は、次につなぐまでの秒数。"""
        raise NotImplementedError

    def run(self):
        while not self.stopped:
            target = self.target()
            if not target:
                self.stop_event.wait(1)
                continue
            try:
                delay = self.session(target)
            except Exception as e:
                self.status(f"切断: {e}")
                delay = 10
            self.pause(delay, target)

    def changed(self, target):
        return self.stopped or self.target() != target

    def pause(self, seconds, target):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not self.changed(target):
            self.stop_event.wait(min(1, max(0, deadline - time.monotonic())))

    def comment(self, name, parts, *aliases):
        c = cfg
        if not is_blocked_user(c, name, *aliases):
            self.owner.say(build_comment(c, name, parts))

    def notify(self, name, text, gift=False):
        c = cfg
        if (not c["read_system_message"] or (gift and c["exclude_gift"])
                or is_blocked_user(c, name) or is_blocked_text(c, text)):
            return
        self.owner.say(_fill(c["notify_read_format"] or "{comment}",
                             name=name.lstrip("@"), comment=text))


# ─── YouTube（非公式 API） ────────────────────────────────────────────────────

YT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Accept-Language": "ja,en;q=0.9",
}


def yt_video_id(url):
    m = re.search(r"(?:[?&]v=|youtu\.be/|/live/)([\w-]{11})(?![\w-])", url)
    return m.group(1) if m else None


def yt_live_url(url):
    """チャンネル URL（/streams などが付いていてもよい）か @ハンドルを /live に直す。"""
    m = re.search(r"(@[^/?#\s]+|(?:channel|c|user)/[^/?#\s]+)", url)
    return f"https://www.youtube.com/{m.group(1)}/live" if m else None


def yt_plain(node):
    """simpleText / runs のどちらの形でも文字列にする。"""
    node = node or {}
    return node.get("simpleText") or "".join(r.get("text", "") for r in node.get("runs", []))


def yt_parts(message):
    parts = []
    for run in (message or {}).get("runs", []):
        emoji = run.get("emoji")
        if emoji is None:
            parts.append(("text", run.get("text", "")))
        elif emoji.get("isCustomEmoji"):
            label = (emoji.get("shortcuts") or [""])[0].strip(":_")
            parts.append(("stamp", label.replace("-", " ").replace("_", " ")))
        else:
            parts.append(("text", emoji.get("emojiId", "")))
    return parts


def yt_continuation(chat):
    for c in chat.get("continuations", []):
        for data in c.values():
            if isinstance(data, dict) and data.get("continuation"):
                return data["continuation"], data.get("timeoutMs", 3000) / 1000
    return None, 0


class YouTube(Source):
    tag = "YouTube"

    def __init__(self, owner):
        super().__init__(owner)
        self.seen = OrderedDict()
        self.started_usec = time.time() * 1e6

    def target(self):
        c = cfg
        return c["yt_channel_url"].strip() if c["yt_enabled"] else ""

    def session(self, target):
        http = requests.Session()
        http.headers.update(YT_HEADERS)

        video_id = yt_video_id(target) or self._find_live(http, target)
        if not video_id:
            return 30
        continuation, version = self._open_chat(http, video_id)
        if not continuation:
            self.status(f"チャットを開けません（終了済みかチャット無効）: {video_id}")
            return 30
        self.status(f"接続しました: {video_id}")

        errors = 0
        while not self.changed(target):
            try:
                chat = self._poll(http, continuation, version)
                errors = 0
            except (requests.RequestException, ValueError):
                errors += 1
                if errors >= 5:
                    raise
                self.pause(2 * errors, target)
                continue
            for action in chat.get("actions", []):
                for kind, item in action.get("addChatItemAction", {}).get("item", {}).items():
                    self._on_item(kind, item)
            continuation, interval = yt_continuation(chat)
            if not continuation:
                self.status("配信が終了しました")
                return 30
            # 返ってくる間隔はプッシュ通知が前提で長いので、3秒までに縮める
            self.pause(min(max(interval, 1), 3), target)
        return 0

    def _find_live(self, http, target):
        url = yt_live_url(target)
        if not url:
            self.status(f"チャンネル URL を読み取れません: {target}")
            return None
        res = http.get(url, timeout=10)
        if res.status_code == 404:
            self.status(f"チャンネルが見つかりません: {target}")
            return None
        res.raise_for_status()
        # 配信中（待機所を含む）だけ canonical が動画になる。それ以外はチャンネルを指す。
        m = re.search(r'<link rel="canonical" href="[^"]*[?&]v=([\w-]{11})"', res.text)
        if not m:
            self.status("配信の開始を待っています")
            return None
        return m.group(1)

    @staticmethod
    def _open_chat(http, video_id):
        res = http.get("https://www.youtube.com/live_chat", timeout=10,
                       params={"v": video_id, "is_popout": "1"})
        res.raise_for_status()
        data = re.search(r'ytInitialData"?\]?\s*=\s*(?=\{)', res.text)
        version = re.search(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"', res.text)
        if not data or not version:
            raise RuntimeError("チャットページの形式が変わっています")
        page, _ = json.JSONDecoder().raw_decode(res.text, data.end())
        chat = page.get("contents", {}).get("liveChatRenderer")
        if not chat:
            return None, None
        # 既定の「トップチャット」は一部のコメントが省かれるので、全件の「チャット」を選ぶ
        try:
            menu = (chat["header"]["liveChatHeaderRenderer"]["viewSelector"]
                    ["sortFilterSubMenuRenderer"]["subMenuItems"])
            continuation = menu[1]["continuation"]["reloadContinuationData"]["continuation"]
        except (KeyError, IndexError):
            continuation, _ = yt_continuation(chat)
        return continuation, version.group(1)

    @staticmethod
    def _poll(http, continuation, version):
        res = http.post(
            "https://www.youtube.com/youtubei/v1/live_chat/get_live_chat",
            params={"prettyPrint": "false"}, timeout=10,
            json={
                "context": {"client": {"clientName": "WEB", "clientVersion": version,
                                       "hl": "ja", "gl": "JP"}},
                "continuation": continuation,
            },
        )
        res.raise_for_status()
        return res.json().get("continuationContents", {}).get("liveChatContinuation", {})

    def _on_item(self, kind, item):
        msg_id = item.get("id")
        if not msg_id or msg_id in self.seen:
            return
        self.seen[msg_id] = True
        if len(self.seen) > 5000:
            self.seen.popitem(last=False)
        # 接続直後は過去のコメントも届く。スクリプト起動より前のものは読まない。
        if int(item.get("timestampUsec", self.started_usec)) < self.started_usec:
            return

        name = yt_plain(item.get("authorName"))
        amount = yt_plain(item.get("purchaseAmountText"))
        shown = name.lstrip("@")

        if kind == "liveChatPaidMessageRenderer":
            self.notify(name, f"{shown}さんから{amount}のスーパーチャット")
        elif kind == "liveChatPaidStickerRenderer":
            self.notify(name, f"{shown}さんから{amount}のスーパーステッカー", gift=True)
        elif kind == "liveChatMembershipItemRenderer":
            milestone = yt_plain(item.get("headerPrimaryText"))
            self.notify(name, f"{shown}さん、{milestone}" if milestone
                        else f"{shown}さんがメンバーになりました")
        elif kind == "liveChatSponsorshipsGiftPurchaseAnnouncementRenderer":
            header = item.get("header", {}).get("liveChatSponsorshipsHeaderRenderer", {})
            name = yt_plain(header.get("authorName"))
            self.notify(name, f"{name.lstrip('@')}さん、{yt_plain(header.get('primaryText'))}",
                        gift=True)
        elif kind != "liveChatTextMessageRenderer":
            return
        if item.get("message"):
            self.comment(name, yt_parts(item["message"]))


# ─── Twitch（匿名の IRC over WebSocket） ──────────────────────────────────────

IRC_RE = re.compile(
    r"(?:@(?P<tags>\S+) +)?(?::(?P<prefix>\S+) +)?(?P<command>\S+)"
    r"(?P<params>(?: +[^:\s]\S*)*)(?: +:(?P<text>.*))?", re.S)
_TAG_ESCAPES = {"s": " ", ":": ";", "r": "\r", "n": "\n"}


def parse_irc(line):
    m = IRC_RE.match(line)
    if not m:
        return {}, "", "", ""
    tags = {}
    for tag in (m["tags"] or "").split(";"):
        key, _, value = tag.partition("=")
        tags[key] = re.sub(r"\\(.)", lambda e: _TAG_ESCAPES.get(e[1], e[1]), value)
    return tags, (m["prefix"] or "").split("!")[0], m["command"], m["text"] or ""


def twitch_parts(text, emotes):
    """emotes タグ（例: 25:0-4,6-10/1902:12-16）の位置で、エモートを切り分ける。"""
    spans = sorted((int(a), int(b) + 1) for a, b in re.findall(r"(\d+)-(\d+)", emotes))
    parts, pos = [], 0
    for start, end in spans:
        parts += [("text", text[pos:start]), ("stamp", text[start:end])]
        pos = end
    return parts + [("text", text[pos:])]


class Twitch(Source):
    tag = "Twitch"
    URL = "wss://irc-ws.chat.twitch.tv:443"

    def target(self):
        c = cfg
        if not c["tw_enabled"]:
            return ""
        name = c["tw_channel"].strip().split("?")[0].rstrip("/")
        return name.rsplit("/", 1)[-1].lstrip("#@").lower()

    def session(self, target):
        # 証明書は requests と同じ certifi の一覧で検証する
        ws = websocket.create_connection(
            self.URL, timeout=10, sslopt={"ca_certs": requests.certs.where()})
        try:
            ws.send("CAP REQ :twitch.tv/tags twitch.tv/commands")
            ws.send(f"NICK justinfan{random.randint(10000, 99999)}")
            ws.send(f"JOIN #{target}")
            ws.settimeout(1)
            return self._read(ws, target)
        finally:
            ws.close()

    def _read(self, ws, target):
        opened = last = time.monotonic()
        joined = pinged = False
        while not self.changed(target):
            now = time.monotonic()
            if not joined and now - opened > 15:
                self.status(f"チャンネルに入れません。名前を確認してください: {target}")
                return 30
            if now - last > 90:
                raise RuntimeError("応答がありません")
            if now - last > 60 and not pinged:
                ws.send("PING :tmi.twitch.tv")
                pinged = True
            try:
                raw = ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            if not raw:
                raise RuntimeError("サーバーが接続を閉じました")
            last, pinged = time.monotonic(), False

            for line in filter(None, raw.split("\r\n")):
                tags, nick, command, text = parse_irc(line)
                if command == "PING":
                    ws.send(f"PONG :{text}")
                elif command == "ROOMSTATE" and not joined:
                    joined = True
                    self.status(f"接続しました: {target}")
                elif command == "RECONNECT":
                    return 1
                elif command == "NOTICE":
                    log(self.tag, text)
                elif command == "PRIVMSG":
                    self._message(tags, nick, text)
                elif command == "USERNOTICE":
                    self._usernotice(tags, text)
        return 0

    def _message(self, tags, nick, text):
        action = re.fullmatch(r"\x01ACTION (.*)\x01", text, re.S)  # /me
        if action:
            text = action[1]
        if not text.startswith("!"):
            self.comment(tags.get("display-name") or nick,
                         twitch_parts(text, tags.get("emotes", "")), nick)

    def _usernotice(self, tags, text):
        login = tags.get("login", "")
        name = tags.get("display-name") or login
        kind = tags.get("msg-id")
        get = lambda key: tags.get(f"msg-param-{key}", "")
        if kind == "sub":
            self.notify(name, f"{name}さんがサブスクしました")
        elif kind == "resub":
            self.notify(name, f"{name}さんがサブスク{get('cumulative-months')}か月目です")
        elif kind == "submysterygift":
            self.notify(name, f"{name}さんがサブスクを{get('mass-gift-count')}個贈りました", gift=True)
        elif kind == "subgift" and not get("community-gift-id"):  # まとめ贈りの内訳は読まない
            self.notify(name, f"{name}さんが{get('recipient-display-name')}さんにサブスクを贈りました",
                        gift=True)
        elif kind == "raid":
            self.notify(name, f"{name}さんが{get('viewerCount')}人でレイドしました")
        if text:
            self.comment(name, twitch_parts(text, tags.get("emotes", "")), login)


# ─── 起動から停止までのひとまとまり ───────────────────────────────────────────

class Session:
    """停止の合図を起動ごとに持つので、再読み込みしても前回のスレッドは復活しない。"""

    def __init__(self):
        self.stop_event = threading.Event()
        self.queue = queue.Queue()
        self.engine = Engine(self.stop_event)
        self.workers = [Speaker(self), YouTube(self), Twitch(self)]

    def start(self):
        for w in self.workers:
            w.start()

    def say(self, text):
        if not text or self.stop_event.is_set():
            return
        while self.queue.qsize() >= cfg["queue_limit"]:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                break
        self.queue.put(text)

    def close(self):
        self.stop_event.set()
        self.engine.shutdown()
        deadline = time.monotonic() + 2
        for w in self.workers:
            w.join(max(0, deadline - time.monotonic()))


# ─── OBS から呼ばれる関数 ─────────────────────────────────────────────────────

def script_description():
    text = ("YouTube Live / Twitch のコメントを VOICEVOX で読み上げます。\n"
            "VOICEVOX エンジンは自動で起動・終了します。")
    if MISSING:
        text += ("\n\n【動作に必要なライブラリがありません】\n"
                 "PowerShell で次を実行し、OBS を再起動してください。\n"
                 f"{install_command()}")
    return text


_ACCESS = {  # 種類 → OBS の型名
    "text": "string", "multiline": "string", "device": "string",
    "bool": "bool", "int": "int", "speaker": "int", "float": "double",
}


def script_defaults(settings):
    for s in ALL_SETTINGS:
        getattr(obs, f"obs_data_set_default_{_ACCESS[s.kind]}")(settings, s.key, s.default)


def script_update(settings):
    global cfg
    cfg = {s.key: getattr(obs, f"obs_data_get_{_ACCESS[s.kind]}")(settings, s.key)
           for s in ALL_SETTINGS}


def _fill_speakers(prop):
    obs.obs_property_list_clear(prop)
    for speaker_id, label in speakers or FALLBACK_SPEAKERS:
        obs.obs_property_list_add_int(prop, label, speaker_id)


def _output_devices():
    if "sounddevice" in MISSING:
        return []
    try:
        api = sd.default.hostapi
        return list(dict.fromkeys(
            d["name"] for d in sd.query_devices()
            if d["hostapi"] == api and d["max_output_channels"] > 0))
    except Exception as e:
        log("設定", f"音声デバイスを取得できません: {e}")
        return []


def _add_property(props, s):
    if s.kind == "bool":
        obs.obs_properties_add_bool(props, s.key, s.label)
    elif s.kind == "int":
        obs.obs_properties_add_int(props, s.key, s.label, *s.range)
    elif s.kind == "float":
        obs.obs_properties_add_float_slider(props, s.key, s.label, *s.range)
    elif s.kind == "speaker":
        _fill_speakers(obs.obs_properties_add_list(
            props, s.key, s.label, obs.OBS_COMBO_TYPE_LIST, obs.OBS_COMBO_FORMAT_INT))
        obs.obs_properties_add_button(props, "refresh_speakers", "スピーカー一覧を更新", on_refresh)
    elif s.kind == "device":
        prop = obs.obs_properties_add_list(
            props, s.key, s.label, obs.OBS_COMBO_TYPE_EDITABLE, obs.OBS_COMBO_FORMAT_STRING)
        for name in _output_devices():
            obs.obs_property_list_add_string(prop, name, name)
    else:
        obs.obs_properties_add_text(
            props, s.key, s.label,
            obs.OBS_TEXT_MULTILINE if s.kind == "multiline" else obs.OBS_TEXT_DEFAULT)


def script_properties():
    props = obs.obs_properties_create()
    for i, (title, group) in enumerate(SETTINGS):
        inner = obs.obs_properties_create()
        for s in group:
            _add_property(inner, s)
        obs.obs_properties_add_group(props, f"group_{i}", title, obs.OBS_GROUP_NORMAL, inner)
    obs.obs_properties_add_button(props, "test", "テスト読み上げ", on_test)
    return props


def on_refresh(props, _prop):
    global speakers
    if MISSING:
        log("設定", "先にライブラリを入れてください:\n" + install_command())
        return False
    try:
        speakers = fetch_speakers(Engine.url())
    except Exception as e:
        log("設定", f"話者一覧を取得できません: {e}")
        return False
    _fill_speakers(obs.obs_properties_get(props, "speaker_id"))
    return True


def on_test(_props, _prop):
    if MISSING:
        log("設定", "先にライブラリを入れてください:\n" + install_command())
    elif session:
        session.say(build_comment(cfg, "テスト", [("text", "コメントの読み上げテストです")]))
    return False


def script_load(settings):
    global session
    script_update(settings)
    if MISSING:
        log("起動", "ライブラリがありません。PowerShell で次を実行し、OBS を再起動してください:\n"
                    + install_command())
        return
    session = Session()
    session.start()


def script_unload():
    global session
    if session:
        session.close()
        session = None
