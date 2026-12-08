"""Resolve an unrecognized covering screen without app-specific knowledge.

The runner used to stop whenever the foreground contained an overlay that no pack had
declared. That protected real state (a workout summary, a destructive confirmation), but
it also turned ordinary onboarding tips, informational alerts and paywall sheets into
permanent blockers. This module recognizes the common, safe shapes and remembers the
decision globally, keyed by app bundle, platform and a signature of the visible cover.

It is deliberately conservative:
- controls are read only from the covering subtree, never from the page beneath it;
- permission prompts are refused (choosing Allow/Don't Allow is a product decision);
- destructive confirmations choose the dismissing option (Cancel/Keep/Not now) or refuse;
- unknown controls and ordinary pages are not dismissed automatically;
- a decision is learned only after its dismissal was sent and the cover changed, so the
  same cover is immediate on the next run and in every workspace using the same app.

The store is independent of packs and projects:
`$COMPANION_DATA/learned-coverings.json` (normally ~/.local/share/simulator-companion).
"""
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
import unicodedata

import paths
from screen_evidence import OVERLAY_ROLES, _parse_windows

STORE = "learned-coverings.json"
LEARN_ENV = "COMPANION_LEARN_COVERS"

_CLOSE = {
    "back", "close", "dismiss", "not now", "later", "no thanks", "cancel", "remind me later", "maybe later",
    "关闭", "取消", "稍后", "以后再说", "暂不", "닫기", "취소", "나중에",
    "閉じる", "キャンセル", "後で", "schließen", "abbrechen", "später", "fermer", "annuler",
    "plus tard", "cerrar", "cancelar", "más tarde", "chiudere", "annulla", "più tardi",
    "fechar", "mais tarde", "закрыть", "отмена", "позже", "sluiten", "annuleren",
    "zamknij", "anuluj", "później", "stäng", "avbryt", "senare", "luk", "annuller", "senere",
    "lukk", "kapat", "iptal", "daha sonra", "đóng", "hủy", "để sau", "ปิด", "ยกเลิก", "ภายหลัง",
}
_DISMISS_IDS = {"backbutton", "closebutton", "xmark", "close", "dismiss"}
# A control containing one of these is never chosen, even when it also contains a close word.
_UNSAFE = {
    "delete", "discard", "remove", "erase", "reset", "stop", "end", "finish",
    "sign out", "log out", "purchase", "buy", "subscribe", "upgrade", "allow",
    "don't allow", "dont allow", "deny", "turn on", "turn off", "enable",
    "disable", "uninstall", "clear", "restore", "delete account", "remove account",
    "close account", "cancel subscription", "unsubscribe", "block", "report",
    "删除", "刪除", "丢弃", "丟棄", "移除", "抹掉", "重置", "清空", "结束", "結束",
    "停止", "购买", "購買", "订阅", "訂閱", "升级", "升級", "允许", "允許",
    "不允许", "不允許", "拒绝", "拒絕", "开启", "開啟", "关闭账户", "關閉帳戶",
    "退出登录", "退出登錄", "注销", "註銷", "解绑", "解除绑定", "恢复", "恢復",
    "删除账户", "刪除帳戶", "取消订阅", "取消訂閱", "删除应用", "刪除應用",
    "löschen", "entfernen", "verwerfen", "beenden", "stoppen", "kaufen",
    "abonnieren", "aktualisieren", "erlauben", "zulassen", "supprimer",
    "effacer", "arrêter", "terminer", "acheter", "s'abonner", "autoriser",
    "eliminar", "borrar", "detener", "terminar", "comprar", "suscribirse",
    "permitir", "elimina", "cancella", "arresta", "termina", "acquista",
    "abbonati", "consenti", "apagar", "excluir", "parar", "encerrar", "comprar",
    "assinar", "permitir", "удалить", "стереть", "остановить", "завершить",
    "купить", "подписаться", "разрешить", "verwijderen", "wissen",
    "stoppen", "beëindigen", "kopen", "abonneren", "toestaan", "usuń",
    "wyczyść", "zatrzymaj", "zakończ", "kup", "subskrybuj", "zezwól",
    "radera", "rensa", "stoppa", "avsluta", "köp", "prenumerera", "tillåt",
    "slett", "fjern", "stopp", "avslutt", "kjøp", "abonner", "tillat",
    "sil", "kaldır", "durdur", "bitir", "satın al", "abone ol", "izin ver",
    "xóa", "xoá", "dừng", "kết thúc", "mua", "đăng ký", "cho phép",
    "ลบ", "หยุด", "สิ้นสุด", "ซื้อ", "สมัคร", "อนุญาต",
}
# Use these only to explain a refusal, never to decide that an acknowledgment is safe.
_DESTRUCTIVE_CONTEXT = {
    "delete", "discard", "remove", "erase", "reset", "sign out", "log out",
    "purchase", "buy", "subscribe", "upgrade", "will be lost", "will be deleted",
    "cannot be undone", "can't be undone", "permanently", "end workout",
    "stop workout", "finish workout", "lose your", "lost",
    "删除", "刪除", "丢弃", "丟棄", "移除", "抹掉", "重置", "清空", "退出登录",
    "退出登錄", "注销", "註銷", "购买", "購買", "订阅", "訂閱", "升级", "升級",
    "无法撤销", "無法撤銷", "不可恢复", "不可恢復", "永久删除", "永久刪除",
    "结束运动", "結束運動", "停止运动", "停止運動", "丢失", "遺失",
    "löschen", "verwerfen", "entfernen", "beenden", "kaufen", "abonnieren",
    "supprimer", "effacer", "arrêter", "acheter", "s'abonner", "eliminar",
    "borrar", "comprar", "suscribirse", "elimina", "cancella", "acquista",
    "abbonati", "apagar", "excluir", "comprar", "assinar", "удалить",
    "стереть", "купить", "подписаться", "verwijderen", "wissen", "kopen",
    "abonneren", "usuń", "wyczyść", "kup", "subskrybuj", "radera", "rensa",
    "köp", "prenumerera", "slett", "fjern", "kjøp", "abonner", "sil",
    "kaldır", "satın al", "abone ol", "xóa", "xoá", "mua", "đăng ký",
    "ลบ", "ซื้อ", "สมัคร",
}
_PERMISSION = {
    "allow", "allow once", "allow while using", "allow while using the app",
    "don't allow", "dont allow", "ask app not to track", "deny", "block",
    "允许", "允許", "不允许", "不允許", "仅在使用时", "僅在使用時",
    "始终允许", "始終允許", "拒绝", "拒絕", "一次", "询问", "詢問",
    "erlauben", "zulassen", "nicht erlauben", "autoriser", "ne pas autoriser",
    "permitir", "no permitir", "consenti", "non consentire", "permitir",
    "não permitir", "разрешить", "запретить", "toestaan", "niet toestaan",
    "zezwól", "nie zezwalaj", "tillåt", "tillat", "izin ver", "izin verme",
    "cho phép", "không cho phép", "อนุญาต", "ไม่อนุญาต",
}


