"""User-facing text for the submission bot — YAML-configurable.

``_DEFAULTS`` below is the built-in fallback (also the validation reference for
placeholders). The actual texts a bot owner edits live in the YAML file at
``config.messages_path`` (default ``config/messages.yaml``); values there
override ``_DEFAULTS`` key by key. This module loads that file once at import
time and exposes every key as a module-level attribute (``messages.RULES``,
``from core.messages import RULES``, ...) exactly like the old flat-constants
file did, so call sites do not need to change.

Validation happens at import time, not at the call site: for a plain-string
key, the set of ``{placeholder}`` fields in the override must exactly match
the set in ``_DEFAULTS`` (extracted via ``string.Formatter``, so ``{{escaped}}``
braces are ignored correctly); for a dict-valued key (``MEDIA_TYPE_LABELS``,
``TOPIC_LEGEND_DESCRIPTIONS``) the override's sub-keys must be a subset of the
default's. Any mismatch — typoed key, dropped/renamed placeholder, wrong type
— raises :class:`core.exceptions.MessagesConfigError` and the bot refuses to
start, rather than failing with a ``KeyError`` inside some handler's
``.format()`` call later.

IMPORTANT: Callers are responsible for ``html.escape``-ing user-controlled arguments
when these templates are rendered with ``parse_mode="HTML"``.  Do NOT pass raw
user input (names, captions, reasons) directly into format strings without escaping.
"""

from __future__ import annotations

import re
from pathlib import Path
from string import Formatter

import yaml

from core.config import config
from core.exceptions import MessagesConfigError
from core.logging import get_logger

logger = get_logger(__name__)

# Regex-parsed status key order for the pinned legend (see
# ``core.topic_status_config.build_topic_nav_legend``). Not translatable prose
# — the wiring, not the text — so it is not part of ``_DEFAULTS``/YAML.
TOPIC_LEGEND_STATUS_KEYS = (
    "pending",
    "editing",
    "scheduled",
    "published",
    "rejected",
    "cancelled",
)

# Pattern used by IsModeratorReply filter in contact.py to extract sub_id from
# bot messages. Tied to the literal "поста #{sub_id}" wording inside
# MODERATOR_MESSAGE_TO_VIEWER below — if that wording changes, this regex must
# change with it, so it is intentionally NOT exposed via messages.yaml.
VIEWER_REPLY_PATTERN = r"поста #(\d+)"

# Паттерн для фильтра IsDirectModeratorReply в contact.py: отличает прямое
# сообщение от модерации (без привязки к заявке) от сообщения по поводу поста.
# Завязан на дословную формулировку внутри MODERATOR_DIRECT_MESSAGE_TO_VIEWER
# ниже — поэтому, как и VIEWER_REPLY_PATTERN, намеренно не выносится в YAML.
DIRECT_REPLY_PATTERN = r"Сообщение от модерации"

