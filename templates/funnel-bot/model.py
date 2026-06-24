"""
Нормализованная модель воронки SaleBot.

Ест экспорт проекта SaleBot (messages + connections + sheets) и строит
граф-FSM, пригодный для исполнения движком. Никакой проприетарщины —
чистые dataclass'ы + разрешение переходов.

Семантика блоков SaleBot (выяснена по реальному экспорту #528032):
  message_type 0 — сообщение (текст / кнопки / медиа)
  message_type 4 — логика (триггер в `condition` + скрипт в `variables`)
  message_type 5 — видео + скрипт
  message_type 6/8 — служебные

Триггер блока (`condition`):
  "/start"            — команда старта
  "<тег>"             — вход по тегу/слову (15sposob, sv2025, ...)
  "<callback кнопки>" — переход по нажатию кнопки с тем же callback
  "#{none}"           — нет собственного триггера (блок достижим только по связи)

Задержка связи: delay_seconds = timeout * timeout_type
  timeout_type: 1=сек, 60=мин, 3600=час, 86400=сутки
"""
from __future__ import annotations
import json
from dataclasses import dataclass, field
from typing import Optional


# --- проприетарные функции SaleBot, которые движок обязан реализовать ---
KNOWN_FUNCS = {
    "tg_send_video", "tg_send_document", "tg_send_some_video", "tg_send_video_note",
    "tg_get_chat_member", "tg_edit_message_reply_markup", "tg_answer_callback_query",
    "tg_callback_url_open", "tg_pin_chat_message", "tg_send_invoice",
    "platform_message", "last_message_id", "delete_pended_messages", "select_random",
}
# функции, которые мы НЕ переносим (Instagram) — блоки с ними отбрасываются
DROP_FUNCS = {"insta_create_comment", "check_insta_subscription"}

NONE = "#{none}"


@dataclass
class Button:
    text: str
    callback: Optional[str] = None   # совпадает с condition целевого блока
    url: Optional[str] = None
    kind: str = "inline"             # inline | reply


@dataclass
class Edge:
    to_id: int
    delay_seconds: int = 0
    condition: str = ""              # compare_variable, напр. status=="member"
    description: str = ""
    is_button: bool = False
    priority: int = 0


@dataclass
class Block:
    id: int
    sheet_id: Optional[int]
    type: int
    trigger: str = ""                # нормализованный condition (триггер входа)
    text: str = ""
    code: str = ""                   # SaleBot-скрипт (variables) — для переноса
    buttons: list[Button] = field(default_factory=list)
    attachment_type: str = ""
    attachment_url: str = ""
    file_id: str = ""                # первое медиа из кода (обратная совместимость)
    media_ops: list = field(default_factory=list)  # [(kind, ref), ...] в порядке вызова
    edges: list[Edge] = field(default_factory=list)
    funcs: list[str] = field(default_factory=list)
    has_instagram: bool = False

    @property
    def is_logic(self) -> bool:
        return self.type in (4, 5, 6, 8)

    @property
    def is_start(self) -> bool:
        return self.trigger == "/start"


@dataclass
class Funnel:
    sheet_id: Optional[int]
    name: str
    blocks: dict[int, Block]

    def starts(self) -> list[Block]:
        return [b for b in self.blocks.values() if b.is_start]

    def triggers(self) -> dict[str, Block]:
        """тег/callback/команда -> блок-обработчик"""
        out = {}
        for b in self.blocks.values():
            t = b.trigger
            if t and t != NONE:
                out[t] = b
        return out


def _funcs_in(code: str) -> list[str]:
    import re
    return re.findall(r'([a-zA-Z_][a-zA-Z0-9_]*)\s*\(', code or "")


def _norm(s: Optional[str]) -> str:
    s = (s or "").strip()
    return "" if s == NONE else s