@dataclass(frozen=True)
class Control:
    selector: dict
    text: str
    in_scope: bool

    @property
    def normalized(self):
        return normalize(self.text)


@dataclass
class Cover:
    kind: str
    scope: dict
    texts: list[str]
    controls: list[Control]
    signature: str


@dataclass
class Decision:
    action: str
    control: dict = field(default_factory=dict)
    reason: str = ""
    signature: str = ""
    learned: bool = False
    kind: str = ""
    store_key: str = ""
    scope: dict = field(default_factory=dict)

    @property
    def is_dismiss(self):
        return self.action == "tap"

    def dismiss_command(self, snapshot):
        # XCTest prints object addresses that may change even when the displayed tree does not.
        tree = re.sub(r"(?m)^( *(?:→\s*)?(?:Attributes: )?\w+(?: \(Main\))?, )0x[0-9a-fA-F]+(?=,)", r"\g<1><address>", snapshot)
        return dict(action="dismissCover", **self.control, coverScope=self.scope,
                    coverTree=hashlib.sha256(tree.encode("utf-8")).hexdigest())


def normalize(text):
    text = unicodedata.normalize("NFKC", text or "").casefold()
    text = re.sub(r"\d+", "#", text)
    text = re.sub(r"\s+", " ", text).strip(" .,:;!?()[]{}<>「」『』【】")
    return text


def _has(text, phrases):
    for phrase in phrases:
        if not phrase:
            continue
        if phrase.isascii():
            if re.search(r"(?<![a-z])" + re.escape(phrase) + r"(?![a-z])", text):
                return True
        elif phrase in text:
            return True
    return False


def _selector(attrs):
    return {key: attrs[key] for key in ("role", "identifier", "label", "title") if attrs.get(key)}


def _subtree(nodes, index):
    depth = nodes[index][0]
    end = next((i for i in range(index + 1, len(nodes)) if nodes[i][0] <= depth), len(nodes))
    return nodes[index:end]


def _content_window(windows):
    """The topmost substantial window when there is no overlay role to identify it."""
    usable = []
    for left, top, width, height, nodes in windows:
        if width < 24 or height < 24:
            continue
        if nodes and all(attrs["role"] == "StatusBar" for _, attrs, _ in nodes):
            continue
        usable.append((left, top, width, height, nodes))
    if not usable:
        return None
    usable.sort(key=lambda item: item[2] * item[3], reverse=True)
    largest = usable[0]
    # A second full-size window without an overlay role is ambiguous on iOS/watchOS.
    if len(usable) > 1 and usable[1][2] * usable[1][3] >= largest[2] * largest[3] * 0.5:
        return None
    return largest


