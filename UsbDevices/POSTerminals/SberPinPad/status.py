"""Result codes of Sberbank pinpads and their meaning.

A code is carried either as a two byte little-endian number or as a two
character string: ``00`` -> 0, two digits -> 4400 + value, ``UN/FD/CE/1F/B4``
-> 0x104c/0x17/0x26/0x16/0x08, other hex -> 0x1130 + value, else 8.
"""
from __future__ import annotations

from enum import Enum


class PaymentStatus(str, Enum):
    """Outcome of a pinpad operation."""

    UNKNOWN = 'unknown'
    APPROVED = 'approved'
    DECLINED = 'declined'
    CANCELLED = 'cancelled'
    TIMEOUT = 'timeout'
    NO_LINK = 'no_link'
    INTERMEDIATE = 'intermediate'


#: Short messages from ``OPT0.R`` (exact texts).
CODE_MESSAGES: dict[int, str] = {
    0: 'Успешно',
    1: 'Промежуточный ответ терминала',
    3: 'Промежуточный ответ терминала',
    8: 'Неверный ответ терминала',
    12: 'На терм. передана не корр. команда',
    16: 'Операция с таким RequestID уже выполнялась',
    22: 'Неверный ответ терминала',
    23: 'Неверный ответ терминала',
    36: 'Ошибка ввод пин-кода. В пинпаде нет ключа в ячейке 9.',
    37: 'Ошибка создания MAC-ключа',
    38: 'Локальный протокол обмена запрашивает следующий блок данных',
    40: 'Передан нулевой указатель',
    41: 'Файл tlv для передачи на терминал не найден',
    42: 'Данные на терминал не доставлены [в полном объеме]',
    43: 'Пинпад не поддерживает бесконтактный режим',
    96: 'Для выполнения операции требуется запуск утилиты "Редактор Параметров"',
    98: 'Для выполнения операции требуется перезапуск кассы',
    99: 'Пинпад не подключен',
    101: 'Операция не поддерживается',
    115: 'Библиотека занята другим процессом, требуется подождать его завершения',
    4100: 'Нет связи с терминалом',
    4104: 'Неверный ответ пинпада',
    4134: 'Требуется сделать сверку',
    4172: 'Неверный ответ терминала',
    2000: 'Операция прервана клиентом',
    2002: 'Превышено время ожидания',
    2004: 'Превышено время ожидания ответа от пинпада',
    2008: 'Для этой карты операция запрещена',
    4300: 'От ККМ поступило недостаточно параметров',
    4303: 'Такая карта не обслуживается',
    4311: 'Операция не найдена',
    4312: 'Все задачи выполнены. Список задач пуст',
    4313: 'Номер карты не соответствует исходному',
    4314: 'Это не карта СБЕРКАРТ',
    4315: 'Разрешены только отмены в текущей смене',
    4316: 'Транзакция помечена к отмене и будет отменена при следующей операции',
    4319: 'Сумма не должна превышать 42 млн',
    4322: 'Ошибка печати чека',
    4323: 'Номер карты не совпадает с исходным',
    4325: 'Сумма операции не указана',
    4326: 'Карта прочитана не полностью',
    4327: 'Нет товаров для отображения',
    4328: 'Информация о товаре отсутствует или неполна',
    4330: 'Товар не найден',
    4332: 'От управляющего ПО переданы некорректные параметры',
    4334: 'Карта не считана. Либо цикл ожидания карты прерван нажатием клавиши ESC, '
          'либо истек таймаут',
    4336: 'Валюта указана неверно',
    4337: 'Из кассовой программы передан неверный тип карты',
    4338: 'Ошибка связи с терминалом. От терминала получен неполный ответ на команду кассы',
    4345: 'Карта не поддерживает ввод online ПИН',
    4346: 'Карта не поддерживает offline ПИН',
    4351: 'Настроечные файлы *.tlv не найдены',
    4352: 'Карта вставлена. Ответ на команды ::OP_PILOT_STATUS и ::KO_TEST_CARD_READ',
    4353: 'Промежуточный код ответа для использования баллов спасибо '
          'и программ лояльности',
    4362: 'Пинпад временно заблокирован. Повторите операцию через 15 сек',
    4363: 'Превышена сумма оригинальной операции',
    4374: 'Изменение суммы запрещено',
    4375: 'Некорректная (нулевая) сумма операции',
    4381: 'Неверный формат QR-кода',
    4396: 'Операция не поддерживается',
    4405: 'Отказано',
    4406: 'Общая ошибка',
    4412: 'Транзакция неверна',
    4413: 'Сумма неверна',
    4414: 'Карта неверна',
    4450: 'Отказано',
    4451: 'Недостаточно средств',
    4452: 'Операция не прошла',
    4454: 'Срок действия карты истек',
    4455: 'ПИН неверен',
    4457: 'Транзакция не разрешена клиенту',
    4458: 'Транзакция не разрешена терминалу',
    4460: 'Вставьте карту в чиповый ридер',
    4461: 'Исчерпан лимит',
    4462: 'Карта ограничена',
    4468: 'Повторите позже',
    4475: 'ПИН заблокирован',
    4476: 'Нет исходной операции',
    4478: 'Счет неверен',
    4482: 'Отказано',
    4489: 'МАС-код неверен',
    4490: 'Неверная контрольная информация',
    4491: 'Эмитент недоступен',
    4493: 'Транзакция запрещена',
    4494: 'Повторная запрещена',
    4496: 'Ошибка системы',
    4497: 'Повторите операцию позже',
    4498: 'МАС-код неверен',
    4499: 'Ошибка формата',
    # Link dropped mid-operation and the pinpad auto-cancelled it.
    4521: 'Операция не прошла',
    5015: 'Операция отменена клиентом',
    5103: 'Карта в стоп-листе',
    5109: 'Срок действия карты истек',
    5118: 'ПИН блокирован',
    5133: 'Операция отклонена картой',
}

