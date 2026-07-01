"""
engine.py — FSM-интерпретатор воронки.

Загружает funnel-528032.json через model.py, исполняет блоки:
  - type 0: отправляет текст / медиа / кнопки
  - type 4: логика (subscription check, переменные) → ветвление по условию
  - type 5/6/8: частично поддержаны (skip или file_id)
  - DROP_FUNCS блоки (Instagram) — пропускаются

Переходы:
  1. Немедленные (delay_seconds == 0) → исполняются сразу в цепочке
  2. Отложенные (delay_seconds > 0) → через scheduler (add_pending_step)
  3. По кнопке: handle_callback(user_id, callback_data)
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Optional

# model.py лежит рядом — импортируем локально
import model as _model_mod

Block = _model_mod.Block
Button = _model_mod.Button
DROP_FUNCS = _model_mod.DROP_FUNCS
Funnel = _model_mod.Funnel
load_funnel = _model_mod.load

import db

# Raw button line/index data keyed by block_id
# Populated during load() to preserve row layout from JSON
_raw_button_lines: dict[int, list[dict]] = {}

if TYPE_CHECKING:
    from aiogram import Bot

logger = logging.getLogger(__name__)

# Максимальная глубина немедленной цепочки (защита от бесконечных петель)
MAX_CHAIN_DEPTH = 30
# Идентификатор канала для проверки подписки (из кода воронки)
_CHANNEL_RE = re.compile(r'tg_get_chat_member\(\s*(-?\d+)\s*,')

# --- Привязка листов (воронок) к ботам — аналог "груп ID" в SaleBot. ---
# Триггер (/start, кодовое слово, callback) срабатывает ТОЛЬКО в своём боте,
# чтобы у пользователя одного бота не запустилась цепочка чужого.
# Выведено из выгрузки подписчиков (на чьих блоках кто стоит) + названий листов.
BOT_SHEETS: dict[str, set] = {
    "ai_prs_bot": {291445},  # «Нейродвиж бот, все цепочки ai_prs_bot»
    "tg_prs_1bot": {
        258923,  # Связки 2025
        268832,  # Воронка 15 способов
        299316,  # Старс-Воронка
        284861,  # Посты Яндекс
        258919,  # Лид-магнит ТОП-Связки
    },
}
# Листы-общие (обработчики без привязки) — доступны всем ботам как fallback,
# но собственный лист бота всегда перекрывает общий при совпадении триггера.
COMMON_SHEETS: set = {None, 351462}  # без листа + «Тестовый»
# Листы, которые не переносим (Instagram).
IGNORE_SHEETS: set = {411308}        # «Все слова» (instagram)


class FunnelEngine:
    def __init__(self, funnel_path: str) -> None:
        self._path = funnel_path
        self._data: Optional[dict] = None
        self._blocks: dict[int, Block] = {}
        self._triggers: dict[str, Block] = {}            # общий (диагностика/fallback)
        self._triggers_by_bot: dict[str, dict] = {}      # bot_name -> {trigger: Block}
        self._bots: dict[str, "Bot"] = {}                # bot_name -> aiogram Bot instance
        self._channel_gates: dict[str, dict] = {}        # callback (на кнопке) -> gate
        self._gate_delivery: dict[str, tuple] = {}       # start_tag (в боте) -> (callback, gate)

    def load(self) -> None:
        """Загрузить воронку (вызвать при старте)."""
        self._data = load_funnel(self._path)
        self._blocks = self._data["blocks"]

        # Общая карта (для диагностики и блоков без явной привязки)
        for b in self._blocks.values():
            if b.trigger:
                self._triggers[b.trigger] = b

        # Пер-ботовые триггеры: триггер срабатывает ТОЛЬКО в своём боте.
        # Сначала общие листы (низкий приоритет), затем собственные листы бота
        # (перекрывают общие при совпадении триггера) — аналог "груп ID" SaleBot.
        for bot_name, own_sheets in BOT_SHEETS.items():
            tmap: dict[str, Block] = {}
            for b in self._blocks.values():
                if not b.trigger or b.has_instagram or b.sheet_id in IGNORE_SHEETS:
                    continue
                if b.sheet_id in COMMON_SHEETS:
                    tmap.setdefault(b.trigger, b)        # общий — только если ещё нет
            for b in self._blocks.values():
                if not b.trigger or b.has_instagram:
                    continue
                if b.sheet_id in own_sheets:
                    tmap[b.trigger] = b                  # собственный — перекрывает
            self._triggers_by_bot[bot_name] = tmap

        # Сохраняем raw layout кнопок (line/index_in_line) для правильной группировки строк
        self._load_raw_button_layout()

        # Канал-гейты (кнопка под постом → проверка подписки → редирект/алерт),
        # заданные вне графа воронок SaleBot — из channel_gates.json рядом с движком.
        gates_path = Path(__file__).parent / "channel_gates.json"
        if gates_path.exists():
            try:
                self._channel_gates = json.loads(gates_path.read_text(encoding="utf-8"))
                # start_tag (payload deep-link в боте) → gate. ВАЖНО: start_tag
                # ОБЯЗАН отличаться от callback кнопки, иначе конфликт обработки.
                for cb, g in self._channel_gates.items():
                    st = g.get("start_tag")
                    if st:
                        if st == cb:
                            logger.error("gate %r: start_tag совпадает с callback — недопустимо!", cb)
                        self._gate_delivery[st] = (cb, g)
            except Exception as e:
                logger.error("Не удалось прочитать channel_gates.json: %s", e)

        logger.info(
            "Funnel loaded: %d blocks; triggers per bot: %s; channel-gates: %s",
            len(self._blocks),
            {b: len(t) for b, t in self._triggers_by_bot.items()},
            list(self._channel_gates.keys()),
        )

    def _trigger_for(self, bot_name: str, trigger: str) -> Optional[Block]:
        """Найти блок-обработчик триггера в рамках конкретного бота."""
        return self._triggers_by_bot.get(bot_name, {}).get(trigger)

    def _load_raw_button_layout(self) -> None:
        """Загружает line/index_in_line для кнопок из raw JSON (model.py это не хранит)."""
        global _raw_button_lines
        raw = json.loads(Path(self._path).read_text(encoding="utf-8"))
        for m in raw.get("messages", []):
            btns_raw = m.get("buttons")
            if not btns_raw:
                continue
            if isinstance(btns_raw, str):
                try:
                    btns_raw = json.loads(btns_raw)
                except Exception:
                    continue
            if isinstance(btns_raw, list) and btns_raw:
                _raw_button_lines[m["id"]] = btns_raw

    def register_bot(self, bot_name: str, bot: "Bot") -> None:
        self._bots[bot_name] = bot

    def _get_bot(self, bot_name: str) -> "Bot":
        return self._bots[bot_name]

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def execute_start(
        self, bot_name: str, tg_user_id: int, user_name: Optional[str] = None,
        user_meta: Optional[dict] = None,
    ) -> None:
        """Обработать /start: сбросить pending шаги, начать с trigger=/start."""
        await db.cancel_pending_steps(bot_name, tg_user_id)
        await db.set_user_state(bot_name, tg_user_id, name=user_name)
        start_block = self._trigger_for(bot_name, "/start")
        if start_block is None:
            logger.warning("No /start block for bot=%s", bot_name)
            return
        await self._execute_chain(bot_name, tg_user_id, start_block.id, depth=0, user_meta=user_meta)

    async def execute_trigger(
        self, bot_name: str, tg_user_id: int, trigger: str, user_name: Optional[str] = None,
        user_meta: Optional[dict] = None,
    ) -> bool:
        """Обработать текстовый триггер (кодовое слово). Возвращает True если обработан."""
        # Канал-гейт: /start <start_tag> после редиректа из канала → выдача ссылки
        gd = self._gate_delivery.get(trigger)
        if gd is not None:
            cb, gate = gd
            await db.set_user_state(bot_name, tg_user_id, name=user_name)
            await self._deliver_gate(bot_name, tg_user_id, cb, gate)
            return True
        block = self._trigger_for(bot_name, trigger)
        if block is None:
            return False
        await db.cancel_pending_steps(bot_name, tg_user_id)
        await db.set_user_state(bot_name, tg_user_id, name=user_name)
        await self._execute_chain(bot_name, tg_user_id, block.id, depth=0, user_meta=user_meta)
        return True

    async def handle_callback(
        self, bot_name: str, tg_user_id: int, callback_data: str,
        cq=None, user_meta: Optional[dict] = None,
    ) -> None:
        """Обработать нажатие inline-кнопки (в т.ч. под постом канала).
        cq — объект CallbackQuery (нужен для алерта подписки и redirect-в-бота)."""
        # 1) Канал-гейт (вне графа воронок): проверка подписки → редирект/алерт
        gate = self._channel_gates.get(callback_data)
        if gate is not None:
            await self._handle_channel_gate(bot_name, tg_user_id, callback_data, gate, cq)
            return
        # 2) Обычный триггер из графа воронки
        block = self._trigger_for(bot_name, callback_data)
        if block is None:
            logger.debug("No block for callback %r (bot=%s)", callback_data, bot_name)
            return
        await self._execute_chain(bot_name, tg_user_id, block.id, depth=0, cq=cq, user_meta=user_meta)

    async def _handle_channel_gate(
        self, bot_name: str, tg_user_id: int, callback_data: str, gate: dict, cq
    ) -> None:
        """Канал-гейт: проверяем подписку на канал → подписан: редирект по ссылке;
        не подписан: всплывающий алерт. Задаётся в channel_gates.json."""
        if cq is None:
            logger.warning("channel-gate %r без CallbackQuery", callback_data)
            return
        bot = self._get_bot(bot_name)
        channel_id = gate["channel_id"]
        try:
            member = await bot.get_chat_member(chat_id=channel_id, user_id=tg_user_id)
            status = str(getattr(member.status, "value", member.status))
        except Exception as e:
            logger.warning("gate %r: get_chat_member failed user=%s: %s — считаем left",
                           callback_data, tg_user_id, e)
            status = "left"
        subscribed = status in ("member", "creator", "administrator", "restricted")
        logger.info("channel-gate %r user=%s status=%s subscribed=%s",
                    callback_data, tg_user_id, status, subscribed)
        try:
            if subscribed:
                # Telegram разрешает answerCallbackQuery(url=...) ТОЛЬКО на t.me/<свой_бот>?start=...
                # (внешний URL → URL_INVALID). Кидаем в бота, он отдаст ссылку в _deliver_gate.
                await cq.answer(url=gate["bot_deeplink"])
            else:
                await cq.answer(text=gate.get("alert_text") or " ", show_alert=True)
        except Exception as e:
            logger.warning("gate %r cq.answer failed user=%s: %s", callback_data, tg_user_id, e)

    async def _deliver_gate(self, bot_name: str, tg_user_id: int, callback_data: str, gate: dict) -> None:
        """Выдача после редиректа из канала в бота (/start <callback>): сообщение
        с кнопкой-ссылкой на лид-магнит. Юзер уже подтверждён подписчиком на кнопке."""
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        bot = self._get_bot(bot_name)
        text = gate.get("delivery_text") or "Готово! Забирай:"
        url = gate["redirect_url"]
        btn = gate.get("delivery_button") or "Забрать 🔥"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=btn, url=url)]])
        try:
            await bot.send_message(tg_user_id, text, reply_markup=kb)
            logger.info("gate %r delivered to user=%s (%s)", callback_data, tg_user_id, url)
        except Exception as e:
            logger.warning("gate %r deliver failed user=%s: %s", callback_data, tg_user_id, e)

    async def execute_block_direct(self, bot_name: str, tg_user_id: int, block_id: int) -> None:
        """Прямой вызов блока (из scheduler)."""
        await self._execute_chain(bot_name, tg_user_id, block_id, depth=0)

    # ------------------------------------------------------------------
    # Core chain executor
    # ------------------------------------------------------------------

    async def _execute_chain(
        self, bot_name: str, tg_user_id: int, block_id: int, depth: int,
        cq=None, user_meta: Optional[dict] = None,
    ) -> None:
        if depth > MAX_CHAIN_DEPTH:
            logger.error("Chain depth exceeded for user=%s block=%s", tg_user_id, block_id)
            return

        block = self._blocks.get(block_id)
        if block is None:
            logger.warning("Block %s not found", block_id)
            return

        # Пропускаем Instagram-блоки
        if block.has_instagram:
            logger.debug("Skip Instagram block %s", block_id)
            return

        # Обновляем current_block
        await db.set_user_state(bot_name, tg_user_id, current_block=block_id)

        # Исполняем блок
        await self._execute_block(bot_name, tg_user_id, block, cq=cq, user_meta=user_meta)

        # Лог доставки
        await db.log_delivery(bot_name, tg_user_id, block_id)

        # Переходы: сортируем по priority (desc)
        edges = sorted(block.edges, key=lambda e: e.priority, reverse=True)

        for edge in edges:
            next_block = self._blocks.get(edge.to_id)
            if next_block is None:
                continue
            if next_block.has_instagram:
                continue

            # Проверяем условие перехода
            if edge.condition:
                match = await self._eval_condition(
                    bot_name, tg_user_id, edge.condition, block
                )
                if not match:
                    continue

            # Кнопочный переход — ждём нажатия (не автопереход)
            if edge.is_button:
                continue

            # Задержка → через scheduler
            if edge.delay_seconds > 0:
                await db.add_pending_step(bot_name, tg_user_id, edge.to_id, edge.delay_seconds)
                logger.debug(
                    "Scheduled block %s for user %s in %ss",
                    edge.to_id, tg_user_id, edge.delay_seconds,
                )
                # При наличии задержки — не продолжаем цепочку здесь
                # (остальные безусловные немедленные ветки всё равно исполняем)
                continue

            # Немедленный переход (cq/user_meta прокидываем дальше по цепочке)
            await self._execute_chain(
                bot_name, tg_user_id, edge.to_id, depth + 1, cq=cq, user_meta=user_meta
            )
            # Только первый успешный переход (если нет условий — первый edge)
            if not edge.condition:
                break

    # ------------------------------------------------------------------
    # Block executor
    # ------------------------------------------------------------------

    async def _execute_block(
        self, bot_name: str, tg_user_id: int, block: Block,
        cq=None, user_meta: Optional[dict] = None,
    ) -> None:
        bot = self._get_bot(bot_name)

        funcs = set(block.funcs)
        is_cb_action = bool(funcs & {"tg_callback_url_open", "tg_answer_callback_query"})

        # Тип 0 — сообщение с текстом/медиа/кнопками,
        # ЛИБО callback-экшен (алерт подписки / redirect-в-бота под постом канала)
        if block.type == 0:
            if is_cb_action:
                await self._do_callback_action(cq, tg_user_id, block, user_meta)
            else:
                await self._send_message_block(bot, tg_user_id, block)
            # platform_message — побочное уведомление о лиде в служебный чат
            if "platform_message" in funcs:
                await self._send_platform_message(bot, block, tg_user_id, user_meta)
            return

        # Тип 4 — логика (subscription check и пр.)
        if block.type == 4:
            await self._execute_logic_block(bot_name, bot, tg_user_id, block)
            if "platform_message" in funcs:
                await self._send_platform_message(bot, block, tg_user_id, user_meta)
            return

        # Тип 5 — видео + скрипт: те же media_ops + текст/кнопки, что и type 0
        if block.type == 5:
            await self._send_message_block(bot, tg_user_id, block)
            return

        # Тип 6/8 — служебные, просто проходим
        logger.debug("Service block type=%s id=%s — skip", block.type, block.id)

    # ------------------------------------------------------------------
    # Callback-экшены (кнопка под постом канала) + служебные сообщения
    # ------------------------------------------------------------------

    async def _do_callback_action(
        self, cq, tg_user_id: int, block: Block, user_meta: Optional[dict]
    ) -> None:
        """tg_callback_url_open → redirect в бота с тегом старта (deep-link);
        tg_answer_callback_query → всплывающий алерт (напр. 'подпишись на канал')."""
        if cq is None:
            logger.warning("callback-action block %s, но нет CallbackQuery (вызов вне callback?)", block.id)
            return
        code = block.code or ""

        # redirect-в-бота: tg_callback_url_open('#{callback_query_id}', 'https://t.me/bot?start=tag')
        if "tg_callback_url_open" in block.funcs:
            m = re.search(r"tg_callback_url_open\([^,]+,\s*['\"]([^'\"]+)['\"]", code)
            if m:
                url = m.group(1)
                try:
                    await cq.answer(url=url)
                    logger.info("callback redirect → %s (user=%s)", url, tg_user_id)
                except Exception as e:
                    logger.warning("cq.answer(url) failed block=%s: %s", block.id, e)
                return

        # всплывающий алерт: tg_answer_callback_query('#{cb_id}', '#{text}', True)
        if "tg_answer_callback_query" in block.funcs:
            text = self._extract_str_var(code, "text") or self._extract_quoted_after(code, "tg_answer_callback_query", argpos=1)
            text = self._subst_vars(text, tg_user_id, user_meta)
            show_alert = bool(re.search(r"tg_answer_callback_query\([^)]*,\s*True\s*\)", code))
            try:
                await cq.answer(text=text or " ", show_alert=show_alert)
                logger.info("callback alert (user=%s, alert=%s)", tg_user_id, show_alert)
            except Exception as e:
                logger.warning("cq.answer(text) failed block=%s: %s", block.id, e)

    async def _send_platform_message(
        self, bot: "Bot", block: Block, tg_user_id: int, user_meta: Optional[dict]
    ) -> None:
        """platform_message(chat_id, текст) — уведомление о лиде в служебный чат."""
        code = block.code or ""
        m = re.search(r"platform_message\(\s*['\"]?(-?\d+)['\"]?\s*,\s*([^)]+)\)", code)
        if not m:
            return
        chat_id = int(m.group(1))
        arg = m.group(2).strip()
        if arg[:1] in ("'", '"'):
            text = arg.strip("'\"")
        else:
            text = self._extract_str_var(code, arg)  # второй аргумент — переменная
        text = self._subst_vars(text, tg_user_id, user_meta)
        if not text:
            return
        try:
            await bot.send_message(chat_id, text)
        except Exception as e:
            logger.warning("platform_message → %s failed block=%s: %s", chat_id, block.id, e)

    @staticmethod
    def _extract_str_var(code: str, varname: str) -> str:
        """Склеивает строковые литералы из присваивания `varname = "a" + "b" + ...`."""
        m = re.search(r'(?m)^\s*' + re.escape(varname) + r'\s*=\s*(.+)$', code)
        if not m:
            return ""
        lits = re.findall(r'"([^"]*)"|\'([^\']*)\'', m.group(1))
        s = "".join(a or b for a, b in lits)
        return s.replace("\\n", "\n").replace("\\t", "\t")

    @staticmethod
    def _extract_quoted_after(code: str, func: str, argpos: int = 1) -> str:
        """Извлекает argpos-й строковый аргумент вызова func(...)."""
        m = re.search(re.escape(func) + r"\(([^)]*)\)", code)
        if not m:
            return ""
        args = re.findall(r'"([^"]*)"|\'([^\']*)\'', m.group(1))
        vals = [a or b for a, b in args]
        return vals[argpos] if argpos < len(vals) else (vals[0] if vals else "")

    @staticmethod
    def _subst_vars(text: str, tg_user_id: int, user_meta: Optional[dict]) -> str:
        """Подстановка SaleBot-переменных #{message_from*} и #{text} (грубо)."""
        um = user_meta or {}
        repl = {
            "message_from": str(tg_user_id),
            "message_from_username": um.get("username") or "",
            "message_from_name": um.get("name") or "",
        }
        return re.sub(r"#\{([^}]+)\}", lambda mm: repl.get(mm.group(1), ""), text or "")

    async def _send_media_ops(self, bot: "Bot", tg_user_id: int, block: Block, tail_markup) -> None:
        """Отправляет все медиа из кода блока по порядку, каждое своим методом.
        Кнопки (tail_markup) вешаются на последнее медиа, если у блока нет текста."""
        ops = block.media_ops
        for i, (kind, ref) in enumerate(ops):
            mk = tail_markup if i == len(ops) - 1 else None
            try:
                if kind == "video":
                    await bot.send_video(tg_user_id, ref, reply_markup=mk)
                elif kind == "video_note":
                    await bot.send_video_note(tg_user_id, ref, reply_markup=mk)
                elif kind == "document":
                    await bot.send_document(tg_user_id, ref, reply_markup=mk)
                elif kind == "photo":
                    await bot.send_photo(tg_user_id, ref, reply_markup=mk)
            except Exception as e:
                logger.warning("media op %s failed block=%s ref=%.20s: %s", kind, block.id, ref, e)

    async def _send_message_block(self, bot: "Bot", tg_user_id: int, block: Block) -> None:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        text = block.text.strip() if block.text else ""
        # Текст у части блоков задан в коде (`text = "..."`), а не в answer
        if not text and block.code and "text" in block.code:
            text = self._extract_str_var(block.code, "text")
        # Нормализуем текст SaleBot (убираем #{none} и шаблоны)
        text = _clean_salebot_text(text)

        # Inline-кнопки
        markup = None
        inline_buttons = [b for b in block.buttons if b.kind == "inline"]
        if inline_buttons:
            # Используем raw layout (line/index_in_line) из JSON если есть
            raw_btns = _raw_button_lines.get(block.id, [])
            raw_inline = [rb for rb in raw_btns if rb.get("type", "inline") == "inline"]

            rows: dict[int, list[InlineKeyboardButton]] = {}
            if raw_inline:
                # Группируем по line из сырых данных (точное воспроизведение оригинала)
                for rb in raw_inline:
                    line = rb.get("line", 0)
                    rows.setdefault(line, [])
                    if rb.get("url"):
                        rows[line].append(InlineKeyboardButton(text=rb["text"], url=rb["url"]))
                    elif rb.get("callback"):
                        # ВАЖНО: callback_data ТОЧНО совпадает с condition целевого блока.
                        # TG ограничивает 64 байта — усекаем с конца (не с начала).
                        cb = rb["callback"]
                        cb = _safe_truncate_callback(cb, block.id, rb["text"])
                        rows[line].append(InlineKeyboardButton(text=rb["text"], callback_data=cb))
                    else:
                        rows[line].append(InlineKeyboardButton(text=rb["text"], callback_data=f"noop_{block.id}"))
            else:
                # Fallback: строим из model.py Button объектов, одна кнопка = одна строка
                for i, btn in enumerate(inline_buttons):
                    rows[i] = []
                    if btn.url:
                        rows[i].append(InlineKeyboardButton(text=btn.text, url=btn.url))
                    elif btn.callback:
                        cb = _safe_truncate_callback(btn.callback, block.id, btn.text)
                        rows[i].append(InlineKeyboardButton(text=btn.text, callback_data=cb))
                    else:
                        rows[i].append(InlineKeyboardButton(text=btn.text, callback_data=f"noop_{block.id}"))

            sorted_rows = [rows[k] for k in sorted(rows.keys()) if rows[k]]
            markup = InlineKeyboardMarkup(inline_keyboard=sorted_rows)

        # Проверяем tg_edit_message_reply_markup в code — если есть, меняем разметку, не шлём
        if block.code and "tg_edit_message_reply_markup" in block.code:
            logger.debug("Block %s uses tg_edit_message_reply_markup — skip send", block.id)
            return

        # Медиа по attachment_url
        if block.attachment_type == "video" and block.attachment_url:
            try:
                caption = text or None
                await bot.send_video(tg_user_id, block.attachment_url, caption=caption, reply_markup=markup)
                return
            except Exception as e:
                logger.warning("send_video by url failed block=%s: %s", block.id, e)

        if block.attachment_type == "photo" and block.attachment_url:
            try:
                await bot.send_photo(tg_user_id, block.attachment_url, caption=text or None, reply_markup=markup)
                return
            except Exception as e:
                logger.warning("send_photo failed block=%s: %s", block.id, e)

        if block.attachment_type == "document" and block.attachment_url:
            try:
                await bot.send_document(tg_user_id, block.attachment_url, caption=text or None, reply_markup=markup)
                return
            except Exception as e:
                logger.warning("send_document failed block=%s: %s", block.id, e)

        # Медиа из кода блока: ВСЕ tg_send_video/document/video_note по порядку,
        # каждое — своим методом (video_note нельзя слать как video!).
        if block.media_ops:
            tail_markup = markup if not text else None  # кнопки на хвост медиа, если нет текста
            await self._send_media_ops(bot, tg_user_id, block, tail_markup)
            if not text:
                return  # текста нет — медиа (с кнопками на последнем) уже отправлено

        # Обычный текст
        if text:
            try:
                parse_mode = "Markdown" if block.type == 0 else None
                await bot.send_message(
                    tg_user_id,
                    text,
                    reply_markup=markup,
                    parse_mode=parse_mode,
                    disable_web_page_preview=True,
                )
            except Exception as e:
                # Retry without parse_mode if markdown fails
                try:
                    await bot.send_message(tg_user_id, text, reply_markup=markup)
                except Exception as e2:
                    logger.error("send_message failed block=%s user=%s: %s", block.id, tg_user_id, e2)
        elif markup:
            # Пустой текст с кнопками — отправляем placeholder
            try:
                await bot.send_message(tg_user_id, ".", reply_markup=markup)
            except Exception as e:
                logger.error("send_message (markup only) failed block=%s: %s", block.id, e)

    async def _execute_logic_block(
        self, bot_name: str, bot: "Bot", tg_user_id: int, block: Block
    ) -> None:
        """
        Исполнение блока type=4 (логика).
        Основной кейс: tg_get_chat_member → проверка подписки на канал.
        Остальное: platform_message (пересылка уведомления) — логируем, не блокируем.
        """
        if "tg_get_chat_member" in block.funcs:
            await self._check_channel_subscription(bot_name, bot, tg_user_id, block)
        # platform_message и другие функции — просто логируем
        elif "platform_message" in block.funcs:
            logger.debug("platform_message in block %s (admin notification) — skip", block.id)
        else:
            logger.debug("Logic block %s funcs=%s — no handler", block.id, block.funcs)

    async def _check_channel_subscription(
        self, bot_name: str, bot: "Bot", tg_user_id: int, block: Block
    ) -> None:
        """
        Переиспользуемая функция проверки подписки на канал.
        Извлекает channel_id из кода блока (tg_get_chat_member(<channel_id>, ...)),
        делает реальный запрос Bot API, сохраняет status в vars пользователя.

        Возможные статусы TG: member, creator, administrator, restricted, left, kicked.
        Подписан = member | creator | administrator | restricted.
        """
        m = _CHANNEL_RE.search(block.code or "")
        if not m:
            logger.warning("tg_get_chat_member block %s: can't extract channel_id from code", block.id)
            await db.set_user_state(bot_name, tg_user_id, vars_update={"status": "left"})
            return

        channel_id = int(m.group(1))
        try:
            member = await bot.get_chat_member(chat_id=channel_id, user_id=tg_user_id)
            # aiogram 3.x: member.status — строковый enum (подкласс str), .value может
            # отсутствовать если это уже чистый str. Берём значение безопасно.
            status = str(getattr(member.status, "value", member.status))
            logger.info(
                "Channel subscription check: user=%s channel=%s status=%s",
                tg_user_id, channel_id, status,
            )
        except Exception as e:
            logger.warning(
                "get_chat_member failed user=%s channel=%s: %s — treating as left",
                tg_user_id, channel_id, e,
            )
            status = "left"

        # Сохраняем статус в vars пользователя для последующего eval условий рёбер
        await db.set_user_state(bot_name, tg_user_id, vars_update={"status": status})
        await db.set_user_state(bot_name, tg_user_id, subscribed=(status not in ("left", "kicked")))

    # ------------------------------------------------------------------
    # Condition evaluator
    # ------------------------------------------------------------------

    async def _eval_condition(
        self, bot_name: str, tg_user_id: int, condition: str, block: Block
    ) -> bool:
        """
        Вычислить условие перехода.
        Форматы из SaleBot:
          status=="member" or status=="creator" or status=="administrator"
          status=="kicked" or status=="left"
        """
        if not condition:
            return True

        # Получаем vars пользователя. В SQLite vars хранится как JSON-строка —
        # её надо распарсить, иначе контекст пустой и status всегда дефолтный.
        state = await db.get_user_state(bot_name, tg_user_id)
        user_vars: dict = {}
        if state and state.get("vars"):
            v = state["vars"]
            if isinstance(v, dict):
                user_vars = v
            elif isinstance(v, str):
                try:
                    user_vars = json.loads(v)
                except Exception:
                    user_vars = {}

        # Безопасный eval с ограниченным контекстом
        safe_ctx = {k: v for k, v in user_vars.items()}
        # Добавляем стандартные значения SaleBot если отсутствуют
        safe_ctx.setdefault("status", "left")

        # SaleBot мешает JS- и Python-синтаксис: нормализуем под Python eval.
        # Без этого условия вида `status=='member' || status=='creator'`
        # падают с SyntaxError → оба перехода = False → юзер застревает.
        expr = condition
        expr = re.sub(r"\|\|", " or ", expr)
        expr = re.sub(r"&&", " and ", expr)
        expr = re.sub(r"(?<![=!<>])=(?!=)", "==", expr)  # одиночное = → == (на всякий)

        try:
            result = eval(expr, {"__builtins__": {}}, safe_ctx)  # noqa: S307
            return bool(result)
        except Exception as e:
            logger.warning("Condition eval failed %r (norm=%r): %s", condition, expr, e)
            # При ошибке — False (не переходим по неизвестному условию)
            return False


