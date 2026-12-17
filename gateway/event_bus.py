"""SAM EventBus — session queue: любой актор → MongoDB + WS монитор + inject-queue."""
import asyncio
import json
import uuid
from datetime import datetime
from typing import Any, Callable
from . import secret_mark
from .env import env_int
from .repos.session_repo import CHANNEL, COMMAND, IGNORE

# assistant_spoken - реплика голосового хода в той части, что прозвучала (gateway/spoken_history.py)
_PERSIST = {"user_message", "assistant_reply", "assistant_spoken", "tool_call", "tool_result"}
# Стриминговые дельты не печатаются в stdout построчно, чтобы не устраивать log-storm при потоке токенов
_QUIET_LOG_EVENTS = frozenset({"assistant_delta"})
# Пометки события, которые ложатся полем в запись реплики: монитор показывает их и после F5, сборка контекста читает;
# ignore - фраза-фон сразу скрыта от модели (SAM-98)
_MARKS = (CHANNEL, IGNORE, COMMAND)
LINGER = "linger"   # итог инструмента, который живёт в истории несколько ходов (тело скилла)

# Очередь событий на одного подписчика (монитор); переполнилась - подписчик отстал
SUBSCRIBER_QUEUE_SIZE = env_int("SAM_MONITOR_QUEUE_SIZE", 1000)
# Последний элемент очереди отписанного подписчика: WS-обработчик закрывает сокет,
# монитор переподключается и получает снимок заново. Без маркера обработчик вечно
# ждал q.get(), монитор висел «connected» без событий (SAM-72).
SUBSCRIBER_DROPPED = "__subscriber_dropped__"


def _as_is(value: Any) -> Any:
    return value


class ThreadPersistSubscriber:
    """Независимый подписчик `EventBus` для записи событий в `ContextThread` (БД) и отправки `thread_ack` (#59)."""

    def __init__(
        self,
        db=None,
        *,
        on_history: Callable[[str], Any] | None = None,
        on_ack: Callable[[str, str], Any] | None = None,
    ) -> None:
        self.db = db
        self.on_history = on_history
        self.on_ack = on_ack

    def __call__(self, event_type: str, data: dict) -> None:
        session_id = data.get("session")
        if event_type not in _PERSIST or self.db is None or not session_id or data.get("system"):
            return
        try:
            from .self_config import get_instance as _get_self_cfg
            if _get_self_cfg().get("debug_mode", False):
                return  # debug — не персистим
        except Exception:
            pass
        self.persist(event_type, session_id, data)

    def persist(self, event_type: str, session_id: str, data: dict) -> bool:
        doc = {"session_id": session_id, "msg_id": data.get("msg_id", ""), "timestamp": datetime.utcnow()}
        if event_type == "user_message":
            doc.update({"role": "user", "content": data.get("content", ""),
                        **({"who": data["who"]} if data.get("who") else {})})
            if secret_mark.is_secret_phrase(doc["content"]):
                doc[secret_mark.FIELD] = True
        elif event_type in ("assistant_reply", "assistant_spoken"):
            doc.update({
                "role": "assistant",
                "content": data.get("content") or data.get("voice") or "",
            })
            if data.get("fate"):
                doc["fate"] = data["fate"]
        elif event_type == "tool_call":
            doc.update({
                "role": "tool_call",
                "tool_name": data.get("name", ""),
                "tool_args": data.get("args", {}),
                "content": "",
            })
        elif event_type == "tool_result" and data.get(LINGER):
            doc.update({"role": "tool", "tool_name": data.get("name", ""), "content": data.get("content", ""),
                        LINGER: True})
        elif event_type == "tool_result":
            return False
        doc.update({k: data[k] for k in _MARKS if data.get(k)})
        try:
            from .sqlite_store import SqliteStore
            if isinstance(self.db, SqliteStore):
                from .repos.sqlite.session_repo import SqliteSessionRepo
                SqliteSessionRepo(self.db).insert_raw(doc)
            else:
                self.db.sessions.insert_one(doc)
        except Exception as e:
            print(f"[EventBus] history write failed: {event_type} session={session_id}: {e}")
            return False
        if self.on_ack is not None and doc.get("msg_id"):
            try:
                self.on_ack(str(doc["msg_id"]), session_id)
            except Exception as e:
                print(f"[EventBus] ack listener failed: session={session_id}: {e}")
        if not doc.get(IGNORE) and self.on_history is not None:
            try:
                self.on_history(session_id)
            except Exception as e:
                print(f"[EventBus] history listener failed: session={session_id}: {e}")
        return True