def cover(snapshot):
    """Return the visible covering screen, or None when the foreground is an ordinary page."""
    windows = _parse_windows(snapshot)
    if not windows:
        return None
    foreground = None
    for *_, nodes in windows:
        for position, (_, attrs, _) in enumerate(nodes):
            if attrs["role"] in OVERLAY_ROLES:
                foreground = _subtree(nodes, position)
    if foreground is not None:
        scope = _selector(foreground[0][1])
        kind = scope["role"].casefold()
        scoped_nodes = foreground
    else:
        window = _content_window(windows)
        if window is None:
            return None
        foreground = window[-1]
        kind, scope, scoped_nodes = "window", None, []
        for position, (_, attrs, _) in enumerate(foreground):
            identifier = (attrs.get("identifier") or "").casefold()
            if attrs["role"] == "NavigationBar" and ("presentation" in identifier or "sheet" in identifier):
                scope, scoped_nodes = _selector(attrs), _subtree(foreground, position)
        if scope is None:
            return None
    texts = [attrs[key].strip() for _, attrs, _ in foreground for key in ("label", "title", "value") if attrs.get(key)]
    scoped = {id(attrs) for _, attrs, _ in scoped_nodes}
    controls = []
    for _, attrs, _ in foreground:
        if attrs["role"] == "Button" and not attrs.get("disabled"):
            text = (attrs.get("label") or attrs.get("title") or attrs.get("identifier") or "").strip()
            if text:
                controls.append(Control(_selector(attrs), text, id(attrs) in scoped))
    tokens = sorted({normalize(text) for text in texts if normalize(text)})
    signature = hashlib.sha256(
        json.dumps({"kind": kind, "texts": tokens, "controls": sorted(c.normalized for c in controls)},
                   ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:20]
    return Cover(kind, scope, texts, controls, signature)


def _is_permission(controls):
    for control in controls:
        if _has(control.normalized, _PERMISSION):
            return True
    normalized = {control.normalized for control in controls}
    return ("allow" in normalized and ("don't allow" in normalized or "deny" in normalized))


def _is_dismissal(control):
    normalized = control.normalized
    identifier = (control.selector.get("identifier") or "").casefold()
    if not control.in_scope or _has(normalized, _UNSAFE) or _has(identifier, _UNSAFE):
        return False
    # An identifier can stand in for a missing label, not override a visible acknowledgment.
    return normalized in _CLOSE or (identifier in _DISMISS_IDS and normalized == identifier)


def _choose(cover):
    """Return (control, reason) for a safe dismissal, or (None, refusal reason)."""
    if _is_permission(cover.controls):
        return None, "a permission prompt needs an explicit allow/deny policy"
    dismissals = [control for control in cover.controls if _is_dismissal(control)]
    if dismissals:
        return min(dismissals, key=lambda control: (control.normalized, control.text)), "a dismissal control is visible"
    if _has(normalize(" ".join(cover.texts)), _DESTRUCTIVE_CONTEXT):
        return None, "the cover describes a destructive action and offers no dismissing control"
    return None, "no unambiguous dismissing control"


def decide(snapshot, *, bundle="", platform=""):
    """Return a Decision for an identified presentation, never for an ordinary page."""
    visible = cover(snapshot)
    if visible is None:
        return None
    key = f"{bundle or 'unknown'}|{platform or 'unknown'}|{visible.signature}"
    chosen, reason = _choose(visible)
    lesson = lookup(key)
    if chosen is None:
        if lesson:
            forget(key)
        return Decision("refuse", reason=reason, signature=visible.signature, kind=visible.kind)
    learned = bool(lesson and lesson.get("control") == chosen.selector)
    if learned:
        touch(key)
        reason = f"learned from an earlier {visible.kind}"
    return Decision("tap", dict(chosen.selector), reason, visible.signature, learned=learned, kind=visible.kind,
                    store_key=key, scope=visible.scope)


def remember(decision, *, bundle="", platform=""):
    """Persist a decision after its dismissal control was actually sent to the driver."""
    if decision is None or not decision.is_dismiss or not decision.store_key:
        return
    record(decision.store_key, bundle, platform, decision.kind, decision.control, decision.reason)


def _store_path():
    return paths.DATA / STORE


def _read_store():
    try:
        data = json.loads(_store_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("covers"), dict) else {"version": 1, "covers": {}}
    except (OSError, ValueError):
        return {"version": 1, "covers": {}}


def _write_store(data):
    if os.environ.get(LEARN_ENV) == "0":
        return
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=".covers-", delete=False, encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
        stream.write("\n")
        temporary = Path(stream.name)
    os.replace(temporary, path)


def entries():
    return sorted(_read_store()["covers"].items())


def clear():
    _write_store({"version": 1, "covers": {}})


def lookup(key):
    return _read_store()["covers"].get(key)


def touch(key):
    data = _read_store()
    entry = data["covers"].get(key)
    if entry:
        entry["lastUsed"] = int(time.time())
        entry["uses"] = int(entry.get("uses", 0)) + 1
        _write_store(data)


def forget(key):
    data = _read_store()
    if data["covers"].pop(key, None) is not None:
        _write_store(data)


def record(key, bundle, platform, kind, control, reason):
    data = _read_store()
    entry = data["covers"].get(key) or {"firstSeen": int(time.time()), "uses": 0}
    entry.update({
        "bundle": bundle,
        "platform": platform,
        "kind": kind,
        "control": control,
        "reason": reason,
        "lastUsed": int(time.time()),
    })
    entry["uses"] = int(entry.get("uses", 0)) + 1
    data["covers"][key] = entry
    _write_store(data)