# ------------------------------------------------------------------
# Text cleanup
# ------------------------------------------------------------------

def _safe_truncate_callback(cb: str, block_id: int, btn_text: str) -> str:
    """
    Обрезает callback_data до 64 байт (лимит TG) с конца,
    чтобы не ломать короткие значения. Логирует предупреждение.
    """
    encoded = cb.encode("utf-8")
    if len(encoded) <= 64:
        return cb
    cb_bytes = encoded[:64]
    while cb_bytes:
        try:
            result = cb_bytes.decode("utf-8")
            logger.warning(
                "callback_data truncated for block %s btn '%s': %r -> %r",
                block_id, btn_text, cb, result,
            )
            return result
        except UnicodeDecodeError:
            cb_bytes = cb_bytes[:-1]
    return cb[:32]  # last resort


def _clean_salebot_text(text: str) -> str:
    """Убираем SaleBot-шаблоны и артефакты."""
    if not text:
        return ""
    # #{variable} → убираем или оставляем пустым
    text = re.sub(r"#\{[^}]+\}", "", text)
    # #{none}
    text = text.replace("#{none}", "")
    # SaleBot экранировал спецсимволы для MarkdownV2 (\. \! \? \- \( ) и т.п.).
    # Мы шлём в обычном Markdown — снимаем обратный слэш перед ЛЮБЫМ знаком
    # пунктуации, КРОМЕ markdown-разметки * _ ` [ ] (там \ осмыслен).
    # Буквы/цифры/пробелы не трогаем (\n остаётся), ссылки целы (в URL нет \).
    text = re.sub(r"\\([^\w\s*_`\[\]])", r"\1", text)
    # Лишние пробелы/переносы
    text = text.strip()
    return text