_DIGITS = frozenset('0123456789')
_HEX_DIGITS = frozenset('0123456789abcdefABCDEF')

#: Length of the two-character response code.
CODE_TEXT_LENGTH = 2
#: Response code of an approved operation.
CODE_APPROVED = 0
#: Base of numeric host/ISO response codes.
CODE_HOST_BASE = 4400
#: Code mapped from the "UN" response code.
CODE_UN = 0x104C
#: Code mapped from the "FD" response code.
CODE_FD = 0x17
#: Code mapped from the "CE" response code.
CODE_CE = 0x26
#: Code mapped from the "1F" response code.
CODE_1F = 0x16
#: Code mapped from the "B4" response code.
CODE_B4 = 0x08
#: Base of codes mapped from other two-character hex codes.
CODE_HEX_BASE = 0x1130
#: Fallback code for an unrecognised response code.
CODE_DEFAULT = 0x08


def parse_response_code(value: bytes) -> int:
    """Map a two character pinpad response code (``ParseResponseCode``)."""
    text = value[:CODE_TEXT_LENGTH].decode('latin-1')
    if text == '00':
        return CODE_APPROVED
    if len(text) == CODE_TEXT_LENGTH and set(text) <= _DIGITS:
        return CODE_HOST_BASE + int(text)
    if text == 'UN':
        return CODE_UN
    if text == 'FD':
        return CODE_FD
    if text == 'CE':
        return CODE_CE
    if text == '1F':
        return CODE_1F
    if text == 'B4':
        return CODE_B4
    if len(text) == CODE_TEXT_LENGTH and set(text) <= _HEX_DIGITS:
        return CODE_HEX_BASE + int(text, 16)
    return CODE_DEFAULT


_APPROVED = frozenset({CODE_APPROVED})
_CANCELLED = frozenset({2000, 4316, 4334, 5015})
_TIMEOUT = frozenset({2002, 2004})
_NO_LINK = frozenset({99, 4100})
_INTERMEDIATE = frozenset({1, 3, 4352, 4353})


def classify_code(code: int) -> PaymentStatus:
    """Map a pinpad result code to a :class:`PaymentStatus`.

    ``0`` means the operation succeeded.  Special codes (cancellation,
    timeout, lost link, intermediate answers) are recognised explicitly;
    every other non-zero code is a refusal or an impossibility to run the
    operation, as documented for the ``e`` result file.
    """
    if code in _APPROVED:
        return PaymentStatus.APPROVED
    if code in _CANCELLED:
        return PaymentStatus.CANCELLED
    if code in _TIMEOUT:
        return PaymentStatus.TIMEOUT
    if code in _NO_LINK:
        return PaymentStatus.NO_LINK
    if code in _INTERMEDIATE:
        return PaymentStatus.INTERMEDIATE
    if code < 0:
        return PaymentStatus.UNKNOWN
    return PaymentStatus.DECLINED


def describe_code(code: int) -> str:
    """Human readable message for a result code (``''`` when unknown)."""
    if code < 0:
        return 'Ответ не получен'
    text = CODE_MESSAGES.get(code)
    if text is not None:
        return text
    if 4400 <= code < 4500:
        return 'Отказ хоста/V2R'
    if 5000 <= code < 5400:
        return 'Отказ карты/EMV'
    return ''