class EventBus:
    def __init__(self):
        self._subscribers: list[asyncio.Queue] = []
        self._inject_queues: dict[str, asyncio.Queue] = {}
        self._scrub: Callable[[Any], Any] = _as_is
        self._listeners: list[Callable[[str, dict], Any]] = []   # SAM-96: независимые подписчики шины
        self._persist_sub = ThreadPersistSubscriber(
            db=None,
            on_ack=self._emit_ack,
        )

    @property
    def _db(self):
        return self._persist_sub.db

    @_db.setter
    def _db(self, db):
        self._persist_sub.db = db

    @property
    def _on_history(self):
        return self._persist_sub.on_history

    @_on_history.setter
    def _on_history(self, listener):
        self._persist_sub.on_history = listener

    def set_scrubber(self, scrub: Callable[[Any], Any]) -> None:
        """Чем чистить данные события до монитора и истории (SAM-88: секрет не утекает); корень композиции."""
        self._scrub = scrub

    def set_db(self, db):
        """Подключить или отключить (`None`) независимого подписчика записи в `ContextThread`."""
        self._persist_sub.db = db

    def set_history_listener(self, listener: Callable[[str], Any]) -> None:
        """Кого звать с id сессии после записи реплики в историю (SAM-97: постановка сжатия); корень композиции."""
        self._persist_sub.on_history = listener

    def add_listener(self, listener: Callable[[str, dict], Any]) -> None:
        """Слушатель каждого события (тип, данные после маскировки); его сбой - строка в лог, шина работает."""
        self._listeners.append(listener)

    def notify_listeners(self, event_type: str, data: dict) -> None:
        """Внутреннее уведомление слушателей шины без отправки в WS-монитор (например `thread_ack`)."""
        for listener in self._listeners:
            try:
                listener(event_type, data)
            except Exception as e:
                print(f"[EventBus] слушатель {event_type}: {e}")

    def _emit_ack(self, acked_id: str, session_id: str) -> None:
        self.notify_listeners("thread_ack", {"acked_id": acked_id, "session": session_id})

    # ── Subscribe / Unsubscribe (WS monitor) ─────────────────────────────────

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=SUBSCRIBER_QUEUE_SIZE)
        self._subscribers.append(q)
        print(f"[EventBus] +subscriber total={len(self._subscribers)}")
        return q

    def unsubscribe(self, q: asyncio.Queue):
        try:
            self._subscribers.remove(q)
            print(f"[EventBus] -subscriber total={len(self._subscribers)}")
        except ValueError:
            pass

    def _drop(self, q: asyncio.Queue):
        """Отписать отставшего подписчика: очистить очередь и оставить маркер."""
        while not q.empty():
            q.get_nowait()
        q.put_nowait(SUBSCRIBER_DROPPED)
        self.unsubscribe(q)

    # ── Emit ─────────────────────────────────────────────────────────────────

    def emit(self, event_type: str, data: dict):
        msg_id = str(uuid.uuid4())
        data = {**self._scrub(data), "msg_id": msg_id}
        # ts — ISO с UTC suffix; monitor рендерит в local через new Date(iso).
        # Запасной короткий ts оставляем для тех клиентов что не используют ts_iso.
        now_utc = datetime.utcnow()
        payload = json.dumps(
            {
                "type": event_type,
                "ts_iso": now_utc.isoformat() + "Z",
                "ts": now_utc.strftime("%H:%M:%S"),
                **data,
            },
            ensure_ascii=False,
        )
        if event_type not in _QUIET_LOG_EVENTS:
            print(f"[Bus] {event_type} subs={len(self._subscribers)}")

        # 1. Broadcast to WS monitor
        dead = []
        for q in self._subscribers:
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self._drop(q)

        # 2. Независимые слушатели шины (ContextJournal, workflows и др.)
        self.notify_listeners(event_type, data)

        # 3. Опциональный подписчик записи в ContextThread (БД); при db=None шина работает без БД
        self._persist_sub(event_type, data)

    def _persist(self, event_type: str, session_id: str, data: dict):
        self._persist_sub.persist(event_type, session_id, data)

    def _notify_history(self, session_id: str) -> None:
        if self._persist_sub.on_history is None:
            return
        try:
            self._persist_sub.on_history(session_id)
        except Exception as e:
            print(f"[EventBus] history listener failed: session={session_id}: {e}")

    # ── Inject queue (agent loop consumes) ───────────────────────────────────

    def inject(self, session_id: str, message: str):
        if session_id not in self._inject_queues:
            self._inject_queues[session_id] = asyncio.Queue()
        self._inject_queues[session_id].put_nowait(message)
        self.emit("injected", {"content": message, "session": session_id})

    def pop_inject(self, session_id: str) -> str | None:
        q = self._inject_queues.get(session_id)
        if q and not q.empty():
            try:
                return q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        return None


event_bus = EventBus()