# Built-in defaults — also the reference used to validate config/messages.yaml
# overrides (placeholder sets for strings, sub-key sets for dicts).
_DEFAULTS: dict[str, str | dict[str, str]] = {
    'RULES': 'Привет! Я бот-предложка творчества.\nВы можете поделиться своим творчеством через меня, и в случае прохождения модерации ваш пост будет опубликован в канале.\n\n<b>Как предложить пост:</b>\n• Отправь мне изображение, видео или текст.\n• Можно прикреплять сразу несколько файлов за раз.\n• Обязательно укажи ссылку на себя (тгк, группа ВК или что угодно, если есть)!\n\n<b>Правила:</b>\n• Контент должен быть авторским или с обязательным указанием источника.\n• Без NSFW, 18+, AI, спама и оскорблений.\n• Кровь, оголённый торс и сцены близости — под спойлер!\n• Количество предложенных постов не ограничено.\n\nПосле модерации пост будет опубликован в основном канале, и ты получишь уведомление об этом. Модераторы оставляют право отклонить публикацию без уведомления.',
    'HELP': '<b>Доступные команды:</b>\n\n/start — правила предложки\n/help — эта справка\n/cancel — отменить текущее действие',
    'CANCEL_NOTHING': 'Нет активного действия для отмены.',
    'CANCEL_OK': 'Действие отменено.',
    'CANCEL_REVERTED': 'Возврат к посту.',
    'LOCK_NOOP_HELD_BY': '🔒 Пост сейчас редактирует {mod}. Попробуйте позже.',
    'LOCK_NOOP_GENERIC': '🔒 Эта кнопка временно неактивна.',
    'LOCK_NOOP_SELF': '✏️ Этот пост редактируете вы — откройте чат с ботом.',
    'SUBMISSION_ACCEPTED': '<b>Пост (#{sub_id})</b> принят в предложку! Спасибо!\n\nТы получишь уведомление, когда он будет опубликован.',
    'TEXT_EMPTY_WARNING': 'Сообщение не может быть пустым. Отправь текст или медиафайл.',
    'TEXT_TOO_LONG': 'Текст слишком длинный ({length} символов). Максимум — {max_length}.',
    'SUBMISSION_NOT_FOUND': 'Пост не найден.',
    'SUBMISSION_CARD_STALE': '⚠️ Пост #{sub_id} отсутствует в базе — карточка в теме устарела или ссылка недействительна. Эту карточку можно игнорировать.',
    'NOT_YOUR_SUBMISSION': 'Это не твой пост.',
    'SUBMISSION_CANT_CANCEL': 'Пост уже нельзя отменить (статус: {status}).',
    'SUBMISSION_CANCELLED': '<b>Пост (#{sub_id})</b> отменён.',
    'PUBLISHED_NOTIFICATION': 'Твой <b>пост (#{sub_id})</b> опубликован в канале! Спасибо за твоё творчество!',
    'UNSUPPORTED_MEDIA': 'Этот тип медиа не поддерживается. Отправьте фото, видео, GIF или документ.',
    'YOU_ARE_BANNED': 'Вы заблокированы и не можете отправлять посты.\n\n<b>Причина:</b> {reason}',
    'POST_NOT_FOUND_OR_CANCELLED': 'Пост не найден или был отменён автором.',
    'CHOOSE_ACTION': 'Выберите действие:',
    'EDIT_CAPTION_PROMPT': 'Текущий текст — в сообщении выше: его можно скопировать, поправить и отправить.\nДоступно символов: {remaining} (с учётом тегов).\nИли /cancel для отмены.',
    'EDIT_CAPTION_PROMPT_EMPTY': 'Отправьте описание для поста.\nДоступно символов: {remaining} (с учётом тегов).\nИли /cancel для отмены.',
    'EDIT_CAPTION_TOO_LONG': 'Описание с тегами слишком длинное: {total} символов при лимите {limit}. Нужно убрать ещё {overflow}.',
    'TAGS_WIZARD_SECTION': 'Выберите теги из раздела «{section}»:',
    'TAGS_WIZARD_SECTION_EMPTY_HINT': '\n\n<i>В этом разделе пока нет пресетов. Добавить их можно в Управление → Пресеты тегов, либо ввести теги вручную на странице «Кастомные теги».</i>',
    'TAGS_WIZARD_CUSTOM': 'Отправьте дополнительные теги текстом (например: #тег1 #тег2),\nили нажмите «Завершить редактирование».',
    'TAGS_WIZARD_CUSTOM_REMOVE_HINT': '\nЧтобы убрать тег, нажмите на него ниже.',
    'CUSTOM_TAG_REMOVED': 'Тег #{tag} убран.',
    'TAGS_WIZARD_SUGGESTED_HINT': '💡 Автор предлагал теги: {tags}\nОтправь нужные из них сообщением, если хочешь добавить.',
    'TAGS_WIZARD_SUGGESTED_FUZZY': '#{raw} (похоже на #{guess})',
    'TAGS_UPDATED': 'Теги обновлены.',
    'TAGS_PREVIEW_HEADER': '<b>Предпросмотр:</b>\n{preview}\n─────────',
    'CUSTOM_TAG_TOO_LONG': 'Тег «{tag}» слишком длинный (максимум {max} символов).',
    'CUSTOM_TAGS_LIMIT': 'Превышен лимит пользовательских тегов (максимум {max} шт.).',
    'TAGS_TOO_LONG': 'Итоговая подпись с тегами слишком длинная ({length} символов). Максимум — {max_length}. Уберите лишние теги.',
    'REJECT_REASON_PROMPT': 'Укажите причину отклонения поста #{sub_id}.\nИли /cancel для отмены.',
    'REJECTED_WITH_REASON': 'Пост #{sub_id} отклонён.\n\n<b>Причина:</b> {reason}',
    'REJECTED_SILENT': 'Пост #{sub_id} тихо отклонён.',
    'REJECTION_NOTIFICATION': '😔 Твой пост #{sub_id} был отклонён модератором.\n\n<b>Причина:</b> {reason}',
    'PICK_DATE': 'Выберите дату публикации:',
    'PICK_HOUR': 'Дата: {date}\nВыберите час:',
    'PICK_MINUTE': 'Дата: {date}\nВыберите минуты:',
    'PICK_BUSY_HEADER': 'На этот день уже запланировано:',
    'PICK_BUSY_LINE': '• {time} — #{sub_id}',
    'CONFIRM_SCHEDULE': '<b>Подтверждение публикации поста #{sub_id}</b>\n\n{summary}',
    'SCHEDULED_OK': 'Пост #{sub_id} запланирован на {time}.',
    'UNSCHEDULED_OK': 'Пост #{sub_id} снят с расписания.',
    'CONFIRM_PUBLISH_NOW': '<b>Опубликовать пост #{sub_id} прямо сейчас?</b>\n\n{summary}',
    'CONFIRM_DESCRIPTION_DETACHED': '<i>Описание длинное — полный текст следующим сообщением.</i>',
    'PUBLISHED_NOW_OK': 'Пост #{sub_id} опубликован в канал.',
    'PUBLISH_NOW_FAILED': 'Не удалось опубликовать пост #{sub_id}. Ошибка: {error}',
    'PUBLISH_NOW_STATE_UNKNOWN': 'Пост #{sub_id}, возможно, уже опубликован, но бот не смог сохранить это в базе. Повторно публиковать не нужно — проверьте канал.',
    'POST_CANCELLED_BY_AUTHOR': 'Пост был отменён автором.',
    'BAN_REASON_PROMPT': 'Укажите причину блокировки автора поста #{sub_id}.\nИли /cancel для отмены.',
    'USER_BANNED': 'Пользователь {user} заблокирован.\n\n<b>Причина:</b> {reason}',
    'USER_UNBANNED': 'Пользователь {user} разблокирован.',
    'USER_ALREADY_BANNED': 'Пользователь уже заблокирован.',
    'USER_ALREADY_UNBANNED': 'Пользователь уже разблокирован.',
    'CANNOT_BAN_MODERATOR': 'Нельзя заблокировать модератора.',
    'MODERATOR_HOME': '<b>Панель модератора</b>\n\nЗдесь находится глобальное управление ботом: пресеты тегов, список заблокированных пользователей и восстановление карточек.',
    'MODERATOR_HELP': '<b>Команды модератора</b>\n\n/start — открыть панель модератора\n/help — эта справка\n/cancel — отменить текущий ввод или закрыть активный экран',
    'MANAGEMENT_MENU_TEXT': '<b>Управление</b>\n\nВыберите раздел.',
    'MANAGEMENT_BANNED_USERS_TEXT': '<b>Забаненные пользователи</b>\n\nНажмите на пользователя, чтобы снять блокировку.',
    'MANAGEMENT_NO_BANNED_USERS_TEXT': '<b>Забаненные пользователи</b>\n\nСписок пуст.',
    'MANAGEMENT_RECOVER_TEXT': '<b>Recover постов</b>\n\n{body}',
    'TAG_PRESETS_MENU_TEXT': '<b>Пресеты тегов</b>\n\nВыберите раздел для управления.',
    'TAG_PRESET_SECTION_TEXT': '<b>{section}</b>\n\nЭлементов: {count}\nВыберите запись для редактирования или добавьте новую.\n\nНовый элемент можно отправить как <code>тег</code> или <code>label | tag</code>.',
    'TAG_PRESET_SECTION_EMPTY_TEXT': '<b>{section}</b>\n\nСписок пуст. Можно добавить первый элемент.\n\nОтправьте <code>тег</code> или <code>label | tag</code>.',
    'TAG_PRESET_ITEM_TEXT': '<b>{section}</b>\n\n<b>Label:</b> {label}\n<b>Tag:</b> <code>#{tag}</code>',
    'TAG_PRESET_SECTION_DELETE_CONFIRM_TEXT': '<b>{section}</b>\n\nУдалить раздел и все {count} его пресетов?\n\nУже сохранённые теги в постах не изменятся: при следующем открытии wizard они останутся в custom tags.',
    'TAG_PRESET_DELETE_CONFIRM_TEXT': '<b>{section}</b>\n\nУдалить элемент <b>{label}</b> с тегом <code>#{tag}</code>?',
    'TAG_PRESET_ADD_PROMPT': '<b>{section}</b>\n\nОтправьте новый элемент в формате <code>тег</code> или <code>label | tag</code>.\nПример: <code>МайнШилд 5 | MineShield5</code>\n\nОдна кнопка может ставить несколько тегов сразу — перечислите их через пробел:\n<code>МайнШилд5 | #MineShield5 #МайнШилд5</code>',
    'TAG_PRESET_SECTION_ADD_PROMPT': '<b>Новый раздел</b>\n\nОтправьте название раздела. Новый раздел сразу появится в wizard и будет выводиться сеткой 3 в ряд.',
    'TAG_PRESET_SECTION_EDIT_PROMPT': '<b>{section}</b>\n\nОтправьте новое название раздела.',
    'TAG_PRESET_EDIT_LABEL_PROMPT': '<b>{section}</b>\n\nТекущий label: <b>{label}</b>\nОтправьте новый label.',
    'TAG_PRESET_EDIT_TAG_PROMPT': '<b>{section}</b>\n\nТекущий tag: <code>#{tag}</code>\nОтправьте новый tag (# можно не писать). Несколько тегов через пробел станут одной кнопкой.',
    'TAG_PRESET_SECTION_CREATED': 'Раздел добавлен.',
    'TAG_PRESET_SECTION_UPDATED': 'Раздел обновлён.',
    'TAG_PRESET_SECTION_DELETED': 'Раздел удалён.',
    'TAG_PRESET_CREATED': 'Элемент добавлен.',
    'TAG_PRESET_UPDATED': 'Элемент обновлён.',
    'TAG_PRESET_DELETED': 'Элемент удалён.',
    'TAG_PRESET_NOT_FOUND': 'Элемент больше не найден.',
    'TAG_PRESET_SECTION_NOT_FOUND': 'Раздел больше не найден.',
    'TAG_PRESET_EMPTY_SECTION_LABEL': 'Название раздела не может быть пустым.',
    'TAG_PRESET_EMPTY_LABEL': 'Label не может быть пустым.',
    'TAG_PRESET_EMPTY_TAG': 'Tag не может быть пустым.',
    'TAG_PRESET_INVALID_TAG': 'Tag не распознан: нужен хотя бы один тег. # можно не писать.',
    'TAG_PRESET_INVALID_FORMAT': 'Используйте формат <code>тег</code> или <code>label | tag</code>.',
    'TAG_PRESET_DUPLICATE_SECTION_LABEL': 'Раздел с таким названием уже есть.',
    'TAG_PRESET_DUPLICATE_LABEL': 'Элемент с таким label уже есть в этом разделе.',
    'TAG_PRESET_DUPLICATE_TAG': 'Элемент с таким tag уже есть в этом разделе.',
    'BTN_MANAGEMENT': 'Управление',
    'BTN_SUBMIT_ART': '📨 Предложить арт',
    'BTN_CLOSE': 'Закрыть',
    'BTN_TAG_PRESETS': 'Пресеты тегов',
    'BTN_BANNED_USERS': 'Забаненные пользователи',
    'BTN_RECOVER_POSTS': 'Recover постов',
    'BTN_BACK': 'Назад',
    'BTN_ADD': 'Добавить',
    'BTN_ADD_SECTION': 'Добавить раздел',
    'BTN_EDIT_LABEL': 'Изменить label',
    'BTN_EDIT_TAG': 'Изменить tag',
    'BTN_EDIT_SECTION': 'Переименовать раздел',
    'BTN_DELETE': 'Удалить',
    'BTN_DELETE_SECTION': 'Удалить раздел',
    'BTN_DELETE_CONFIRM': 'Да, удалить',
    'BTN_EDIT_MEDIA': '🖼 Редактировать медиа',
    'BTN_ADD_MEDIA': '➕ Добавить медиа',
    'BTN_MEDIA_DONE': '← Готово',
    'MEDIA_TYPE_LABELS': {'photo': '📷 Фото', 'video': '🎬 Видео', 'animation': '🎞 GIF', 'document': '📄 Документ'},
    'MEDIA_MANAGER_TITLE': '🖼 <b>Медиа поста #{sub_id}</b> — вложений: {count}',
    'MEDIA_ADD_PROMPT': 'Пришлите медиа (можно альбомом). Когда закончите — нажмите «Готово».',
    'MEDIA_DELETED': 'Вложение удалено.',
    'MEDIA_DELETE_LAST_FORBIDDEN': 'Нельзя удалить последнее вложение. У поста должно остаться хотя бы одно медиа (или сделайте его текстовым иначе).',
    'MEDIA_ADDED': 'Медиа добавлено ({count} шт.).',
    'MEDIA_COMPOSITION_INVALID': 'Нельзя смешивать эти типы вложений в одном посте: GIF можно отправлять только отдельно, документы — только с документами.',
    'MEDIA_CAPTION_TOO_LONG_FOR_MEDIA': 'Не получается добавить медиа: описание длиннее 1024 символов, что превышает лимит для медиа-поста. Сократите описание.',
    'MEDIA_TOO_MANY_ITEMS': 'Не получается добавить медиа: в посте может быть не больше {limit} вложений (сейчас {current}, добавляется {adding}). Удалите лишние или отправьте меньше файлов.',
    'MEDIA_UNSUPPORTED': 'Этот тип медиа не поддерживается.',
    'MEDIA_ADDING_EXPECT_MEDIA': 'Ожидаю медиа. Пришлите файл или нажмите «Готово» для выхода.',
    'MODERATOR_SUBMIT_PROMPT': 'Пришлите фото, видео, GIF или текст — он попадёт в предложку.\nМожно прислать несколько. Для выхода — /cancel.',
    'RECOVER_NO_ACTIVE': 'Нет активных постов для проверки.',
    'RECOVER_CHECKING': 'Проверяю {count} активных постов...',
    'RECOVER_DONE': 'Восстановлено постов: {recovered} из {total} активных.',
    'RECOVER_ALL_OK': 'Все {total} активных постов на месте.',
    'CONTACT_PROMPT': 'Напишите сообщение автору поста #{sub_id}.\nИли /cancel для отмены.',
    'MODERATOR_MESSAGE_TO_VIEWER': 'Сообщение от модератора по поводу поста #{sub_id}:\n\n{text}\n\n<i>Ответьте на это сообщение, чтобы ответить модератору.</i>',
    'MESSAGE_SENT': 'Сообщение отправлено автору.',
    'MESSAGE_FAILED': 'Не удалось отправить сообщение (пользователь заблокировал бота?).',
    'REPLY_SENT': 'Ваш ответ отправлен модератору.',
    'REPLY_TEXT_ONLY': 'Пожалуйста, ответьте текстом — медиафайлы в ответах модератору не поддерживаются.',
    'RATE_LIMIT_EXCEEDED': 'Слишком много запросов. Подождите немного.',
    'SCHEDULE_TIME_PAST': 'Выбранное время уже прошло. Выберите другое.',
    'SUBMISSION_NOT_AVAILABLE': 'Заявка недоступна или уже обработана.',
    'SOMETHING_WENT_WRONG': 'Произошла ошибка. Попробуйте снова.',
    'NETWORK_ERROR_RETRY': '⚠️ Проблемы со связью с Telegram. Повторите действие через пару секунд.',
    'CAPTION_TOO_LONG': 'Описание слишком длинное. Максимум — 1024 символа для медиапоста (без учёта тегов).',
    'MEDIA_GROUP_EXTRA_CAPTIONS_WARNING': '⚠️ Обратите внимание: описание принято только с первого файла альбома. Подписи к остальным файлам ({count} шт.) проигнорированы — Telegram не поддерживает отдельные подписи для каждого файла в альбоме.',
    'TOPIC_LEGEND_DESCRIPTIONS': {'pending': 'пост ждёт модерации', 'editing': 'модератор редактирует прямо сейчас', 'scheduled': 'запланировано', 'published': 'опубликовано', 'rejected': 'последний пост отклонён', 'cancelled': 'последний пост отменён автором'},
    'TOPIC_NAV_LEGEND_TEMPLATE': '<b>Статусы тем:</b>\n{status_lines}\n\n<b>Полезные команды модератора:</b>\n• Редактирование пресетов тегов — {panel_link} → «Управление» → «Пресеты тегов»\n• Разбан пользователей — {panel_link} → «Управление» → «Заблокированные»\n',
    'TOPIC_NAV_PANEL_LINK': '<a href="https://t.me/{bot_username}?start=panel">панель модератора</a>',
    'LEGEND_MOVED_NOTICE': 'ℹ️ Легенда статусов переехала в закреплённую сводку предложки.',
    'TOPIC_NAV_PANEL_PLAIN': 'панель модератора (DM боту → /start)',
    'TOPIC_WELCOME_TEXT': '👤 Тема пользователя: {display}\n\nЗдесь появляются все посты этого автора и переписка с модерацией.',
    'MODERATOR_POST_LOCKED': '🔒 Пост #{sub_id} сейчас редактирует {mod}. Попробуйте позже.',
    'MODERATOR_LOCK_LOST': '⌛ Ваша сессия редактирования истекла. Закройте этот экран и откройте пост заново.',
    'TOPIC_NOTIFY_CAPTION_CHANGED': '✏️ {mod} изменил описание поста #{sub_id}.\n\n{diff}',
    'TOPIC_NOTIFY_TAGS_CHANGED': '🏷 {mod} изменил теги поста #{sub_id}.\n\n{diff}',
    'TOPIC_NOTIFY_SCHEDULED': '📅 {mod} запланировал пост #{sub_id} на {time}.',
    'TOPIC_NOTIFY_RESCHEDULED': '📅 {mod} перенёс публикацию поста #{sub_id} на {time}.',
    'TOPIC_NOTIFY_UNSCHEDULED': '📅 {mod} снял пост #{sub_id} с расписания.',
    'TOPIC_NOTIFY_PUBLISHED_BY_MOD': '✅ {mod} опубликовал пост #{sub_id} вручную.',
    'TOPIC_NOTIFY_PUBLISHED_SCHEDULED': '✅ Пост #{sub_id} опубликован по расписанию.',
    'TOPIC_NOTIFY_REJECTED': '❌ {mod} отклонил пост #{sub_id}.\n\n<b>Причина:</b> {reason}',
    'TOPIC_NOTIFY_REJECTED_SILENT': '❌ {mod} тихо отклонил пост #{sub_id}.',
    'TOPIC_NOTIFY_BANNED': '🚫 {mod} заблокировал автора поста #{sub_id}.\n\n<b>Причина:</b> {reason}',
    'TOPIC_NOTIFY_UNBANNED': '✅ {mod} разблокировал пользователя {user}.',
    'TOPIC_NOTIFY_VIEWER_CANCELLED': '🚫 Автор отменил пост #{sub_id}.',
    'TOPIC_NOTIFY_MEDIA_CHANGED': '🖼 Состав медиа изменён модератором {mod} (пост #{sub_id})',
    'TOPIC_CARD_OUTDATED': '♻️ <b>Устаревшая версия поста #{sub_id}</b>\nСостав медиа изменён — актуальная карточка ниже ⬇️',
    'TOPIC_CARD_SUGGESTED_TAGS': '<i>Автор предложил теги: {tags}</i>',
    'TOPIC_CARD_DESCRIPTION_DETACHED': '<b>Описание:</b> <i>длинное, отправлено отдельным сообщением</i>',
    'TOPIC_CONTACT_FROM_MOD': '💬 {mod} → автору:\n\n{text}',
    'TOPIC_CONTACT_FROM_VIEWER': '💬 Автор → модерации:\n\n{text}',
    'ADMIN_NOTIFY_PRESET_CREATED': '🏷 {actor} добавил пресет <b>{label}</b> (#{tag}) в раздел «{section}».',
    'ADMIN_NOTIFY_PRESET_UPDATED': '🏷 {actor} изменил пресет <b>{label}</b> (#{tag}) в разделе «{section}».',
    'ADMIN_NOTIFY_PRESET_DELETED': '🏷 {actor} удалил пресет <b>{label}</b> (#{tag}) из раздела «{section}».',
    'ADMIN_NOTIFY_SECTION_CREATED': '📂 {actor} добавил раздел тегов <b>{label}</b>.',
    'ADMIN_NOTIFY_SECTION_UPDATED': '📂 {actor} переименовал раздел тегов в <b>{label}</b>.',
    'ADMIN_NOTIFY_SECTION_DELETED': '📂 {actor} удалил раздел тегов <b>{label}</b> со всеми его пресетами.',
    'ADMIN_NOTIFY_USER_BANNED': '🚫 {actor} заблокировал пользователя {user}.\n\n<b>Причина:</b> {reason}',
    'ADMIN_NOTIFY_USER_UNBANNED': '✅ {actor} разблокировал пользователя {user}.',
    # ── Moderators screen (roles management UI) ────────────────────────
    'MODERATORS_MENU_TEXT': '<b>Модераторы</b>\n\nНажмите на пользователя, чтобы открыть карточку.',
    'MODERATORS_EMPTY_TEXT': '<b>Модераторы</b>\n\nСписок пуст.',
    'ROLE_LABEL_ADMIN': 'Администратор',
    'ROLE_LABEL_MODERATOR': 'Модератор',
    'ROLE_FROM_ENV_BADGE': '(из .env)',
    'MODERATOR_CARD_TEXT': '<b>{name}</b>\n\n<b>Роль:</b> {role}\n<b>Telegram:</b> {username}\n<b>ID:</b> <code>{telegram_id}</code>\n{granted_info}',
    'MODERATOR_REMOVE_CONFIRM_TEXT': 'Удалить {user} из модераторов?\n\nМодератор потеряет доступ к панели.',
    'MODERATOR_REVOKE_ADMIN_CONFIRM_TEXT': 'Снять с {user} права администратора?\n\nАдминистратор останется модератором.',
    'BTN_MODERATORS': 'Модераторы',
    'BTN_ADD_MODERATOR': 'Добавить модератора',
    'BTN_INVITE_LINK': 'Создать ссылку-приглашение',
    'BTN_ENTER_ID': 'Ввести telegram_id',
    'BTN_GRANT_ADMIN': 'Сделать админом',
    'BTN_REVOKE_ADMIN': 'Снять админа',
    'BTN_REMOVE_MODERATOR': 'Удалить из модераторов',
    'MODERATOR_SELF_ACTION_FORBIDDEN': 'Нельзя менять роль самому себе.',
    'MODERATOR_LAST_ADMIN_FORBIDDEN': 'Нельзя снять роль последнего администратора.',
    'MODERATOR_CONFIG_PROTECTED': '{user} назначен через .env — изменить его роль нельзя.',
    'MODERATOR_ALREADY_MODERATOR': '{user} уже модератор.',
    'MODERATOR_TARGET_BANNED': '⛔ {user} заблокирован. Сначала разблокируйте его, чтобы выдать роль.',
    'MODERATOR_INVALID_ID': 'Некорректный telegram_id. Введите положительное целое число.',
    'MODERATOR_ENTER_ID_PROMPT': 'Отправьте <code>telegram_id</code> пользователя, которого нужно назначить модератором.',
    'MODERATOR_INVITE_LINK_TEXT': 'Ссылка-приглашение готова:\n\n{link}\n\nДействует {ttl_hours} ч и может быть использована только один раз.',
    'MODERATOR_INVITE_INVALID': 'Ссылка недействительна или уже использована.',
    'MODERATOR_INVITE_WELCOME': '🎉 Поздравляем, {user}! Теперь вы модератор бота.',
    'MODERATOR_ROLE_REMOVED_NOTICE': 'С вас снята роль модератора.',
    'MODERATOR_ADMIN_GRANTED_NOTICE': 'Вам выданы права администратора.',
    'MODERATOR_ADMIN_REVOKED_NOTICE': 'С вас сняты права администратора. Роль модератора сохранена.',
    'MODERATOR_INVITE_ALREADY_MODERATOR': '{user}, вы уже модератор.',
    'MODERATOR_INVITE_BANNED': '⛔ Вы заблокированы и не можете получить роль модератора.',
    'ADMIN_NOTIFY_MODERATOR_ADDED': '👤 {actor} назначил {user} модератором.',
    'ADMIN_NOTIFY_MODERATOR_REMOVED': '👤 {actor} снял {user} с роли модератора.',
    'ADMIN_NOTIFY_ADMIN_GRANTED': '👑 {actor} выдал {user} права администратора.',
    'ADMIN_NOTIFY_ADMIN_REVOKED': '👑 {actor} снял с {user} права администратора.',
    'ADMIN_NOTIFY_RECOVER_USED': '♻️ {actor} использовал Recover постов.',
    'BAN_TARGET_IS_MODERATOR': '⛔ Нельзя заблокировать модератора. Сначала снимите с него роль.',
    'ROLE_BOOTSTRAP_PLACEHOLDER_NAME': '(не заходил)',
    'AUTHOR_NAME_FALLBACK': '(без имени)',
    'MODERATORS_ADMIN_ONLY': '⛔ Раздел «Модераторы» доступен только администраторам.',
    'MODERATOR_GRANTED_FROM_ENV': 'Назначен через .env',
    'MODERATOR_GRANTED_INFO': 'Роль изменена: {when} · {by}',
    'MANAGEMENT_PRESET_LOCKED': '🔒 Раздел пресетов сейчас редактирует {mod}. Попробуйте позже.',
    'MANAGEMENT_BANNED_LOCKED': '🔒 Список заблокированных сейчас редактирует {mod}. Попробуйте позже.',
    'MANAGEMENT_MODERATORS_LOCKED': '🔒 Список модераторов сейчас редактирует {mod}. Попробуйте позже.',
    'MANAGEMENT_LOCK_LOST': '⌛ Ваша сессия управления истекла. Войдите в раздел заново.',
    'RECOVER_ADMIN_ONLY': '⛔ Функция Recover доступна только администраторам.',
    'RECOVER_ALREADY_RUNNING': '♻️ Recover уже запущен. Дождитесь его завершения.',
    # ── Author card ───────────────────────────────────────────────────
    'AUTHOR_CARD_TEXT': '👤 <b>{name}</b>{username_line}\nID: <code>{telegram_id}</code>\nПервая заявка: {first_seen}\n\nВсего заявок: <b>{total}</b>\n✅ Опубликовано: {published}   ❌ Отклонено: {rejected}\n🕓 В очереди: {pending}   🗓 Запланировано: {scheduled}{ban_line}{note_line}',
    'AUTHOR_CARD_USERNAME_LINE': ' (@{username})',
    'AUTHOR_CARD_BAN_LINE': '\n\n🚫 <b>Заблокирован.</b> Причина: {reason}',
    'AUTHOR_CARD_NO_BAN_LINE': '',
    'AUTHOR_CARD_NOTE_LINE': '\n\n📝 Заметка: {note}',
    'AUTHOR_CARD_NO_NOTE_LINE': '',
    'AUTHOR_CARD_FIRST_SEEN_NEVER': '—',
    'AUTHOR_CARD_TOPIC_LINK': '\n\n<a href="{url}">Перейти в тему автора</a>',
    'AUTHOR_CARD_BTN_BAN': '🚫 Забанить',
    'AUTHOR_CARD_BTN_UNBAN': '♻️ Разбанить',
    'AUTHOR_CARD_BTN_NOTE': '📝 Заметка',
    'AUTHOR_CARD_BTN_CONTACT': '✉️ Связаться',
    'AUTHOR_CARD_BTN_CANCEL': '✖️ Отмена',
    'AUTHOR_CARD_NOTE_PROMPT': 'Отправьте текст заметки об авторе {user} следующим сообщением. Пустая заметка — отправьте «-».',
    'AUTHOR_CARD_NOTE_SAVED': 'Заметка сохранена.',
    'AUTHOR_CARD_NOTE_CLEARED': 'Заметка удалена.',
    'AUTHOR_CARD_BAN_PROMPT': 'Причина блокировки автора {user}? Отправьте текст следующим сообщением.',
    'AUTHOR_CARD_UNBANNED': 'Автор {user} разблокирован.',
    'AUTHOR_CARD_CANCELLED': 'Действие отменено.',
    'AUTHOR_CARD_CANNOT_BAN_MODERATOR': 'Нельзя заблокировать модератора или администратора.',
    'AUTHOR_CARD_CONTACT_PROMPT': 'Что передать автору {user}? Отправьте текст следующим сообщением.',
    # ── /user command ─────────────────────────────────────────────────
    'USER_LOOKUP_USAGE': 'Использование: <code>/user &lt;telegram_id&gt;</code> или <code>/user @username</code>',
    'USER_LOOKUP_NOT_FOUND': 'Пользователь не найден в базе. По @username находятся только те, кто уже писал боту.',
    'USER_LOOKUP_AMBIGUOUS': 'Найдено несколько пользователей с таким ником — Telegram позволяет менять username, и старая запись могла остаться в базе. Укажи числовой Telegram ID (<code>/user &lt;telegram_id&gt;</code>).',
    'USER_LOOKUP_NO_TOPIC': 'У автора ещё нет темы в группе (не присылал заявок).',
    # ── Dashboard ─────────────────────────────────────────────────────
    'DASHBOARD_TEXT': '📊 <b>Сводка предложки</b>\n\n📥 Всего предложено: <b>{total_submitted}</b> ({submitted_authors})\n📤 Всего опубликовано: <b>{total_published}</b> ({published_authors})\n\n🕓 В очереди: <b>{pending}</b>\n🗓 Запланировано: <b>{scheduled}</b>\n⛔️ С ошибкой: <b>{dead}</b>\n✅ Опубликовано за 7 дней: {published_7d}\n\n{locks_block}',
    'DASHBOARD_LOCKS_HEADER': '✏️ <b>Сейчас в работе:</b>',
    'DASHBOARD_LOCK_SUBMISSION': '• {mod} → пост #{sub_id}',
    'DASHBOARD_LOCK_MANAGEMENT': '• {mod} → раздел «{section}»',
    'DASHBOARD_LOCKS_EMPTY': '✏️ Сейчас никто ничего не редактирует.',
    'DASHBOARD_LOCKS_MORE': '… и ещё {count}',
    'DASHBOARD_SECTION_LABELS': {'presets': 'Пресеты тегов', 'banned': 'Забаненные', 'moderators': 'Модераторы'},
    # ── Dead publications ─────────────────────────────────────────────
    'SCHEDULE_DEAD_HEADER': '⛔️ <b>Не будут опубликованы (задача не создана):</b>',
    'SCHEDULE_DEAD_LINE': '<b>{date} {time}</b> · {author} (#{sub_id}) → {link}',
    'ADMIN_NOTIFY_DEAD_PUBLICATIONS': '⛔️ При старте найдено просроченных публикаций: <b>{count}</b>. Они просрочены более чем на 24 часа и не были поставлены в расписание — сами не выйдут.\n\n{items}\n\nПерепланируйте или отклоните их вручную.',
    'ADMIN_NOTIFY_DEAD_PUBLICATION_ITEM': '• пост #{sub_id} — было запланировано на {when}',
    'ADMIN_NOTIFY_PUBLISH_FAILED': '⛔️ Пост #{sub_id} не опубликован по расписанию: все попытки ({attempts}) не удались.\n\nОшибка: {error}\n\nПерепланируйте его вручную или опубликуйте сейчас.',
    'ADMIN_NOTIFY_PUBLISH_STATE_UNKNOWN': '⚠️ Пост #{sub_id}, возможно, уже опубликован, но бот не смог сохранить это в базе. Повторно публиковать его не будем — проверьте канал вручную.',
    # ── Direct channel ────────────────────────────────────────────────
    'MODERATOR_DIRECT_MESSAGE_TO_VIEWER': '✉️ <b>Сообщение от модерации</b>\n\n{text}\n\n<i>Ответьте на это сообщение (reply), чтобы написать модераторам.</i>',
    'DIRECT_REPLY_SENT': 'Ответ отправлен модераторам.',
    'TOPIC_NOTIFY_DIRECT_FROM_MODERATOR': '✉️ {mod} написал автору напрямую:\n{text}',
    'TOPIC_NOTIFY_DIRECT_FROM_VIEWER': '💬 Автор ответил:\n{text}',
    'DIRECT_MESSAGE_SENT': 'Сообщение отправлено автору.',
    'DIRECT_MESSAGE_FAILED': 'Не удалось доставить сообщение автору (возможно, он заблокировал бота).',
}


