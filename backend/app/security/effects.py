"""Recognize URLs whose shape announces a state change.

This never grants anything. It only narrows an owner's read grant, because plenty of real sites still
approve, unsubscribe or sign out over GET.
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from urllib.parse import parse_qsl, unquote, urlsplit

from backend.app.security.graphql import ENDPOINTS, address_hides_change

# Folded to lower case without accents. A first word or a one or two word segment decides, so
# /articles/how-to-delete-old-files stays readable while /files/7/delete does not.
VERBS = frozenset("""
accept activate approve archive assign ban block cancel charge clear confirm deactivate decline delete demote
deny destroy disable disconnect dismiss duplicate empty enable erase execute flush grant impersonate kick
leave logoff logout merge mute optin optout pause purge reactivate reboot reject remove reorder reset resend
restart restore revoke rotate shutdown signoff signout suspend terminate toggle trash trigger unarchive
unassign unban unblock undo unfollow uninstall unlink unlock unpublish unsubscribe upvote void wipe abmelden
loeschen loschen entfernen kundigen bestatigen kaufen deconnexion supprimer annuler confirmer acheter valider cerrar
eliminar borrar cancelar confirmar comprar desconectar excluir remover apagar sair elimina rimuovi annulla
conferma acquista esci verwijderen uitloggen annuleren bevestigen kopen usun wyloguj anuluj potwierdz kup
ta-bort logga-ut slet fjern poista cikis sil onayla iptal удалить выйти отменить подтвердить купить видалити
вийти 删除 刪除 注销 登出 退出 取消 确认 購買 购买 削除 ログアウト 解約 삭제 로그아웃 취소 확인 حذف خروج إلغاء تأكيد מחק התנתק
""".split())
# These also name ordinary pages (/register, /book). They announce an action only beside a record identifier.
PAGE_VERBS = frozenset("""
add book buy checkin checkout downgrade drop enroll follow generate import invite join like lock order pay
promote publish purchase redeem refund register renew reopen report resume schedule send share start stop
submit subscribe switch sync test transfer upgrade verify vote
""".split())
# Links carrying these work once: opening one can consume an invitation, a reset or an approval.
SINGLE_USE = frozenset("""token otp code nonce ticket signature sig csrf csrftoken authenticitytoken invite invitation
invitationtoken resettoken confirmationtoken verificationtoken magic magiclink accesstoken authtoken hmac""".split())
SELECTORS = frozenset({"action", "do", "op", "operation", "cmd", "command", "method", "task", "event", "act", "func"})
STATIC_FILE = re.compile(r"\.(?:css|js|mjs|png|jpe?g|gif|svg|webp|avif|ico|woff2?|ttf|otf|eot|map)$", re.IGNORECASE)
STATIC_TYPES = frozenset({"image", "font", "script", "stylesheet"})


def _words(value: str) -> list[str]:
    value = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", value)
    folded = "".join(c for c in unicodedata.normalize("NFKD", value) if not unicodedata.combining(c)).casefold()
    return re.findall(r"[^\W_]+", folded)


FOLDED_VERBS = frozenset("".join(_words(verb)) for verb in VERBS)
ACTIONS = FOLDED_VERBS | PAGE_VERBS


def _is_verb(value: str, verbs: frozenset[str] = FOLDED_VERBS) -> bool:
    words = _words(value)
    if not words:
        return False
    if len(words) <= 2 and any(word in verbs for word in words):
        return True
    return words[0] in verbs or "".join(words[:2]) in verbs


def _is_identifier(segment: str) -> bool:
    return bool(re.fullmatch(r"\d+|[0-9a-fA-F-]{16,}|(?=.*\d)[\w-]{12,}", segment))


@lru_cache(maxsize=8192)
def state_change_signal(url: str, resource_type: str = "document") -> str | None:
    """Name the part of a URL that announces a state change, or return None."""
    parts = urlsplit(url)
    path = parts.path
    for _ in range(3):
        # Servers and proxies may decode more than once.
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    static = resource_type in STATIC_TYPES and STATIC_FILE.search(path)
    levels = [segment for segment in path.casefold().split("/") if segment]
    endpoint = next((index for index, segment in enumerate(levels) if segment in ENDPOINTS), None)
    if endpoint is not None and any(map(_is_identifier, levels[endpoint + 1:])):
        return "path"  # A stored operation, named by its number.
    if not static:
        segments = [re.sub(r"\.\w{1,5}$", "", segment) for segment in re.split(r"[/;]", path) if segment]
        # /blog/2024/01/start-here carries a date, not a record.
        records = re.sub(r"/(?:19|20)\d\d(?:/\d{1,2}){0,2}(?=/|$)", "", path).split("/")
        verbs = ACTIONS if any(map(_is_identifier, records)) else FOLDED_VERBS
        if any(_is_verb(segment, verbs) for segment in segments):
            return "path"
    single_use, parameters = False, parse_qsl(parts.query, keep_blank_values=True)
    if address_hides_change(parameters, endpoint=endpoint is not None and endpoint == len(levels) - 1):
        return "query"
    for key, value in parameters:
        name = "".join(_words(key))
        if name in ACTIONS or (name in SELECTORS and _is_verb(value, ACTIONS)):
            return "query"
        single_use = single_use or (resource_type == "document" and name in SINGLE_USE)
    return "single_use" if single_use else None