def load(path: str) -> dict:
    """возвращает {'sheets': {..}, 'blocks': {id:Block}, 'funnels': {sid:Funnel}}"""
    raw = json.load(open(path, encoding="utf-8"))
    sheets = {s["id"]: s["name"] for s in raw["sheets"]}

    blocks: dict[int, Block] = {}
    for m in raw["messages"]:
        code = m.get("variables") or ""
        funcs = _funcs_in(code)
        b = Block(
            id=m["id"],
            sheet_id=m.get("sheet_id"),
            type=m.get("message_type", 0),
            trigger=_norm(m.get("condition")),
            text=_norm(m.get("answer")),
            code=code,
            attachment_type=m.get("attachment_type") or "",
            attachment_url=m.get("attachment_url") or "",
            funcs=funcs,
            has_instagram=any(f in DROP_FUNCS for f in funcs),
        )
        # кнопки
        btns = m.get("buttons")
        if btns:
            try:
                arr = json.loads(btns) if isinstance(btns, str) else btns
            except Exception:
                arr = []
            for x in arr:
                b.buttons.append(Button(
                    text=x.get("text", ""),
                    callback=x.get("callback"),
                    url=x.get("url"),
                    kind=x.get("type", "inline"),
                ))
        # медиа-операции из кода: ВСЕ tg_send_video/document/video_note/photo
        # по порядку вызова. Поддерживаем двойные и одинарные кавычки и URL.
        import re
        _FUNC_KIND = {
            "tg_send_video": "video",
            "tg_send_some_video": "video",
            "tg_send_video_note": "video_note",
            "tg_send_document": "document",
            "tg_send_photo": "photo",
        }
        for fn, ref in re.findall(r'(tg_send_\w+)\([^,]+,\s*["\']([^"\']+)["\']', code):
            kind = _FUNC_KIND.get(fn)
            if kind:
                b.media_ops.append((kind, ref))
        if b.media_ops:
            b.file_id = b.media_ops[0][1]  # обратная совместимость
        blocks[b.id] = b

    # связи
    for c in raw["connections"]:
        a = c["message_a_id"]
        if a not in blocks:
            continue
        delay = 0
        try:
            delay = int(float(c.get("timeout") or 0)) * int(c.get("timeout_type") or 1)
        except Exception:
            delay = 0
        blocks[a].edges.append(Edge(
            to_id=c["message_b_id"],
            delay_seconds=delay,
            condition=(c.get("compare_variable") or "").strip(),
            description=(c.get("description") or "").strip(),
            is_button=bool(c.get("show_as_button")),
            priority=int(c.get("priority") or 0),
        ))

    # воронки по листам
    funnels: dict = {}
    for b in blocks.values():
        funnels.setdefault(b.sheet_id, []).append(b)
    funnels = {
        sid: Funnel(sid, sheets.get(sid, "— без листа"), {b.id: b for b in lst})
        for sid, lst in funnels.items()
    }
    return {"sheets": sheets, "blocks": blocks, "funnels": funnels}


if __name__ == "__main__":
    import sys
    from collections import Counter
    data = load(sys.argv[1] if len(sys.argv) > 1 else "../funnel-528032.json")
    blocks = data["blocks"]
    print(f"блоков: {len(blocks)}  воронок: {len(data['funnels'])}")
    insta = [b for b in blocks.values() if b.has_instagram]
    print(f"Instagram-блоков (выкинуть): {len(insta)} -> {[b.id for b in insta]}")
    print("\nфункции SaleBot, нужные движку:")
    fc = Counter(f for b in blocks.values() if not b.has_instagram for f in b.funcs)
    for f, c in fc.most_common():
        mark = "✓" if f in KNOWN_FUNCS else "?"
        print(f"  {mark} {c:>3}  {f}()")
    print("\nворонки:")
    for sid, fn in data["funnels"].items():
        keep = [b for b in fn.blocks.values() if not b.has_instagram]
        print(f"  {len(keep):>3}/{len(fn.blocks):<3}  {fn.name}  (триггеров: {len(fn.triggers())}, стартов: {len(fn.starts())})")