def _placeholders(template: str) -> frozenset[str]:
    return frozenset(
        field_name
        for _, field_name, _, _ in Formatter().parse(template)
        if field_name
    )


def _validate_and_merge(
    defaults: dict[str, str | dict[str, str]],
    overrides: dict,
    *,
    source: str,
) -> dict[str, str | dict[str, str]]:
    unknown = set(overrides) - set(defaults)
    if unknown:
        raise MessagesConfigError(
            f"{source}: неизвестные ключи {sorted(unknown)} — такого сообщения "
            f"не существует, проверьте опечатку или уберите ключ."
        )

    merged = dict(defaults)
    for key, override_value in overrides.items():
        default_value = defaults[key]

        if isinstance(default_value, dict):
            if not isinstance(override_value, dict):
                raise MessagesConfigError(
                    f"{source}: {key} должен быть словарём с ключами "
                    f"{sorted(default_value)}, получено {type(override_value).__name__}."
                )
            unknown_subkeys = set(override_value) - set(default_value)
            if unknown_subkeys:
                raise MessagesConfigError(
                    f"{source}: {key} содержит неизвестные под-ключи "
                    f"{sorted(unknown_subkeys)}, ожидались {sorted(default_value)}."
                )
            merged_dict = dict(default_value)
            merged_dict.update(override_value)
            merged[key] = merged_dict
            continue

        if not isinstance(override_value, str):
            raise MessagesConfigError(
                f"{source}: {key} должен быть строкой, получено {type(override_value).__name__}."
            )
        expected = _placeholders(default_value)
        got = _placeholders(override_value)
        if got != expected:
            missing = sorted(expected - got)
            extra = sorted(got - expected)
            detail = []
            if missing:
                detail.append(f"не хватает {{{', '.join(missing)}}}")
            if extra:
                detail.append(f"лишние {{{', '.join(extra)}}}")
            raise MessagesConfigError(
                f"{source}: {key} — набор плейсхолдеров не совпадает с ожидаемым "
                f"({'; '.join(detail)}). Отредактируйте текст, не трогая фигурные скобки."
            )
        merged[key] = override_value

    return merged


def _load(path: str | Path | None) -> dict[str, str | dict[str, str]]:
    """Return defaults merged with *path*'s overrides (validated), or bare
    defaults if *path* is unset/missing."""
    if not path:
        return dict(_DEFAULTS)
    p = Path(path)
    if not p.is_file():
        logger.warning("Файл текстов %s не найден — используем встроенные значения", p)
        return dict(_DEFAULTS)

    with p.open(encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    if not isinstance(raw, dict):
        raise MessagesConfigError(f"{p}: файл должен содержать словарь ключ → текст.")

    merged = _validate_and_merge(_DEFAULTS, raw, source=str(p))
    logger.info("Тексты бота загружены из %s (%d ключей переопределено)", p, len(raw))
    return merged


globals().update(_load(config.messages_path))

if not re.search(DIRECT_REPLY_PATTERN, globals()["MODERATOR_DIRECT_MESSAGE_TO_VIEWER"]):
    raise MessagesConfigError(
        "MODERATOR_DIRECT_MESSAGE_TO_VIEWER обязан содержать подстроку "
        "«Сообщение от модерации» — на неё завязан фильтр IsDirectModeratorReply."
    )
